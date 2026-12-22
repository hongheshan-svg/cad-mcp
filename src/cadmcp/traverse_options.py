"""Compare traverse hardware on one unchanged pair of workpiece targets."""
from typing import Annotated

from pydantic import Field

from .drawing_delivery import Label
from .guided_axis import _Input, plan_guided_axis
from .ir import DrawingSpec
from .ir.resolve import resolve_part
from .selection_order import Priorities, shortlist
from .traverse_layout import RailEndObstacle, TraverseHardware, TraverseLayout, _mm, plan_traverse_layout

Rank = Annotated[int, Field(ge=0, le=10**12)]
Code = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,15}$")]


class TraverseAssessment(_Input):
    basis: Label = Field(description="整套方案风险、端部限位、接口、同口径报价和制造安装评审依据")
    risk: Rank
    total_cost_minor: Rank | None = None
    manufacturing: Rank | None = None
    installation: Rank | None = None


class RailChange(_Input):
    """Single-row replacement on a NEW plate. Keep the coupling centred on the runner."""
    basis: Label
    carriage_length_mm: float = Field(gt=0, le=1e5)
    installed_height_mm: float = Field(gt=0, le=1e4)
    pitch_parameter: Label
    thread: str = Field(pattern=r"^M[1-9][0-9]?$")
    depth_mm: float = Field(gt=0, le=1e4)
    pilot_mm: float = Field(gt=0, le=1e4)
    minimum_floor_mm: float = Field(gt=0, le=1e4)


class HardwareOption(TraverseHardware):
    rail_change: RailChange | None = None
    rear_growth_mm: Annotated[float, Field(ge=-1e8, le=1e8)] = Field(
        description="同一安装面下，候选后端比旧件多占的轴向空间，含相关附件")


class TraverseOptions(_Input):
    basis: Label = Field(description="支承长度边界与成本口径。原件保位用 installed，保留硬件重排用 reposition")
    currency: Annotated[str, Field(pattern="^[A-Z]{3}$")]
    max_support_mm: Annotated[float, Field(gt=0, le=1e8)]
    rear_clearance_mm: Annotated[float, Field(ge=0, le=1e8)] = Field(description="原后端以外可用净空间，已扣偏差和维护空间")
    end_web_mm: Annotated[float, Field(gt=0, le=1e6)] = Field(description="端孔钻尖到导轨攻牙包络保留的轴向肉厚，含加工误差")
    drawing_scale: Annotated[float, Field(gt=0, le=10)] | None = None
    replacements: dict[Code, HardwareOption] = Field(min_length=1, max_length=16)
    assessments: dict[Code, TraverseAssessment] = Field(default_factory=dict)


def _drawing(req, trial, scale, stroke, rail):
    part = trial["blank"]["part"]
    notes = []
    for feature in part["features"]:
        if feature["feature"] == "pocket" and feature["face"] in ("top", "bottom"):
            rect = feature["profile"]
            # The plate is centred. Relate the slot edge to the same X datum
            # as the top hole table, even after the cylinder end has moved.
            length = req.blank.length_parameter
            x = f"({length})/2+({rect['center'][0]})-({rect['width']})/2"
            face = "顶面" if feature["face"] == "top" else "底面"
            notes.append(f"{face}宽 [[={rect['width']}]] 的槽，近孔表 X0 端槽沿距该端 [[={x}]]。")
    if any(f["rule"] == "R018" for f in trial["blank"]["rules"]["findings"]):
        notes.append("材料密度记录不一致，图示质量待核，禁止用于选型。")
    return DrawingSpec(
        model=part["name"], sheet="A2", orientation="landscape", scale=scale, projection="first_angle",
        views=[dict(type=t) for t in ("front", "top", "bottom", "left")]+[dict(type="iso", scale=scale*.24)],
        sections=[dict(kind="full", view="front", through=[req.blank.rail_feature], label="A")],
        hole_table=True, part_left_reserve_mm=25,
        title_block=dict(designer="AI", revision="T1", Project=req.transfer.project, Quantity="1"),
        notes=["新毛坯布局试件，禁止投产。不得在原件上直接改孔。",
               f"按行程 {float(stroke):g} mm、轨长 {float(rail):g} mm 试排，型号及安装待核。",
               f"导轨安装孔共 {len(trial['hole_centers_mm'])} 处，位置按孔表复核。",
               "两端限位、缓冲、随动空间与端部余量另核。", *notes]).model_dump(mode="json")


def _end_limits(req, web, change=None):
    """Conservative axial separation where end drills and the rail row overlap in YZ."""
    holes = resolve_part(req.blank.part).holes
    row, = [h for h in holes if h.name == req.blank.rail_feature]
    radius = max(row.nominal, row.max_dia, float(change.thread[1:]) if change else 0.)/2
    _, y, z = row.instances[0].xyz
    limits = {"low": 0., "high": 0.}
    for h in holes:
        if h.face not in ("left", "right"):
            continue
        side = "low" if h.face == "right" else "high"
        envelope = max(h.max_dia, h.nominal)/2
        for _, cy, cz in (i.xyz for i in h.instances):
            if (abs(y-cy) > radius+envelope+web or cz-envelope > z+web
                    or (not change and cz+envelope < z-row.depth-row.drill_point_depth-web)):
                continue
            limits[side] = max(limits[side], h.depth+h.drill_point_depth+radius+web)
    return limits


def _apply_end_limits(req, limits):
    axis = req.transfer.traverse.drive
    if req.replacement:
        hw = req.replacement
        offsets = [hw.hole_offsets_mm[0], hw.rail_length_mm-hw.hole_offsets_mm[-1]]
    else:
        offsets = [req.rail_holes_mm[0]-axis.rail_mm[0], axis.rail_mm[1]-req.rail_holes_mm[-1]]
    rules = req.support_fit.end_obstacles
    for side, distance in zip(("low", "high"), offsets):
        inset = limits[side]-distance
        if inset <= 0:
            continue
        name = "rail_tap_web_"+side
        if any(o.name.strip().casefold() == name for o in rules):
            raise ValueError("reserved automatic rail tap obstacle name")
        rules.append(RailEndObstacle(name=name, basis="端孔全深含钻尖及导轨牙外径包络",
                                     end=side, inset_mm=0., error_mm=0., clearance_mm=inset, datum="hole_pattern"))


def _limits(req, travel):
    """Necessary spans, independent of any choice of mounting datum."""
    b = req.budget
    stroke = _mm(req.min_drive_reserve_mm)
    guide = max(_mm(req.min_guide_reserve_mm), _mm(b.guide_reserve_mm)+_mm(b.guide_error_mm))
    error = _mm(b.drive_error_mm)
    need = travel+max(stroke, error+_mm(b.retract_reserve_mm))+max(stroke, error+_mm(b.extend_reserve_mm))
    a, c = map(_mm, req.transfer.traverse.drive.carriage_mm)
    return need, c-a+2*(guide+error)


def _installed(req, baseline):
    result = plan_guided_axis(baseline["before"]["request"], budget=req.budget)
    issues = list(result["issues"])
    margins = result["budget_study"]
    if not margins or not margins["evaluated"]:
        raise ValueError("both traverse targets must be defined")
    lo, hi = result["request"]["required_offsets_mm"]
    d0, d1 = result["drive_offsets_mm"]
    g0, g1 = result["guide_offsets_mm"]
    if min(_mm(lo)-_mm(d0), _mm(d1)-_mm(hi)) < _mm(req.min_drive_reserve_mm):
        issues.append("drive_reserve_insufficient")
    if min(_mm(lo)-_mm(g0), _mm(g1)-_mm(hi)) < _mm(req.min_guide_reserve_mm):
        issues.append("guide_reserve_insufficient")
    reserve = max(_mm(req.min_guide_reserve_mm), _mm(req.budget.guide_reserve_mm)+_mm(req.budget.guide_error_mm))
    if min(_mm(d0)-_mm(g0), _mm(g1)-_mm(d1)) < reserve+_mm(req.budget.drive_error_mm):
        issues.append("unrestrained_guide_budget_insufficient")
    fit = req.support_fit
    rail = req.transfer.traverse.drive.rail_mm
    gaps = dict(low=_mm(rail[0])-_mm(req.support_mm[0]), high=_mm(req.support_mm[1])-_mm(rail[1]))
    if min(gaps.values()) < _mm(fit.edge_error_mm)+_mm(fit.edge_reserve_mm):
        issues.append("rail_support_edge")
    for obstacle in fit.end_obstacles:
        if gaps[obstacle.end] < _mm(obstacle.inset_mm)+_mm(obstacle.error_mm)+_mm(obstacle.clearance_mm):
            issues.append("end_obstacle:"+obstacle.name)
    if result["contacts"][0]["contact_offset_mm"] != lo:
        issues.append("fixed_stop_not_at_low_target")
    return result, issues


def compare_layouts(req: TraverseLayout, options: TraverseOptions):
    """Report each failure. Never edit the source plate or change a target to fit."""
    if req.replacement or not req.blank or not req.support_fit or not req.support_fit.optimize_extension:
        raise ValueError("start from installed hardware with a trial blank, budget and optimized support grid")
    keys = ["installed", "reposition", *options.replacements]
    if len(set(k.casefold() for k in keys)) != len(keys) or set(options.assessments)-set(keys):
        raise ValueError("reserved, duplicate or unregistered traverse option")
    axis = req.transfer.traverse.drive
    old_length = _mm(req.support_mm[1])-_mm(req.support_mm[0])

    def support_limit(growth):
        return min(_mm(options.max_support_mm), old_length+_mm(options.rear_clearance_mm)-_mm(growth))

    limits = _end_limits(req, options.end_web_mm)
    original = req.model_copy(deep=True)
    _apply_end_limits(original, limits)
    baseline = plan_traverse_layout(original, support_limit_mm=support_limit(0))
    installed, failed = _installed(original, baseline)
    low, high = map(_mm, baseline["target_offsets_mm"])
    stroke_min, extra = _limits(req, high-low)
    old_rail = _mm(axis.rail_mm[1])-_mm(axis.rail_mm[0])
    rows, scores, unknown_risk = {}, {}, []
    for key in keys:
        option = options.replacements.get(key)
        stroke = _mm(option.stroke_mm if option else axis.stroke_mm)
        rail = _mm(option.rail_length_mm) if option else old_rail
        limit = support_limit(option.rear_growth_mm if option else 0)
        length = old_length if key == "installed" else None
        change = option.rail_change if option else None
        span = extra
        if change:
            a, b = map(_mm, axis.carriage_mm)
            span += _mm(change.carriage_length_mm)-(b-a)
        row = dict(stroke_mm=float(stroke), rail_length_mm=float(rail),
                   support_limit_mm=float(limit),
                   stroke_shortfall_mm=float(max(0, stroke_min-stroke)),
                   min_rail_for_full_stroke_mm=float(stroke+span),
                   rail_shortfall_mm=float(max(0, stroke+span-rail)))
        if key == "installed":
            row["axis"] = installed
            issues = list(failed)
        else:
            if option:
                trial_req = req.model_copy(deep=True)
                trial_req.replacement = TraverseHardware(**option.model_dump(exclude={"rear_growth_mm", "rail_change"}))
                trial_req.blank.trial_name += "_"+key
                trial_req.blank.trial_part_no += "-"+key
                try:
                    if change:
                        half = change.carriage_length_mm/2
                        trial_req.transfer.traverse.drive.carriage_mm = [-half, half]
                        row["rail_change"] = change.model_dump()
                    _apply_end_limits(trial_req, _end_limits(req, options.end_web_mm, change) if change else limits)
                    result = plan_traverse_layout(trial_req, support_limit_mm=limit, rail_change=change)
                except ValueError as exc:
                    rows[key] = dict(row, issues=["invalid_layout"], detail=str(exc), feasible=False)
                    continue
            else:
                result = baseline
            issues = list(result["issues"])
            minimum = result["minimum_support_mm"]
            if minimum is not None:
                rear = _mm(minimum)-old_length+_mm(option.rear_growth_mm if option else 0)
                row.update(minimum_support_mm=minimum, minimum_rear_shift_mm=float(rear),
                           rear_shortfall_mm=float(max(0, rear-_mm(options.rear_clearance_mm))))
            trial = result["trial"]
            row["fit"] = result.get("support_fit")
            if trial:
                length = _mm(trial["length_mm"])
                row["trial"] = trial
                row["rail_tap_end_distances_mm"] = [trial["hole_centers_mm"][0]-trial["support_mm"][0],
                                                     trial["support_mm"][1]-trial["hole_centers_mm"][-1]]
            else:
                # Without a grid solution any reserve of the initial extension
                # belongs to the seed pose, not to an optimized installation.
                if "no_support_fit_on_grid" in issues:
                    issues = [s for s in issues if s not in {"drive_reserve_insufficient", "stroke_too_short",
                                                            "guide_reserve_insufficient", "support_too_short"}]
                issues.append("no_layout")
        if row["stroke_shortfall_mm"]:
            issues.append("insufficient_working_stroke")
        if row["rail_shortfall_mm"]:
            issues.append("insufficient_full_stroke_support")
        if length is not None:
            row["rear_shift_mm"] = float(length-old_length+_mm(option.rear_growth_mm if option else 0))
            if length > limit:
                issues.append("support_length_limit")
        # Stop/load/control evidence is never inferred from spare stroke.
        hard = set(issues)-{"independent_high_stop_required", "low_stop_before_full_extension"}
        review = options.assessments.get(key)
        if not hard:
            if options.drawing_scale and "trial" in row:
                row["drawing"] = _drawing(req, row["trial"], options.drawing_scale, stroke, rail)
            if review is None:
                unknown_risk.append(key)
            else:
                scores[key] = Priorities(review.risk, review.total_cost_minor,
                                         review.manufacturing, review.installation)
        rows[key] = dict(row, issues=list(dict.fromkeys(issues)), feasible=not hard,
                         assessment=review.model_dump() if review else None)
    selection = shortlist(scores, cost_field="total_cost_minor")
    if unknown_risk:
        selection.update(status="incomplete_comparison", preferred=[], comparisons=[],
                         criterion="residual_risk", missing=unknown_risk)
    source = options.model_dump(mode="json")
    for hardware in source["replacements"].values():
        if hardware["rail_change"] is None:
            hardware.pop("rail_change")
    return dict(source=source, target_offsets_mm=baseline["target_offsets_mm"],
                rail_tap_min_end_distances_mm=limits,
                minimum_stroke_mm=float(stroke_min), candidates=rows, comparison=selection,
                scope="axial_geometry_only", production_release=False, purchase_authorized=False,
                motion_authorized=False)
