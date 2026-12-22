"""Bind alternative workpieces at one process node to a common trial fixture."""
from __future__ import annotations

import math
from typing import Literal

from pydantic import Field, StrictBool

from .detailing import check_drawing, plan_part_drawing
from .drawing_delivery import Digest, Label
from .ir import AssemblySpec, DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.guide_fit import GuideFit, guide_fit
from .learn.guide_motion import PoseLimit
from .learn.guide_retainer import GuideRetainer, guide_screw_part, screen_retainer
from .learn.product_guides import GuideGrid, GuideStudy, _pad_area, screen_guides
from .learn.rest_clamp import ClampTrial, screen_clamp
from .learn.rest_direction import DirectionTrial, screen_direction
from .learn.step_pair import _bounds
from .learn.tripod import Coordinate, Distance, TripodGrid, TripodStudy, _top, load_variants, screen_tripod
from .rules import check_part, summarize


class ExportedOccurrence(Strict):
    name: Label
    configuration: Label
    sha256: Digest
    hidden: StrictBool
    suppressed: StrictBool
    step: Label
    step_sha256: Digest
    transform: list[Coordinate] = Field(min_length=16, max_length=16)
    bbox_mm: list[Coordinate] = Field(min_length=6)


class SupportTask(Strict):
    anchor: Label
    alternatives: list[Label] = Field(min_length=1, max_length=8)
    basis: Label
    contact_side: Literal["+Z", "-Z"]
    grid: TripodGrid
    model: str = Field(pattern="^[a-zA-Z][a-zA-Z0-9_-]{0,49}$")
    part_no: Label
    title: Label
    material: Label
    stock_edge_mm: Distance
    base_thickness_mm: Distance
    pad_height_mm: Distance
    scale: Literal["1:1", "2:1", "1:2"] = "1:1"
    direction: DirectionTrial | None = None


class StationGuides(GuideGrid):
    basis: Label
    fit: GuideFit | None = None
    retainer: GuideRetainer | None = None
    pose_limit: PoseLimit
    bore_mm: Distance
    stem_mm: Distance
    stem_length_mm: Distance
    model: str = Field(pattern="^[a-zA-Z][a-zA-Z0-9_-]{0,49}$")
    part_no: Label
    title: Label
    material: Label


class SupportBatch(Strict):
    export_sha256: Digest
    envelope_tolerance_mm: Distance
    tasks: list[SupportTask] = Field(min_length=1, max_length=8)
    clamp: ClampTrial | None = None
    guides: StationGuides | None = None


def bind_tasks(report, exports, batch):
    draft = report.get("flow_diagram")
    if draft and (not draft["routes"] or draft["matches_explicit_topology"] is False):
        raise ValueError("resolve the diagram and route conflict before fixture planning")
    by_name = {r.name: r for r in exports}
    components = report["product"]["components"]
    if not components or len(by_name) != len(exports) or len(components) != len(exports):
        raise ValueError("require a complete unique flat assembly export")
    for c in components:
        r = by_name.get(c["occurrence"])
        if (not r or r.hidden or r.suppressed or c["configuration"] != r.configuration
                or c["sha256"] != r.sha256):
            raise ValueError("export occurrence or configuration disagrees with product")
    # An anchor can be shared between branches only with the same complete upstream graph.
    spans, routes = {}, {}
    for scene in report["scenarios"]:
        actions = scene["brief"]["actions"]
        ids = {a["id"]: a["source"].split("#")[-1] for a in actions}
        if len(set(ids.values())) != len(actions):
            raise ValueError("ambiguous repeated action anchor in a route")
        graph = {ids[a["id"]]: tuple(sorted(ids[d] for d in a["after"])) for a in actions}
        for action in graph:
            pending, upstream = [action], {}
            while pending:
                item = pending.pop()
                if item not in upstream:
                    upstream[item] = graph[item]
                    pending.extend(graph[item])
            if action in spans and spans[action] != upstream:
                raise ValueError("shared action has inconsistent upstream dependencies")
            spans[action] = upstream
            routes.setdefault(action, []).append(scene["name"])
    for key in ("anchor", "model", "part_no"):
        if len({getattr(t, key).casefold() for t in batch.tasks}) != len(batch.tasks):
            raise ValueError(f"duplicate fixture {key}")
    for t in batch.tasks:
        if (g := batch.guides):
            if g.retainer and (not g.fit or g.y_range_mm[0] != g.y_range_mm[1]):
                raise ValueError("through screws require guide fit limits and one shared Y pitch")
            if (not g.stem_mm <= g.bore_mm < g.guide_diameter_mm
                    or (g.bore_mm-g.stem_mm)/2 > g.radial_float_mm+1e-9
                    or g.stem_length_mm > t.base_thickness_mm
                    or t.pad_height_mm != batch.tasks[0].pad_height_mm):
                raise ValueError("inconsistent shared guide pin, bore or float allowance")
            for other in (t, batch.clamp):
                if other and (g.model.casefold() == other.model.casefold()
                              or g.part_no.casefold() == other.part_no.casefold()):
                    raise ValueError("duplicate guide pin model or part number")
            envelope = t.direction or batch.clamp
            if envelope and (envelope.shift_mm != g.pose_limit.shift_mm
                             or envelope.yaw_deg != g.pose_limit.yaw_deg):
                raise ValueError("guide and station pose limits differ")
        if batch.clamp:
            if (t.model.casefold() == batch.clamp.model.casefold()
                    or t.part_no.casefold() == batch.clamp.part_no.casefold()):
                raise ValueError("duplicate clamp model or part number")
            if t.direction and (t.direction.shift_mm != batch.clamp.shift_mm
                                or t.direction.yaw_deg != batch.clamp.yaw_deg):
                raise ValueError("direction and clamp require the same pose envelope")
        if t.anchor not in routes or len(set(t.alternatives)) != len(t.alternatives):
            raise ValueError("unknown action or repeated product alternative")
        if not set(t.alternatives) <= by_name.keys():
            raise ValueError("unknown product occurrence")
    return routes, by_name


def _blank(task, boxes, origin_xy):
    # Size to the entire projected product envelope about the chosen origin, rounded up per axis.
    return [math.ceil(round(2*(max(abs(corner[i]-origin) for box in boxes for corner in box)
                               + task.stock_edge_mm), 8)) for i, origin in enumerate(origin_xy)]


def _trial_job(project, task, points, dims, direction, guides=None):
    features = [dict(feature="boss", name=f"Pad{i}", face="top", height="PadH",
                     profile=dict(shape="circle", diameter="PadD", center=pos))
                for i, pos in enumerate(points, 1)]
    notes = ["仅供几何试验，禁止投产。", "三处凸台为支承面，材料及接触要求待核。"]
    if direction and direction["method"] == "key_trial":
        key = direction["key"]["selected"]
        features.append(dict(feature="boss", name="Key", face="top", height=task.pad_height_mm+key["rise_mm"],
                             profile=dict(shape="circle", diameter=task.direction.key_diameter_mm,
                                          center=key["points_xy_mm"][0])))
        notes.append("附加凸台仅试验方向，禁止强压。")
    elif direction and direction["method"] == "measurement_trial":
        pair = direction["measurement"]["selected"]
        features.append(dict(feature="hole", name="Observation", face="top", type="simple", depth="through",
                             size=task.direction.hole_diameter_mm, positions=pair["points_xy_mm"]))
        notes.append("两处通孔供判向试验，不能阻止反装。")
    if guides:
        features.append(dict(feature="hole", name="GuideBores", face="top", type="simple", depth="through",
                             size=guides["bore_mm"], positions=guides["guide_xy_mm"],
                             diameter_tolerance=guides.get("bore_tolerance")))
        notes.append("四角孔试装导向销，配合及防脱待核。")
    part = PartSpec(name=task.model, part_no=task.part_no, title=task.title, material=task.material,
                    parameters=dict(Length=dims[0], Width=dims[1], BaseT=task.base_thickness_mm,
                                    PadD=task.grid.pad_diameter_mm, PadH=task.pad_height_mm),
                    base=dict(type="extrude", profile=dict(shape="rect", width="Length", height="Width"),
                              thickness="BaseT"),
                    features=features)
    return _drawing(project, part, notes, {"1:1": 1, "2:1": 2, "1:2": .5}[task.scale])


def _pin_job(project, g, pad_height):
    part = PartSpec(name=g.model, part_no=g.part_no, title=g.title, material=g.material,
                    base=dict(type="shaft", bores=[dict(diameter=g.retainer.passage_mm)] if g.retainer else [], steps=[
                        dict(length=g.stem_length_mm, diameter=g.stem_mm,
                             diameter_tolerance=g.fit.stem.model_dump() if g.fit else None),
                        dict(length=pad_height+g.projection_above_support_mm, diameter=g.guide_diameter_mm,
                             diameter_tolerance=g.fit.guide.model_dump() if g.fit else None)]))
    return _drawing(project, part, ["仅供几何试验，禁止投产。", "配合、导入及防脱待核。"], 2,
                    broken_view=not g.retainer)


def _strip_job(project, g):
    r = g.retainer
    y = g.y_range_mm[0]
    part = PartSpec(name=r.model, part_no=r.part_no, title=r.title, material=r.material,
                    parameters=dict(Width=r.strip_width_mm, Length=r.strip_length_mm,
                                    Thickness=r.strip_thickness_mm),
                    base=dict(type="extrude", profile=dict(shape="rect", width="Width", height="Length"),
                              thickness="Thickness"),
                    features=[dict(feature="hole", name="Taps", face="top", type="tapped", depth="through",
                                   size=r.thread, positions=[[0, -y], [0, y]])])
    return _drawing(project, part, ["仅供几何试验，禁止投产。", "螺纹承载和防松待核。"], 2)


def _guide_layout(g, item, req, bodies):
    keepouts = []
    direction = item.get("direction", {})
    if direction.get("method") in ("measurement_trial", "key_trial"):
        opt = item["task"]["direction"]
        key = direction["method"] == "key_trial"
        radius = opt["key_diameter_mm" if key else "hole_diameter_mm"]/2 + opt["position_error_mm"]
        keepouts = [(p, radius) for p in direction["key" if key else "measurement"]["selected"]["points_xy_mm"]]
    grid = g.model_dump(include=set(GuideGrid.model_fields))
    study = GuideStudy(**grid, support=req, pose_limit=g.pose_limit)
    fit = guide_fit(g, item["task"]["pad_height_mm"]) if g.fit else None
    retainer = screen_retainer(g, fit, item["task"]) if g.retainer and not fit["rejected_by"] else None
    layout = screen_guides(bodies, study, support=item["layout"], keepouts=keepouts, fit=fit, retainer=retainer)
    layout.pop("support")
    if fit:
        return dict(layout, bore_mm=g.bore_mm, bore_tolerance=g.fit.bore.model_dump(),
                    projection_above_support_mm=retainer["entry_height_mm"] if retainer else fit["maximum_height_mm"],
                    outer_radius_mm=fit["outer_radius_mm"])
    return dict(layout, bore_mm=g.bore_mm, projection_above_support_mm=g.projection_above_support_mm,
                outer_radius_mm=g.guide_diameter_mm/2+g.radial_float_mm)


def _guide_assembly(task, guides, pin):
    # Plate bottom is Z=0. The pin starts below the shoulder, which rests on the plate top.
    z = task.base_thickness_mm-pin.stem_length_mm
    parts = [dict(id="Seat", source="part:"+task.model, place=dict(mode="fixed", offset=[0, 0, 0]))]
    suffix = "Set"
    for i, (x, y) in enumerate(guides["guide_xy_mm"], 1):
        parts.append(dict(id=f"Guide{i}", source="part:"+pin.model, place=dict(mode="fixed", offset=[x, y, z])))
    if strip := pin.retainer:
        for i, x in enumerate(sorted({p[0] for p in guides["guide_xy_mm"]}), 1):
            parts.append(dict(id=f"Strip{i}", source="part:"+strip.model,
                              place=dict(mode="fixed", offset=[x, 0, -strip.strip_thickness_mm])))
        if screw := strip.screw:
            suffix = "Bolt"
            face = guides["retainer"]["grip_mm"]+strip.head_height_max_mm
            for i, (x, y) in enumerate(guides["guide_xy_mm"], 1):
                parts.append(dict(id=f"Screw{i}", source="part:"+screw.model,
                                  place=dict(mode="fixed", offset=[x, y, face], rotate=[180, 0, 0])))
    return AssemblySpec(name=task.model+suffix, part_no=task.part_no+"-"+suffix.upper(),
                        title=task.title+"试装", components=parts).model_dump(mode="json", exclude_none=True)


def _service_trials(tasks, assemblies, mounts, clamp):
    """One static raised pose per distinct stop. Keep the bare trials intact."""
    from .guide_screw_check import GuideMount

    lift = clamp["travel"]["selected_mm"]
    trials = []
    for task, assembly, mount in zip(tasks, assemblies, mounts, strict=True):
        stops = {}
        for contact in clamp["contacts"]:
            if contact["model"] == task.model:
                x, y, z = contact["head_rx180_translation_mm"]
                origin = (x, y, round(z + task.base_thickness_mm + task.pad_height_mm + lift, 9))
                stops.setdefault(origin, []).append(contact["occurrence"])
        if sorted(n for group in stops.values() for n in group) != sorted(task.alternatives):
            raise ValueError("missing or duplicate clamp contact in service trial")
        for i, (origin, variants) in enumerate(stops.items(), 1):
            suffix = "Lift" + (str(i) if len(stops) > 1 else "")
            head = dict(id="Head", source="part:"+clamp["trial"]["model"],
                        place=dict(mode="fixed", offset=origin, rotate=[180, 0, 0]))
            spec = AssemblySpec(name=task.model+suffix, part_no=task.part_no+"-"+suffix.upper(),
                                title=task.title+"抬升试装", components=[*assembly["components"], head])
            pose = GuideMount(**dict(mount, assembly=spec.name, raised_head_mm=origin))
            trials.append(dict(assembly=spec.model_dump(mode="json", exclude_none=True),
                               mount=pose.model_dump(mode="json"), alternatives=variants, lift_mm=lift,
                               product_included=False, actuation_authorized=False, production_release=False))
    return trials


def _head_job(project, trial, solution):
    x = solution["points_xy_mm"][1][0]
    width = trial.tip_diameter_mm + 2*trial.stock_edge_mm
    part = PartSpec(name=trial.model, part_no=trial.part_no, title=trial.title, material=trial.material,
                    parameters=dict(Length=2*x+width, Width=width, BaseT=trial.web_thickness_mm,
                                    TipD=trial.tip_diameter_mm, TipH=solution["tip_height_mm"]),
                    base=dict(type="extrude", profile=dict(shape="rect", width="Length", height="Width"),
                              thickness="BaseT"),
                    features=[dict(feature="boss", name=f"Tip{i}", face="top", height="TipH",
                                   profile=dict(shape="circle", diameter="TipD", center=[u, 0.]))
                              for i, u in enumerate((-x, x), 1)])
    return _drawing(project, part, ["仅供几何试验，禁止投产。", "双凸台朝下，接触许可及载荷待核。"], 2)


def _drawing(project, part, notes, scale, *, broken_view=True, sections="none", left_reserve_mm=0):
    drawing = DrawingSpec(model=part.name, sheet="auto", orientation="landscape", projection="first_angle",
                          scale=scale, sections=sections, broken_view=broken_view, part_left_reserve_mm=left_reserve_mm,
                          views=[dict(type=v) for v in ("front", "top")],
                          title_block=dict(designer="AI", revision="T1", Project=project),
                          notes=notes,
                          general_tolerance="", general_geometric_tolerance=None, surface_finish=None).for_ai()
    resolved = resolve_part(part)
    checks = summarize([*check_part(resolved), *check_drawing(plan_part_drawing(drawing, resolved))])
    return dict(part=part.model_dump(mode="json", exclude_none=True),
                drawing=drawing.planning_payload()), checks


def _pad_contacts(bodies, selected, request, points):
    x0, y0 = request.origin_xy_mm
    radius = request.pad_diameter_mm / 2
    records = []
    for body, occurrence in zip(bodies, selected, strict=True):
        faces, _, z = _top(body)
        # Map pad centres back into the aligned product frame before intersecting trimmed faces.
        normal = [_pad_area(faces, x0+x, y0-y, z, radius) for x, y in points]
        reverse = [_pad_area(faces, x0-x, y0+y, z, radius) for x, y in points]
        if any(abs(a-math.pi*radius**2) > 1e-6 for a in normal):
            raise ValueError("incomplete nominal pad coverage")
        records.append(dict(occurrence=occurrence.name, normal_mm2=normal, half_turn_mm2=reverse,
                            half_turn_touches_all=min(reverse) > 1e-6))
    return records


def plan_supports(project, report, exports, paths, batch, *, layout_filters=None):
    routes, by_name = bind_tasks(report, exports, batch)
    results, jobs, groups = [], [], []
    for task in batch.tasks:
        selected = [by_name[key] for key in task.alternatives]
        grid = task.grid.model_dump()
        flip = task.contact_side == "-Z"
        if flip:
            x, y = grid["origin_xy_mm"]
            grid["origin_xy_mm"] = x, -y
        variants = []
        for row in selected:
            matrix = row.transform.copy()
            if flip:
                # Apply Rx(pi) to the assembly, including the translation in metres.
                for i in (1, 2, 4, 5, 7, 8, 10, 11):
                    matrix[i] *= -1
            variants.append(dict(file=str(paths[row.name]), sha256=row.step_sha256, transform=matrix))
        req = TripodStudy(**grid, variants=variants)
        bodies, units = load_variants([paths[r.name] for r in selected], req)
        boxes = [_bounds(b) for b in bodies]
        deltas = []
        for row, (lo, hi) in zip(selected, boxes, strict=True):
            bounds = [lo[0], -hi[1], -hi[2], hi[0], -lo[1], -lo[2]] if flip else [*lo, *hi]
            delta = max(abs(a-b) for a, b in zip(bounds, row.bbox_mm, strict=True))
            if delta > batch.envelope_tolerance_mm:
                raise ValueError("mounted STEP outside declared export envelope tolerance")
            deltas.append(delta)
        item = dict(task=task.model_dump(mode="json"), routes=routes[task.anchor],
                    objective=report["paragraphs"][task.anchor], unit_bindings=units,
                    envelope_difference_mm=deltas, request=req.model_dump(mode="json"))
        results.append(item)
        try:
            envelope = task.direction or batch.clamp or (batch.guides and batch.guides.pose_limit)
            pose = dict(shift_mm=envelope.shift_mm, yaw_deg=envelope.yaw_deg) if envelope else {}
            layout = screen_tripod(bodies, req, accept=(layout_filters or {}).get(task.model), **pose)
        except ValueError as exc:
            item["reason"] = str(exc)
            continue
        item.update(reason=layout["reason"], layout=layout)
        if layout["reason"] != "geometric_candidate":
            continue
        item["pad_contacts"] = _pad_contacts(bodies, selected, req, layout["plate_xy_mm"])
        dims = _blank(task, boxes, req.origin_xy_mm)
        if batch.guides:
            if any(a < b for a, b in zip(batch.guides.plate_size_mm, dims)):
                item["reason"] = "guide_plate_too_small"
                continue
            dims = list(batch.guides.plate_size_mm)
        if task.direction:
            item["direction"] = screen_direction(bodies, req, layout["plate_xy_mm"], dims, task.direction)
            if item["direction"]["method"] == "hold":
                item["reason"] = "direction_unresolved"
                continue
        if batch.guides:
            item["guides"] = _guide_layout(batch.guides, item, req, bodies)
            if not item["guides"].get("seated_boundary_covered"):
                item["reason"] = {"fit_unresolved": "guide_fit_unresolved",
                                  "retainer_unresolved": "guide_retainer_unresolved"}.get(
                                      item["guides"]["reason"], "guide_motion_unresolved")
                continue
        job, checks = _trial_job(project, task, layout["plate_xy_mm"], dims, item.get("direction"), item.get("guides"))
        item["checks"] = checks
        if checks["passed"]:
            jobs.append(job)
            if batch.clamp:
                groups.append((item, req, bodies))
    extra = {}
    if batch.guides:
        extra["guide_pin"] = dict(trial=batch.guides.model_dump(mode="json", exclude_none=True), retention_verified=False)
        if len(jobs) == len(batch.tasks):
            job, checks = _pin_job(project, batch.guides, batch.tasks[0].pad_height_mm)
            extra["guide_pin"]["checks"] = checks
            if checks["passed"]:
                jobs.append(job)
                if batch.guides.retainer:
                    job, checks = _strip_job(project, batch.guides)
                    extra["guide_pin"]["strip_checks"] = checks
                    if checks["passed"]:
                        jobs.append(job)
    if batch.clamp:
        clamp = dict(reason="seat_unresolved", status="hold", load_verified=False, production_release=False)
        if len(groups) == len(batch.tasks):
            clamp = screen_clamp(groups, batch.clamp)
            if clamp["reason"] == "trial_candidate":
                job, clamp["checks"] = _head_job(project, batch.clamp, clamp)
                if clamp["checks"]["passed"]:
                    jobs.append(job)
                else:
                    clamp["reason"] = "head_checks_failed"
        extra["clamp"] = clamp
    remainder = set(routes) - {t.anchor for t in batch.tasks}
    expected = len(batch.tasks)+bool(batch.clamp)+bool(batch.guides)
    complete = len(jobs) == expected+bool(batch.guides and batch.guides.retainer)
    if batch.guides and complete:
        models = [j["part"] for j in jobs]
        if (strip := batch.guides.retainer) and strip.screw:
            screw_part = guide_screw_part(strip)
            checks = summarize(check_part(resolve_part(screw_part)))
            model = screw_part.model_dump(mode="json", exclude_none=True)
            extra["guide_screw"] = dict(part=model, checks=checks, representation="smooth_major_diameter",
                                        thread_verified=False, retention_verified=False, production_release=False)
            models.append(model)
            complete = checks["passed"]
    if batch.guides and complete:
        assemblies = [_guide_assembly(t, item["guides"], batch.guides)
                      for t, item in zip(batch.tasks, results, strict=True)]
        for key in ("name", "part_no"):
            names = [a[key].casefold() for a in assemblies]+[m[key].casefold() for m in models]
            if len(set(names)) != len(names):
                raise ValueError("duplicate trial assembly identifier")
        extra["guide_assemblies"] = assemblies
        if strip and strip.screw:
            from .guide_screw_check import GuideMount

            extra["guide_mounts"] = [
                GuideMount(assembly=a["name"], x_mm=item["guides"]["guide_xy_mm"][0][0],
                           y_mm=item["guides"]["guide_xy_mm"][0][1],
                           tail_z_mm=t.base_thickness_mm-batch.guides.stem_length_mm,
                           shoulder_z_mm=item["guides"]["retainer"]["grip_mm"],
                           retainer=strip).model_dump(mode="json")
                for a, item, t in zip(assemblies, results, batch.tasks, strict=True)]
            if batch.clamp and batch.clamp.travel:
                trials = _service_trials(batch.tasks, assemblies, extra["guide_mounts"], extra["clamp"])
                for key in ("name", "part_no"):
                    ids = [a[key].casefold() for a in [*assemblies, *models, *(v["assembly"] for v in trials)]]
                    if len(set(ids)) != len(ids):
                        raise ValueError("duplicate service trial identifier")
                extra["service_trials"] = trials
    return dict(status="hold", production_release=False, native_executed=False, requires_review=True,
                binding_verified=False, sources=report["sources"], export_sha256=batch.export_sha256,
                envelope_tolerance_mm=batch.envelope_tolerance_mm, results=results,
                unassigned={k: report["paragraphs"][k] for k in sorted(remainder)},
                **extra, trial_jobs=jobs if complete else [],
                unresolved=["工序和产品对应、备选关系及接触面须核实",
                            ("双点竖向静力仅供试算，接触许可、载荷、分力、自重、变形、定位防脱与执行器均待核"
                             if batch.clamp else "支承不含定位、夹紧、防脱和受力校核"),
                            "转过半圈后仍能接触时须核对误装，接触不完整也不能证明防错",
                            "导出记录和包络对比不能证明装配姿态及工艺状态正确"])
