"""Assembly orders and sufficient pitches for a parallel bank of rotating fittings."""
from graphlib import CycleError, TopologicalSorter
from itertools import combinations
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .port_seat import PortSeat
from .selection_order import screening_only
from .slot_layout import Allowance, Length


class SpacingTemplate(Strict):
    """A layout coupon only. Its holes mark centres, not fitting seats."""
    part_no: Label
    revision: Label
    material: Label
    treatment: Label
    pitch_mm: Length
    thickness_mm: Length
    width_mm: Length
    end_margin_mm: Length = Field(description="端孔中心至端边")
    marking_diameter_mm: Length = Field(description="仅作孔位标记的通孔直径，非气口尺寸")


class PortSpacing(Strict):
    basis: Label
    ports: dict[Label, PortSeat] = Field(min_length=2, max_length=16)
    template: SpacingTemplate | None = None
    datum_pair: tuple[Label, Label] = Field(description="首件为固定原点，两轴当前横向距离为基准孔距")
    pitches_mm: list[Length] = Field(default_factory=list, max_length=32,
        description="候选基准孔距。全组孔心横向等比例排布，轴向坐标与各件姿态不变。")
    clearance_mm: Allowance = Field(description="任意两接头所需净距")
    relative_error_mm: Allowance = Field(description="任意两件几何、轴线、装配及角度误差合计的最大位移")

    @model_validator(mode="after")
    def validate_ports(self):
        if len(set(self.datum_pair)) != 2 or not set(self.datum_pair) <= self.ports.keys():
            raise ValueError("two distinct registered datum ports required")
        if len({v.outward for v in self.ports.values()}) != 1 or any(v.neighbors for v in self.ports.values()):
            raise ValueError("use parallel ports facing the same direction without separate neighbor probes")
        if len(set(self.pitches_mm)) != len(self.pitches_mm):
            raise ValueError("duplicate trial pitch")
        if self.template and self.template.pitch_mm not in self.pitches_mm:
            raise ValueError("template pitch must be a declared trial")
        return self


def _schedule(pairs, pitch, clearance):
    # If A cannot rotate after B, A must precede B. Failure is not proof of collision.
    graph = TopologicalSorter()
    forced = []
    for pair in pairs:
        a, b = pair["ports"]
        graph.add(a)
        graph.add(b)
        for first, last, span in ((a, b, pair["ab_mm"]), (b, a, pair["ba_mm"])):
            if pitch*pair["ratio"] - span <= clearance:
                graph.add(first, last)
                forced.append([last, first])
    try:
        order = list(graph.static_order())
    except CycleError as exc:
        return dict(pitch_mm=pitch, status="unresolved", order=[], precedence=forced,
                    cycle=list(exc.args[1]), clearance_lower_mm=None)
    rank = {key: i for i, key in enumerate(order)}
    gaps = []
    for pair in pairs:
        a, b = pair["ports"]
        span = pair["ab_mm"] if rank[a] < rank[b] else pair["ba_mm"]
        gaps.append(pitch*pair["ratio"]-span)
    worst = min(range(len(gaps)), key=gaps.__getitem__)
    return dict(pitch_mm=pitch, status="separated", order=order, precedence=forced,
                limiting_pair=pairs[worst]["ports"], clearance_lower_mm=gaps[worst])


def _template(q, row):
    from .ir import DrawingSpec, PartSpec
    from .ir.resolve import resolve_part
    from .rules import check_part, summarize

    t = q.template
    if not row["order"]:
        return dict(status="hold", reason="order_unresolved")
    centers = row["centers_mm"]
    a, b = (centers[k] for k in q.datum_pair)
    direction = [(y-x)/t.pitch_mm for x, y in zip(a, b)]
    names = sorted(centers, key=lambda k: sum(x*d for x, d in zip(centers[k], direction)))
    n = len(names)
    start = centers[names[0]]
    for i, key in enumerate(names):
        expected = [x+i*t.pitch_mm*d for x, d in zip(start, direction)]
        if math.dist(expected, centers[key]) > 1e-6:
            return dict(status="hold", reason="not_one_uniform_row")
    d = t.marking_diameter_mm
    if min(t.pitch_mm, t.width_mm, 2*t.end_margin_mm) <= d:
        return dict(status="hold", reason="marking_holes_break_out")
    params = dict(Pitch=t.pitch_mm, Edge=t.end_margin_mm, W=t.width_mm, T=t.thickness_mm, MarkD=d)
    part = PartSpec(name="PortSpacingTemplate", part_no=t.part_no, title="接头孔距试样板",
                    material=t.material, surface_treatment=t.treatment, parameters=params,
                    base=dict(type="extrude", profile=dict(shape="rect", width=f"Pitch*{n-1}+2*Edge", height="W"),
                              thickness="T"),
                    features=[dict(feature="hole", name="Marks", type="simple", face="top", depth="through",
                                   size="MarkD", positions=[[f"Pitch*({2*i-n+1})/2", 0] for i in range(n)])])
    checks = summarize(check_part(resolve_part(part)))
    if not checks["passed"]:
        return dict(status="hold", reason="part_rules", rules=checks)
    sheet = DrawingSpec(model=part.name, sheet="A3", projection="first_angle", sections="none",
                        views=[dict(type=v) for v in ("front", "top", "left", "iso")],
                        title_block=dict(designer="AI", revision=t.revision, Quantity="1"),
                        notes=["仅供核对孔距，禁止投产或通气。", "标记孔仅表示中心，不作接头安装孔。"])
    return dict(status="trial_only", left_to_right=names, rules=checks,
                part=part.model_dump(mode="json"), drawing=sheet.for_ai().planning_payload())


@screening_only
def plan_spacing(q, profiles, support):
    """A fixed body's extent towards its neighbor plus the latter's full spin radius."""
    origin, reference = q.datum_pair
    axis = "XYZ".index(q.ports[origin].outward[1])
    centers = {key: v.center_mm for key, v in q.ports.items()}

    def vector(a, b):
        return [0. if i == axis else y-x for i, (x, y) in enumerate(zip(centers[a], centers[b]))]

    datum = math.hypot(*vector(origin, reference))
    pairs = []
    for a, b in combinations(sorted(centers), 2):
        delta = vector(a, b)
        distance = math.hypot(*delta)
        if distance <= 1e-6 or datum <= 1e-6:
            raise ValueError("coincident port axes")
        pa, pb = profiles[a], profiles[b]
        guard = q.relative_error_mm+pa["tolerance_mm"]+pb["tolerance_mm"]+1e-6
        fa = support(a, [v/distance for v in delta])
        fb = support(b, [-v/distance for v in delta])
        ab = fa+pb["radius_upper_mm"]+guard
        ba = fb+pa["radius_upper_mm"]+guard
        pairs.append(dict(ports=[a, b], spacing_mm=distance, ratio=distance/datum,
                          fixed_extent_mm=[fa, fb], guard_mm=guard, ab_mm=ab, ba_mm=ba,
                          ab_spacing_gt_mm=ab+q.clearance_mm, ba_spacing_gt_mm=ba+q.clearance_mm))

    def evaluate(pitch):
        row = _schedule(pairs, pitch, q.clearance_mm)
        if row["order"]:
            row["centers_mm"] = {key: [x+(pitch/datum-1)*dx for x, dx in zip(c, vector(origin, key))]
                                 for key, c in centers.items()}
        return row

    # The precedence graph can only lose edges as the pitch increases.
    # Search just above the edge thresholds, never round a clearance down.
    limits = sorted({(pair[k]+q.clearance_mm)/pair["ratio"] for pair in pairs for k in ("ab_mm", "ba_mm")})
    sufficient = None
    for limit in limits:
        trial = math.floor(limit*1000+1)/1000
        if trial <= 1e6 and (row := evaluate(trial))["order"]:
            sufficient = row
            break
    return dict(scope="sequential_fitting_pairs_only", basis=q.basis, profiles=profiles, pairs=pairs,
                current=evaluate(datum), trials=[evaluate(x) for x in sorted(q.pitches_mm)],
                template=_template(q, evaluate(q.template.pitch_mm)) if q.template else None,
                sufficient_pitch_trial=sufficient, required_clearance_mm=q.clearance_mm,
                motion_authorized=False, host_redesign_verified=False, thread_verified=False)
