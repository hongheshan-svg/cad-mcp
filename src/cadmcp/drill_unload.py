"""Geometric handoff after drilling: park, open vertically, lift, then extract along +Y."""
from copy import deepcopy
from decimal import ROUND_CEILING, ROUND_FLOOR

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir import AssemblySpec, DrawingSpec
from .ir.common import Strict
from .slot_layout import Allowance, Length, Position, _d


_OUTWARD = {"StopA": (1, -1), "StopB": (1, -1), "StopX": (0, -1),
            "PushX": (0, 1), "PushY": (1, 1)}


class EdgeRetraction(Strict):
    stroke_mm: Length = Field(description="接触后沿工件外法向单调直退的名义行程")
    error_mm: Allowance = Field(description="到位偏差和保持漂移的单边上界，含过冲")
    bottom_mm: Position = Field(description="随动件相对进刀面的最低点。闭合 bounds 覆盖完整随动件及横向误差，固定座另列")

    @model_validator(mode="after")
    def positive_range(self):
        if self.error_mm >= self.stroke_mm:
            raise ValueError("edge retraction must have positive guaranteed travel")
        return self


class PlateUnload(Strict):
    basis: Label = Field(max_length=1024, description="退刀停放、保持抬起、侧向松开、移载净空及行程依据。仅作几何试算")
    park_mm: tuple[Position, Position] = Field(description="闭合时从 home 直线退至该点，整个刀柄投影须避开移载区和上升件")
    exit_y_mm: Length = Field(description="向正 Y 平移距离，含可用机器行程限制")
    xy_loss_mm: Allowance = Field(description="转运轨迹、外形、定位及终点的单边平面损失上界")
    lift_max_mm: Length = Field(description="考虑外部约束后的工件最大抬升量，含误差")
    lift_step_mm: Length = Field(ge=1e-6)
    lift_error_mm: Allowance
    opening_loss_mm: Allowance = Field(description="完全回程时除压臂弯曲外的最坏开口损失，含保持漂移、压头及运动偏差")
    opening_limit_mm: Length = Field(description="上方结构允许的最大抬升行程，已扣运动偏差及净空")
    edge_release: dict[Label, EdgeRetraction] | None = Field(
        default=None, description="三挡两推全部沿各自外法向撤离。工件原位保持，完全让开后才允许抬升试算")

    @model_validator(mode="after")
    def complete_release(self):
        if self.edge_release is not None and self.edge_release.keys() != _OUTWARD.keys():
            raise ValueError("provide all five edge retractions: StopA, StopB, StopX, PushX, PushY")
        return self


def _release(box, setup, required, gap, park_margin):
    """Sweep from the closed pose through overtravel. Use only held poses for extraction."""
    edges = setup.contacts.edges
    commands = setup.unload.edge_release
    held, swept, report = {}, {}, {}
    for name, (axis, sign) in _OUTWARD.items():
        cmd, bound = commands[name], setup.bounds[name]
        if _d(cmd.bottom_mm) > -_d(edges.depth_mm)-_d(edges.size_mm)/2-_d(edges.error_mm):
            raise ValueError("edge bottom does not cover the full contact block: "+name)
        stroke, error = map(_d, (cmd.stroke_mm, cmd.error_mm))
        lo, hi = list(map(_d, bound.low_mm)), list(map(_d, bound.high_mm))
        # Project onto the outward normal, retaining the inward overhang of the closed bound.
        face = (box.xmax, box.ymax)[axis] if sign > 0 else (box.xmin, box.ymin)[axis]
        inner = lo[axis] if sign > 0 else hi[axis]
        minimum = required+error+sign*(_d(face)-inner)
        outer = hi if sign > 0 else lo
        outer[axis] += sign*(stroke+error)
        swept[name] = (tuple(lo), tuple(hi), _d(cmd.bottom_mm), _d(bound.top_mm))
        margin = stroke-minimum
        issues = ["release_distance"] if margin < 0 else []
        reserve = park_margin(lo[0], hi[0], lo[1], hi[1])
        if reserve < 0:
            issues.append("park_footprint")
        (lo if sign > 0 else hi)[axis] += sign*(stroke-error)
        held[name] = lo, hi
        delta = [0., 0., 0.]
        delta[axis] = sign*cmd.stroke_mm
        report[name] = dict(offset_mm=delta, min_stroke_mm=float(minimum), margin_mm=float(margin),
                            park_margin_mm=float(reserve), held_low_mm=list(map(float, lo)),
                            held_high_mm=list(map(float, hi)),
                            issues=issues, obstacles=[])
    # The five motions need not be synchronised. Test all relative timings, including
    # one member still closed while another is already at its furthest position.
    for name, (lo, hi, bottom, top) in swept.items():
        for other, bound in setup.bounds.items():
            if other == name:
                continue
            if other in swept:
                a, b, low, high = swept[other]
                if low >= top+gap:
                    continue
            else:
                a, b = tuple(map(_d, bound.low_mm)), tuple(map(_d, bound.high_mm))
                high = _d(bound.top_mm)
                if other in setup.contacts.clamps:
                    high += _d(setup.arm.cylinder.usable_stroke_mm)
            if bottom >= high+gap or any(lo[i] >= b[i]+gap or a[i] >= hi[i]+gap for i in (0, 1)):
                continue
            report[name]["obstacles"].append(other)
        if report[name]["obstacles"]:
            report[name]["issues"].append("release_sweep")
    return held, report


def unload_envelope(model, request, setup):
    """Use held edge positions after release and closed bounds for fixed obstacles."""
    data, box = setup.unload, model.bbox
    gap, loss, distance = map(_d, (request.min_gap_mm, data.xy_loss_mm, data.exit_y_mm))
    x0, x1 = _d(box.xmin)-loss, _d(box.xmax)+loss
    y0, y1 = _d(box.ymin)-loss, _d(box.ymax)+distance+loss
    # The tool stays parked. Bound the full stack independently of its final Z.
    radius = max(_d(request.limits.cutter_mm[1]), *(_d(s.diameter_max_mm)
                  for s in request.holder.values()))/2+_d(request.radial_error_mm)
    px, py = map(_d, data.park_mm)

    def park_margin(left, right, front, back):
        dx = max(left-px, px-right, _d(0))
        dy = max(front-py, py-back, _d(0))
        return (dx*dx+dy*dy).sqrt()-radius-gap

    held, release = {}, {}
    if data.edge_release:
        held, release = _release(box, setup, gap+loss, gap, park_margin)
    conflicts = []
    stock_conflict = park_margin(x0, x1, y0, y1) < 0
    drive_names = {"Drive_"+name for name in setup.contacts.clamps}
    floor, last = [], []
    for name, bound in setup.bounds.items():
        if name in held:
            (left, front), (right, back) = held[name]
        else:
            left, front = map(_d, bound.low_mm)
            right, back = map(_d, bound.high_mm)
        moving = name in setup.contacts.clamps
        if (moving or name in drive_names) and park_margin(left, right, front, back) < 0:
            conflicts.append(name)
        if left >= x1+gap or right <= x0-gap or back <= y0-gap:
            continue
        # A forward obstacle beyond the requested stop is not part of this transfer.
        if front >= y1+gap:
            continue
        last.append((back+gap-y0, name))
        if not moving:
            floor.append((_d(bound.top_mm), name))
    top = max(h for h, _ in floor)  # A registered support pad always lies under the stock.
    required_y = max(d for d, _ in last)
    error, step = map(_d, (data.lift_error_mm, data.lift_step_mm))
    bottom = max(_d(0), top+_d(request.limits.stock_mm[1])+gap)
    command = ((bottom+error)/step).to_integral_value(rounding=ROUND_CEILING)*step
    stroke = _d(setup.arm.cylinder.usable_stroke_mm)
    issues = []
    if any(row["issues"] for row in release.values()):
        issues.append("edge_release")
    if stock_conflict or conflicts:
        issues.append("park_footprint")
    if distance < required_y:
        issues.append("exit_distance")
    if command+error > _d(data.lift_max_mm):
        issues.append("lift_travel")
    if stroke > _d(data.opening_limit_mm):
        issues.append("overhead")
    return dict(basis=data.basis, issues=issues, park_conflicts=conflicts, park_over_stock=stock_conflict,
                **({"edge_release": release} if release else {}),
                park_radius_mm=float(radius), stock_max_mm=request.limits.stock_mm[1],
                floor_sources=sorted(k for h, k in floor if h == top), floor_top_mm=float(top),
                required_exit_y_mm=float(required_y), exit_margin_mm=float(distance-required_y),
                exit_sources=sorted(k for d, k in last if d == required_y),
                min_lift_mm=float(command), production_release=False)


def unload_window(data, envelope, gap, stroke, deflection):
    low, error, step = map(_d, (envelope["min_lift_mm"], data.lift_error_mm, data.lift_step_mm))
    losses = _d(deflection)+_d(data.opening_loss_mm)
    opening = _d(stroke)-losses
    high = min(opening-_d(gap), _d(data.lift_max_mm))-error
    upper = (high/step).to_integral_value(rounding=ROUND_FLOOR)*step
    return dict(lift_grid_mm=[float(low), float(upper)] if low <= upper else None,
                available_opening_mm=float(opening), required_stroke_mm=float(low+error+_d(gap)+losses),
                max_floor_top_mm=(float(upper-error-_d(gap)-_d(envelope["stock_max_mm"]))
                                  if upper >= error else None),
                opening_margin_mm=float(opening-low-error-_d(gap)),
                trial_lift_mm=float(low) if low <= upper else None, exit_y_mm=data.exit_y_mm)


def unload_poses(trial, setup, arm):
    """Alternative nominal poses for CAD review. Keep moving joints in the assembly frame."""
    window = arm["trial"]["unload_window"]
    lift, exit_y = window["trial_lift_mm"], window["exit_y_mm"]
    stroke = setup.arm.cylinder.usable_stroke_mm
    released = arm["unload"]["edge_release"]
    poses = {}
    for phase, title, y, z in (("Open", "开夹退挡", 0., 0.), ("Lift", "工件抬升", 0., lift),
                               ("Exit", "工件退出", exit_y, lift)):
        spec = deepcopy(trial["assembly"])
        spec.update(name=spec["name"]+phase, part_no=spec["part_no"]+"-"+phase.upper(), title=title+"试装")
        for component in spec["components"]:
            key, place = component["id"], component["place"]
            if key == "Workpiece":
                delta = (0., y, z)
            elif key in released:
                delta = released[key]["offset_mm"]
            elif key.startswith(("Tip", "Arm", "Seat")):
                delta = (0., 0., stroke)
            else:
                continue
            place["offset"] = [v+d for v, d in zip(place["offset"], delta)]
        for site in spec["mounting_sites"]:
            site["entry_mm"][2] += stroke
        sheet = deepcopy(trial["drawing"])
        sheet.update(name=spec["name"]+"_Assembly", model=spec["name"],
                     notes=[title+"名义位，仅作几何复核。", "三挡两推已撤，压臂与座同步上移。", "未含驱动和移载机构，禁止投产。"])
        poses[phase] = dict(assembly=AssemblySpec(**spec).model_dump(mode="json"),
                            drawing=DrawingSpec(**sheet).for_ai().planning_payload(),
                            production_release=False)
    return poses
