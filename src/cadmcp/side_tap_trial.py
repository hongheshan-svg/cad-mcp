"""Trial depth for a group of parallel blind taps on a rectangular plate edge."""
from decimal import ROUND_CEILING
import math
import re

from pydantic import Field

from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import SIDE_AXIS, resolve_part
from .rules import check_part
from .slot_layout import Length, _d


class SideTapTrial(Strict):
    drawing: DrawingSpec
    parameter: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    increment_mm: Length
    min_gap_mm: Length = Field(description="侧孔包络到相邻切除及侧边的最小名义间隔")


def _obstacles(part, tap):
    # Extend every top/bottom cut over the full plate thickness. This can
    # reject a harmless overlap in projection but cannot hide one by depth.
    box = part.bbox
    lip = 0.
    for f in part.finishes:
        if f["type"] != "chamfer" or f["edges"] != "points":
            raise ValueError("unsupported edge finish")
        size = f["size"]
        points = f["edge_points"]
        for index, (x, y, z) in enumerate(points):
            if x in (box.xmin, box.xmax) and y in (box.ymin, box.ymax):
                yield "chamfer", f["name"], ((x-size, x+size), (y-size, y+size))
            elif index >= len(points)-f.get("arc_count", 0) and z in (box.zmin, box.zmax):
                lip = max(lip, size)
            else:
                raise ValueError("expected corner or face hole chamfer")
    for pocket in part.pockets:
        if pocket["face"] not in ("top", "bottom"):
            raise ValueError("unsupported pocket direction")
        a, b, c, d = pocket["profile"].bbox2d
        yield "pocket", pocket["name"], ((a-lip, b+lip), (c-lip, d+lip))
    for hole in part.holes:
        if hole is tap:
            continue
        if hole.face not in ("top", "bottom"):
            raise ValueError("other lateral drill groups need separate review")
        for inst in hole.instances:
            # Circumscribe slots to avoid relying on bottom-face UV orientation.
            radius = max(hole.max_dia, hole.nominal if hole.type == "tapped" else 0)/2
            if hole.slot:
                radius += hole.slot["length"]/2
            radius += max(0., (hole.diameter_tolerance or (0., 0.))[1])/2 + lip
            yield "face_hole", f"{hole.name}[{inst.index}]", tuple((v-radius, v+radius) for v in inst.xyz[:2])


def _cut_limit(bounds, axis, sign, entry, lateral_gap, required):
    """Largest reach before a projected box violates the requested Euclidean gap."""
    if lateral_gap >= required:
        return None
    near, far = sorted(sign*(entry-x) for x in bounds[axis])
    setback = math.sqrt((required-lateral_gap)*(required+lateral_gap))
    if far <= -setback:
        return None
    return near-setback


def _gaps(part, tap, diameter, reach, required):
    if (part.base_type != "extrude" or not part.profile or part.profile.shape != "rect"
            or part.profile.data.get("corner_radius")
            or part.bosses or tap.at is not None or tap.face not in SIDE_AXIS):
        raise ValueError("expected a lateral tap entering a plain rectangular plate")
    axis, sign = SIDE_AXIS[tap.face]
    cross = 1-axis
    b = part.bbox
    stock = ((b.xmin, b.xmax), (b.ymin, b.ymax), (b.zmin, b.zmax))
    cuts = list(_obstacles(part, tap))
    radius = diameter/2
    for inst in tap.instances:
        v = inst.xyz
        end = v[axis] - sign*reach
        intervals = [(x-radius, x+radius) for x in v[:2]]
        intervals[axis] = sorted((v[axis], end))
        opposite = stock[axis][0 if sign > 0 else 1]
        limits = [(sign*(v[axis]-opposite)-required, "opposite_face")]
        gaps = {name: (min(v[j]-stock[j][0], stock[j][1]-v[j])-radius, "stock")
                for j, name in ((cross, "side_edge"), (2, "plate_face"))}
        for other in tap.instances:
            if other is not inst:
                pair = (math.hypot(v[cross]-other.xyz[cross], v[2]-other.xyz[2])-diameter,
                        f"{tap.name}[{other.index}]")
                gaps["parallel_tap"] = min(gaps.get("parallel_tap", pair), pair)
        fixed_gap, fixed_name = min(gaps.values())
        gaps["opposite_face"] = (sign*(end-opposite), "opposite_face")
        for kind, label, bounds in cuts:
            distances = [max(0., a-d, c-b) for (a, b), (c, d) in zip(intervals, bounds, strict=True)]
            pair = (math.hypot(*distances), label)
            gaps[kind] = min(gaps.get(kind, pair), pair)
            limit = _cut_limit(bounds, axis, sign, v[axis], distances[cross], required)
            if limit is not None:
                limits.append((limit, label))
        gap, nearest = min(gaps.values())
        limit, obstacle = min(limits)
        yield dict(index=inst.index, entry_mm=v, nearest=nearest, gap_mm=gap,
                   fixed_gap_mm=fixed_gap, fixed_nearest=fixed_name,
                   reach_limit_mm=limit, limiting_obstacle=obstacle,
                   clearances=[dict(kind=k, obstacle=name, gap_mm=value) for k, (value, name) in gaps.items()])


def propose_side_tap(part, hole, request, high_thread, reserve):
    from .drill_limits import screen_drill_limits

    trial = request.side_trial
    key = trial.parameter
    if (hole.face not in SIDE_AXIS or hole.type != "tapped" or reserve is None
            or request.thread_error_mm is None or request.min_wall_mm is None):
        raise ValueError("side trial requires a side tap and explicit reserve, thread error and wall")
    if trial.drawing.model != part.name or not trial.drawing.hole_callouts:
        raise ValueError("expected matching drawing with side hole callouts")
    if not any(view.type == hole.face for view in trial.drawing.views):
        raise ValueError("expected a drawing view facing the tap entry")
    data = part.model_dump(mode="json")
    original = data["parameters"].pop(key, None)
    feature, = [f for f in data["features"] if f.get("name") == hole.name]
    if (type(original) not in (float, int) or feature.pop("depth", None) != key
            or re.search(rf"\b{key}\b", str(data))):
        raise ValueError("pilot depth must have a dedicated numeric parameter")
    error = max(_d(request.depth_error_mm), -_d((hole.pilot_depth_tolerance or (0, 0))[0]))
    step = _d(trial.increment_mm)
    minimum = high_thread + reserve + error
    depth = max(_d(original), (minimum/step).to_integral_value(rounding=ROUND_CEILING)*step)
    data["parameters"][key] = float(depth)
    feature["depth"] = key
    data["name"] += "_TapTrial"
    data["part_no"] += "-TAP-TRIAL"
    for field, existing, allowance in (
            ("pilot_depth_tolerance", hole.pilot_depth_tolerance, request.depth_error_mm),
            ("thread_depth_tolerance", hole.thread_depth_tolerance, request.thread_error_mm)):
        low, high = existing or (0., 0.)
        if allowance:
            feature[field] = dict(lower=min(low, -allowance), upper=max(high, allowance))
    spec = PartSpec.model_validate(data)
    resolved = resolve_part(spec)
    tap = next(h for h in resolved.holes if h.name == hole.name)
    axial = screen_drill_limits(spec, hole.name, request.model_copy(update={"side_trial": None}))
    reach = axial["straight_depth_mm"][1] + request.cutter_mm[1]/(2*math.tan(
        math.radians(request.included_angle_deg[0]/2)))
    gaps = list(_gaps(resolved, tap, max(tap.nominal, request.cutter_mm[1]), reach, trial.min_gap_mm))
    # Keep the limiting obstacle per instance. The closest cut at the trial
    # depth need not be the one that caps further travel.
    limits = [(request.stock_mm[0]-request.min_wall_mm, "tip_wall", None)]
    limits.extend((g["reach_limit_mm"], g["limiting_obstacle"], g["index"]) for g in gaps)
    ceiling = min(value for value, _, _ in limits)
    active = [dict(obstacle=name, index=i) for value, name, i in limits if abs(value-ceiling) <= 1e-8]
    fixed = [g["index"] for g in gaps if g["fixed_gap_mm"] < trial.min_gap_mm]
    upper = ceiling - (reach-float(depth))
    lower = max(float(original), float(minimum))
    envelope = dict(minimum_depth_mm=lower, maximum_depth_mm=upper, limiting_obstacles=active,
                    fixed_conflicts=fixed, trial_headroom_mm=upper-float(depth),
                    continuous_window_mm=[] if fixed or lower > upper else [lower, upper],
                    production_release=False)
    findings = check_part(resolved)
    issues = list(axial["issues"]) + list(axial["pending"])
    if any(g["gap_mm"] < trial.min_gap_mm for g in gaps):
        issues.append("projected_gap")
    if any(f["severity"] == "error" or f["target"] == hole.name for f in findings):
        issues.append("part_rules")
    result = dict(depth_mm=float(depth), depth_envelope=envelope, axial=axial, gaps=gaps, reach_mm=reach, issues=issues,
                  findings=findings, callout=tap.callout, selected=None, production_release=False)
    if not issues:
        drawing = trial.drawing.for_trial(spec.name, "AI 侧孔试算，深度和偏差需工艺复核，禁止投产。")
        result["selected"] = dict(part_spec=spec.model_dump(mode="json", exclude_none=True),
                                  drawing_spec=DrawingSpec.model_validate(drawing.model_dump()).model_dump(
                                      mode="json", exclude_none=True))
    return result
