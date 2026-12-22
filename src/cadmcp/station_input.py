"""Source-bound product and process intake. Saved CAD evidence is not a fresh regeneration."""
from __future__ import annotations

from collections import Counter
from decimal import Decimal, ROUND_CEILING
import re

from pydantic import Field, StrictInt

from .design import slides
from .drawing_delivery import Digest, Label
from .ir.common import Strict
from .process_diagram import FlowDiagram, diagram_draft, linked_labels
from .station import StationBrief, plan_station
from .station_allocation import StationAllocation, allocate_stations


class ProcessStep(Strict):
    id: Label
    anchor: Label
    after: list[Label] = Field(default_factory=list, max_length=128)


class ProcessScenario(Strict):
    name: Label
    steps: list[ProcessStep] = Field(min_length=1, max_length=128)


class FeedWindow(Strict):
    cycle_anchor: Label
    buffer_anchor: Label


def line_cycle_seconds(cycle):
    c = re.fullmatch(r"(?:要求)?(?:整线)?节拍(?:时间)?\s*(?:≤|<=|不超过)\s*([0-9]{1,6}(?:\.[0-9]{1,6})?)\s*(?:秒|s)[:。.]?", cycle, re.I)
    return Decimal(c[1]) if c and Decimal(c[1]) > 0 else None


def _feed_window(paragraphs, request):
    """Bound the count of line cycles, not the capacity of any individual feeder."""
    cycle = paragraphs.get(request.cycle_anchor, "")
    buffer = paragraphs.get(request.buffer_anchor, "")
    seconds = line_cycle_seconds(cycle)
    b = re.fullmatch(r"(?:上料)?储料时间\s*(?:≥|>=|不低于|不少于)\s*([0-9]{1,6}(?:\.[0-9]{1,6})?)\s*(?:分钟|min)[。.]?", buffer, re.I)
    if not seconds or not b or not Decimal(b[1]):
        raise ValueError("require explicit positive line cycle upper bound (s) and buffer lower bound (min)")
    minutes = Decimal(b[1])
    count = (minutes * 60 / seconds).to_integral_value(rounding=ROUND_CEILING)
    return dict(cycle_anchor=request.cycle_anchor, buffer_anchor=request.buffer_anchor,
                cycle_limit_s=float(seconds), min_buffer_minutes=float(minutes),
                minimum_cycles_at_limit=int(count), feeder_quantity_verified=False,
                unresolved=["核对持续最快节拍、各规格每周期消耗、损耗及补料余量",
                            "核对并行工位、换型和产出节拍，禁止直接套用为工位时长"])


class StationInput(Strict):
    project: Label
    station: Label
    revision: Label
    product_sha256: Digest
    process_sha256: Digest
    snapshot_sha256: Digest
    feed_window: FeedWindow | None = None
    allocation: StationAllocation | None = None
    flow_diagram: FlowDiagram | None = None
    pages: list[StrictInt] = Field(min_length=1, max_length=40)
    scenarios: list[ProcessScenario] = Field(default_factory=list, max_length=16)


def slide_text(data, pages):
    """Return source paragraphs only, in XML order, not process order."""
    return read_slides(data, pages)[0]


def read_slides(data, pages, diagram=None):
    """Read the requested diagram and source paragraphs from the same document."""
    if diagram and diagram.page not in pages:
        raise ValueError("flow diagram page must be selected")
    draft = None
    callouts = []

    def visit(slide, page, rows, skip):
        nonlocal draft
        if page == diagram.page:
            draft = diagram_draft(slide, diagram, rows, skip)
        for item in linked_labels(slide, page, rows, skip):
            if len(callouts) >= 512:
                raise ValueError("too many diagram callouts, select fewer slides")
            callouts.append(item)

    rows = slides.read_slides(data, pages, visit if diagram else None)
    if draft is not None:
        draft["linked_labels"] = callouts
    return rows, draft


def _route_key(route):
    ids = {step.id: step.anchor for step in route.steps}
    return tuple(sorted((step.anchor, tuple(sorted(ids.get(k, "") for k in step.after))) for step in route.steps))


def _relation_deltas(graphs, specified):
    def counts(routes):
        return Counter((source, target) for route in routes for target, deps in route for source in deps)

    inferred, explicit = counts(graphs), counts(specified)
    return [dict(before=a, after=b, diagram_count=inferred[a, b], explicit_count=explicit[a, b])
            for a, b in sorted(inferred.keys() | explicit.keys()) if inferred[a, b] != explicit[a, b]]


def process_routes(request, draft, pins):
    routes = request.scenarios
    pending = []
    if draft is not None:
        candidates = [ProcessScenario.model_validate(r) for r in draft["routes"]]
        draft["matches_explicit_topology"] = None
        draft["used_for_briefs"] = bool(candidates and not routes)
        if routes and candidates:
            specified = sorted(map(_route_key, routes))
            graphs = sorted(map(_route_key, candidates))
            match = specified == graphs
            draft["matches_explicit_topology"] = match
            draft["relation_deltas"] = _relation_deltas(graphs, specified)
            if not match:
                pending.append("流程图候选路径与指定场景不一致，逐项核对动作和直接前置关系")
        if not candidates:
            pending.append("流程图未能完整识别，人工核对原图")
        else:
            pending.append("图形关系仅为候选，核对分支含义、互斥性和实际工序时序")
        if draft["used_for_briefs"]:
            routes = candidates
            pins += f" diagram_candidate={draft['page']}/{draft['group_id']}"
    if sum(len(route.steps) for route in routes) > 256:
        raise ValueError("too many actions across scenarios")
    return routes, pending, pins


def compile_station_input(request, product, paragraphs, draft=None):
    pins = f"product={request.product_sha256} process={request.process_sha256} snapshot={request.snapshot_sha256}"
    feed = _feed_window(paragraphs, request.feed_window) if request.feed_window else None
    if feed:
        pins += f" cycle={feed['cycle_anchor']} buffer={feed['buffer_anchor']}"
    scenarios = []
    seen = set()
    selected_chars = 0
    routes, pending, pins = process_routes(request, draft, pins)
    for route in routes:
        if route.name.strip() in seen:
            raise ValueError("duplicate scenario")
        seen.add(route.name.strip())
        actions = []
        for step in route.steps:
            if step.anchor not in paragraphs:
                raise ValueError(f"missing process anchor {step.anchor}")
            selected_chars += len(paragraphs[step.anchor]) + len(step.id) + sum(map(len, step.after))
            if selected_chars > 64000:
                raise ValueError("selected actions too large")
            actions.append(dict(id=step.id, objective=paragraphs[step.anchor], after=step.after,
                                source=f"{request.process_sha256}#{step.anchor}"))
        brief = StationBrief(
            project=request.project, station=request.station, revision=request.revision,
            configuration=product["configuration"], scope_source=f"{pins} scenario={route.name}",
            components=[dict(occurrence="workpiece", role="reference", model=product["model"],
                             configuration=product["configuration"], basis=pins)],
            actions=actions, unresolved=["核对产品配置、基准和工艺作用位置", "核对动作依赖、分支及设备范围",
                                         *pending, *(feed["unresolved"] if feed else [])])
        scenarios.append(dict(name=route.name, brief=brief.model_dump(mode="json"), proposal={},
                              review=plan_station(brief, {})))
    extra = {}
    if request.allocation:
        seconds = line_cycle_seconds(paragraphs.get(request.allocation.cycle_anchor, ""))
        extra["allocation"] = allocate_stations(request, routes, scenarios, seconds, draft, paragraphs)
    return dict(ok=True, status="hold", source_hashes_verified=True, native_executed=False, **extra,
                production_release=False, geometry_verified=False, process_order_verified=False,
                product=product, feed_window=feed, paragraphs=paragraphs, scenarios=scenarios, sources=pins,
                flow_diagram=draft)
