"""Screen blind side taps at fixed centres and optionally relocate a complete carriage grid."""
from fractions import Fraction
import math

from pydantic import Field, model_validator

from .blind_screw import blind_screw
from .cross_drill import check_cross_drill
from .drawing_delivery import Label
from .guided_axis import GuidedAxis
from .ir import DrawingSpec, PartSpec
from .ir.part import SizeDeviation
from .ir.common import Strict
from .ir.resolve import SIDE_AXIS, resolve_part
from .rules import check_part
from .slot_layout import Allowance, Length


class SideShift(Strict):
    trial_name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
    trial_part_no: str = Field(pattern=r"^TEST-[A-Za-z0-9_-]+$")
    mounts: Label
    axes: dict[Label, GuidedAxis] = Field(min_length=1, max_length=16)
    rail_width_mm: Length = Field(description="固定垂直导轨最大投影宽度，关于板局部 Y=0 对称")
    min_rail_gap_mm: Allowance
    min_end_margin_mm: Allowance
    step_mm: Length
    max_shift_mm: Length


class SideFastening(Strict):
    basis: Label = Field(description="配套夹持厚度、长度候选、加工偏差、工况和允许余量的依据，假设须注明")
    side_taps: Label
    grip_mm: Length = Field(description="从配套件头下支承面至螺纹入口，含垫片、间隙")
    grip_error_mm: Allowance
    lengths_mm: list[Length] = Field(min_length=1, max_length=64, description="候选头下长度，不推定已采购")
    length_error_mm: Allowance
    min_projection_mm: Length = Field(description="最小伸入，须自行包含端部不完整牙等损失")
    min_thread_margin_mm: Allowance
    min_thread_depth_mm: Length = Field(description="计入负偏差后的最小攻牙深度，不代表有效旋合")
    min_tap_runout_mm: Length = Field(description="最短底孔直段减最深攻牙的要求，不计钻尖")
    min_wall_mm: Length
    position_error_mm: Allowance = Field(description="每对孔三轴相对位置独立不利偏差上限，含入口平面误差")
    diameter_error_mm: Allowance = Field(description="各直径的非负增量上界，含螺纹外包络、底钻、通孔和沉孔")
    counterbore_depth_error_mm: Allowance
    thread_depth_error_mm: Allowance
    pilot_depth_error_mm: Allowance
    point_angle_error_deg: Allowance
    depth_step_mm: Length
    trial_length_mm: Length
    trial_name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
    trial_part_no: Label
    trial_title: Label
    drawing_scale: Length
    runner: SideShift | None = Field(None, description="另按指定螺钉计算四孔与滑块沿 −Y 同移的方案。两种候选独立审查")

    @model_validator(mode="after")
    def limits(self):
        if (len(set(self.lengths_mm)) != len(self.lengths_mm) or self.trial_length_mm not in self.lengths_mm
                or min(self.lengths_mm) <= self.length_error_mm or self.grip_mm <= self.grip_error_mm):
            raise ValueError("require positive grip and length limits and one requested length in distinct candidates")
        if self.depth_step_mm < .001:
            raise ValueError("depth increment below 0.001 mm")
        return self


def _f(x):
    return Fraction(str(x))


def _groups(model, q):
    tap, = [h for h in model.holes if h.name == q.side_taps]
    seats = [h for h in model.holes if h.face in ("top", "bottom") and h.cbore]
    if (model.base_type != "extrude" or model.profile.shape != "rect" or model.bosses
            or tap.face not in SIDE_AXIS or tap.at is not None or tap.slot or tap.type != "tapped"
            or tap.through or not tap.thread_depth or not tap.drill_point_depth or tap.csink
            or tap.drill_point_exit_depth is not None or not seats or
            any(not h.through or h.slot or h.at is not None or h.intermediate_recesses for h in seats)):
        raise ValueError("require straight blind side taps and opposing-face through counterbores on a rectangular plate")
    for tolerance, error in [(tap.thread_depth_tolerance, q.thread_depth_error_mm),
                             (tap.pilot_depth_tolerance, q.pilot_depth_error_mm),
                             *((h.counterbore_depth_tolerance, q.counterbore_depth_error_mm) for h in seats)]:
        if tolerance and max(map(abs, tolerance)) > error:
            raise ValueError("trial error bound does not cover source depth tolerance")
    if len(tap.instances)*sum(len(h.instances) for h in seats) > 128:
        raise ValueError("limit to 128 side/face bore pairs per trial")
    angle = math.degrees(2*math.atan(tap.drill/(2*tap.drill_point_depth)))
    if not q.point_angle_error_deg < min(angle, 180-angle):
        raise ValueError("invalid point angle limits")
    return tap, seats, angle


def _wall(tap, seats, angle, q, thread, pilot, *, nominal=False, shift=0.):
    """Use enclosing cuts. The cone fits inside the longest, widest, sharpest drill."""
    axis, sign = SIDE_AXIS[tap.face]
    cross = 1-axis
    err = 0. if nominal else q.position_error_mm
    diam = 0. if nominal else q.diameter_error_mm
    results = []
    for a in tap.instances:
        for seat in seats:
            d, depth = seat.cbore
            for b in seat.instances:
                ahead = sign*(a.xyz[axis]-b.xyz[axis])-err+shift
                if ahead <= 0:
                    raise ValueError("side entry plane too close to face hole centre")
                offset = max(0., abs(a.xyz[cross]-b.xyz[cross])-err)
                top = (b.xyz[2]-a.xyz[2])*b.normal[2]
                depth_max = depth+(0. if nominal else q.counterbore_depth_error_mm)
                for feature, diameter, floor in (("seat", d, top-depth_max-err),
                                                  ("through", seat.drill, top-seat.depth-err)):
                    gap = check_cross_drill(
                        a_mm=ahead, b_mm=offset, floor_mm=floor, top_mm=top+err,
                        top_diameter_mm=diameter+diam, drill_diameter_mm=tap.drill+diam,
                        drill_depth_mm=pilot+(0. if nominal else q.pilot_depth_error_mm),
                        point_angle_deg=angle-(0. if nominal else q.point_angle_error_deg),
                        thread_diameter_mm=tap.nominal+diam,
                        thread_depth_mm=thread+(0. if nominal else q.thread_depth_error_mm))
                    results.append(dict(side=a.index, group=seat.name, mount=b.index, feature=feature, **gap))
    return min(results, key=lambda row: row["gap_mm"])


def _stack(q, length, thread, pilot):
    values = dict(min_projection_mm=q.min_projection_mm, min_thread_margin_mm=q.min_thread_margin_mm)
    for name, value in (("length", length), ("grip", q.grip_mm), ("thread_depth", thread), ("pilot_depth", pilot)):
        error = getattr(q, name+"_error_mm")
        values.update({name+"_mm": value, name+"_lower_mm": -error, name+"_upper_mm": error})
    return dict(length_mm=length, **blind_screw(values))


def _revision(part, q, thread, pilot):
    trial = part.model_copy(deep=True)
    trial.name, trial.part_no, trial.title = q.trial_name, q.trial_part_no, q.trial_title
    feature, = [f for f in trial.features if f.name == q.side_taps]
    for key, value, attr, error in (
        ("TrialThread", thread, "thread_depth", q.thread_depth_error_mm),
        ("TrialPilot", pilot, "depth", q.pilot_depth_error_mm),
    ):
        trial.parameters[key] = value
        setattr(feature, attr, key)
        tolerance = "thread_depth_tolerance" if attr == "thread_depth" else "pilot_depth_tolerance"
        if error:
            setattr(feature, tolerance, SizeDeviation(lower=-error, upper=error))
    trial = PartSpec.model_validate(trial.model_dump())
    resolved = resolve_part(trial)
    group, _, _ = _groups(resolved, q)
    if (group.thread_depth, group.depth) != (thread, pilot):
        raise ValueError("trial depth readback failed")
    views = ["front", "top", "bottom", "left", "back", "iso"]
    if any(h.face == "right" for h in resolved.holes):
        views.append("right")
    drawing = DrawingSpec(model=trial.name, sheet="A2", orientation="landscape", scale=q.drawing_scale,
                          views=[dict(type=v) for v in views], hole_table=True, sections="auto",
                          title_block=dict(designer="AI", revision="T1"),
                          notes=["固定孔位、减深试件。只限新制，禁止采购、加工或运行。",
                                 "钻深按圆柱直段计，钻尖另计。攻牙深度和深度偏差须经工艺确认。",
                                 "复核牙型、丝锥切削锥、螺钉实际旋合、强度及装拆空间。"])
    return dict(part=trial.model_dump(mode="json", exclude_none=True),
                drawing=drawing.model_dump(mode="json", exclude_unset=True) | {"kind": "drawing"},
                rules=check_part(resolved), volume_mm3=resolved.volume_mm3, mass_kg=resolved.mass_kg)


def _joint_trial(part, q, tap, seats, angle, step, extra_steps, upper):
    """Keep the four seat diameters. Test the least stock removal for the requested screw."""
    from .runner_shift import RunnerShift, _grid, _holes

    r = q.runner
    if (tap.face != "back" or len(seats) != 1 or seats[0].name != r.mounts
            or seats[0].face != "top"):
        raise ValueError("runner requires one top mounting grid and back taps")
    if (r.trial_name.casefold() in (part.name.casefold(), q.trial_name.casefold())
            or r.trial_part_no.casefold() in (part.part_no.casefold(), q.trial_part_no.casefold())):
        raise ValueError("provide unique trial identities for both alternatives")
    primary, *others = r.axes
    req = RunnerShift(station=primary, axis=r.axes[primary], shared_axes={k: r.axes[k] for k in others},
                      trial_name=r.trial_name, trial_part_no=r.trial_part_no, trial_title=q.trial_title,
                      side_taps=tap.name, mounts=r.mounts, rail_width_mm=r.rail_width_mm,
                      min_wall_mm=q.min_wall_mm, min_rail_gap_mm=r.min_rail_gap_mm,
                      relative_position_bound_mm=q.position_error_mm, min_end_margin_mm=r.min_end_margin_mm,
                      step_mm=r.step_mm, max_shift_mm=r.max_shift_mm)
    longest = (_f(q.trial_length_mm)+_f(q.length_error_mm)-_f(q.grip_mm)+_f(q.grip_error_mm))
    minimum = max(_f(q.min_thread_depth_mm), longest+_f(q.min_thread_margin_mm))
    index = math.ceil((minimum+_f(q.thread_depth_error_mm))/step)
    t, p = float(index*step), float((index+extra_steps)*step)
    report = dict(thread_mm=t, pilot_mm=p, selected=None, production_release=False,
                  purchase_authorized=False, status="hold")
    if index > upper:
        return dict(report, hold_reason="original_depth_limit")
    report["screw"] = _stack(q, q.trial_length_mm, t, p)
    if report["screw"]["failures"]:
        return dict(report, hold_reason="screw_limits")

    # The intermediate depth variant is never emitted as the final trial.
    revision = _revision(part, q, t, p)
    candidate = PartSpec.model_validate(revision["part"])
    candidate.name, candidate.part_no = part.name, part.part_no
    resolved = resolve_part(candidate)
    mount, side = _holes(resolved, req)
    diameter = mount.cbore[0]
    maximum = _f(diameter)+_f(q.diameter_error_mm)
    grid = _grid(candidate, req, resolved, mount, side, diameter, maximum,
                 wall_check=lambda shift: _wall(side, [mount], angle, q, t, p, shift=shift))
    chosen = grid.pop("selected")
    report["grid"] = grid
    if grid["unchanged"]:
        return dict(report, hold_reason="shift_not_needed_at_minimum_depth")
    if not chosen:
        return dict(report, hold_reason="no_common_shift")
    target = PartSpec.model_validate(chosen["part"])
    final = resolve_part(target)
    new_tap, new_seats, new_angle = _groups(final, q)
    after = _wall(new_tap, new_seats, new_angle, q, t, p)
    if abs(after["gap_mm"]-chosen["wall"]["gap_mm"]) > 1e-6 or after["gap_mm"] < q.min_wall_mm:
        raise ValueError("revised mounting grid did not reproduce the screened wall")
    trial = revision["drawing"]
    trial["model"] = target.name
    trial["notes"][0] = "滑块与四安装孔同步移位，新制试件，禁止采购、加工或运行。"
    trial["notes"].append(f"滑块沿板局部 Y 方向位移 {chosen['runner_delta_mm'][1]:g} mm。复核各站行程、止挡与接口。")
    report["selected"] = dict(**revision, runner_delta_mm=chosen["runner_delta_mm"],
                              nominal_wall=_wall(new_tap, new_seats, new_angle, q, t, p, nominal=True),
                              worst_wall=after, new_stock_only=True, production_release=False)
    report["selected"].update(part=target.model_dump(mode="json", exclude_none=True),
                              rules=chosen["findings"], volume_mm3=final.volume_mm3, mass_kg=final.mass_kg)
    return report


def plan_side_fastening(part: PartSpec, request: SideFastening | dict):
    q = SideFastening.model_validate(request)
    if (q.trial_name.casefold() == part.name.casefold() or q.trial_part_no.casefold() == part.part_no.casefold()
            or part.category != "machined" or part.properties):
        raise ValueError("require new identifiers and a machined plate without inherited custom properties")
    if {"trialthread", "trialpilot"} & {p.casefold() for p in part.parameters}:
        raise ValueError("choose an original plate, not an existing depth trial")
    model = resolve_part(part)
    tap, seats, angle = _groups(model, q)
    if min(tap.thread_depth-q.thread_depth_error_mm, tap.depth-q.pilot_depth_error_mm) <= 0:
        raise ValueError("side depth limits must be positive")
    original = _wall(tap, seats, angle, q, tap.thread_depth, tap.depth, nominal=True)
    step = _f(q.depth_step_mm)
    t_err, p_err = _f(q.thread_depth_error_mm), _f(q.pilot_depth_error_mm)
    reserve = t_err+p_err+_f(q.min_tap_runout_mm)
    extra_steps = math.ceil(reserve/step)
    lower = t_err//step+1
    axis, _ = SIDE_AXIS[tap.face]
    tip_max = (tap.drill+q.diameter_error_mm)/2/math.tan(math.radians(angle-q.point_angle_error_deg)/2)
    reach = model.bbox.size[axis]-q.position_error_mm-tip_max-q.pilot_depth_error_mm
    if not math.isfinite(reach):
        raise ValueError("unbounded drill point")
    upper = min(_f(tap.thread_depth)//step, _f(tap.depth)//step-extra_steps,
                math.ceil(_f(reach)/step)-1-extra_steps)
    out = dict(status="hold", inputs=q.model_dump(mode="json"), original_wall=original,
               original_thread_mm=tap.thread_depth, original_pilot_mm=tap.depth,
               scope="side_group_vs_top_bottom_through_counterbores", selected=None, screws=[],
               max_depths=None, next_rejected=None, tip_max_mm=tip_max,
               production_release=False, purchase_authorized=False,
               effective_engagement_verified=False, pending=["thread_engagement_and_strength", "tool_access",
                   "other_cuts_and_stock", "head_and_bearing", "assembly_and_native_readback"])

    if q.runner:
        out["runner_trial"] = _joint_trial(part, q, tap, seats, angle, step, extra_steps, upper)

    def depths(i):
        thread = float(i*step)
        pilot = float((i+extra_steps)*step)
        wall = _wall(tap, seats, angle, q, thread, pilot)
        return dict(thread_mm=thread, pilot_mm=pilot, worst_wall=wall,
                    runout_min_mm=float(extra_steps*step-t_err-p_err))

    # For each thread depth, the shortest pilot satisfying runout maximizes
    # wall thickness. All enveloping cuts nest as that grid index increases.
    low, high = lower-1, upper+1
    while low+1 < high:
        i = (low+high)//2
        gap = depths(i)["worst_wall"]
        if gap["status"] == "separated" and gap["gap_mm"] >= q.min_wall_mm:
            low = i
        else:
            high = i
    if high <= upper:
        out["next_rejected"] = depths(high)
    if low < lower:
        out["hold_reason"] = "no_depth_pair"
        return out
    chosen = out["max_depths"] = depths(low)
    thread, pilot = chosen["thread_mm"], chosen["pilot_mm"]
    chosen["nominal_wall"] = _wall(tap, seats, angle, q, thread, pilot, nominal=True)
    screws = out["screws"] = [_stack(q, length, thread, pilot) for length in q.lengths_mm]
    screw, = [r for r in screws if r["length_mm"] == q.trial_length_mm]
    if _f(thread)-t_err < _f(q.min_thread_depth_mm):
        out["hold_reason"] = "insufficient_thread_depth"
        return out
    if screw["failures"]:
        out["hold_reason"] = "requested_screw_outside_window"
        return out
    if thread == tap.thread_depth and pilot == tap.depth:
        out["hold_reason"] = "no_depth_change"
        return out
    trial = _revision(part, q, thread, pilot)
    if any(f["severity"] == "error" for f in trial["rules"]):
        out.update(hold_reason="trial_rule_error", trial_rules=trial["rules"])
        return out
    out["selected"] = dict(**trial, trial_length_mm=q.trial_length_mm, new_stock_only=True,
                           original_modified=False, production_release=False)
    return out
