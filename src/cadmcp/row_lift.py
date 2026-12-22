"""Vertical exchange at each stop of a horizontal indexing carriage."""
from fractions import Fraction
from typing import Annotated

from pydantic import Field, StrictInt

from .drawing_delivery import Label
from .ir.common import Strict
from .learn.tripod import Distance
from .row_traverse import _move
from .slot_layout import Allowance, Length

Millis = Annotated[StrictInt, Field(ge=0, le=86_400_000)]
ActionTime = Annotated[StrictInt, Field(gt=0, le=86_400_000)]


class LiftStudy(Strict):
    basis: Label = Field(description="上位交接，下位取放。仅指垫、夹持件和已计入附件的升降件相对工具沿 Z 移动，禁止与横移同时动作")
    drop_mm: Distance
    end_allowance_mm: Allowance
    moving_hardware_kg: Length = Field(description="已计入 additional_upper_kg 的升降活动件上界，含两只指垫及其连接")
    resistance_n: Allowance = Field(description="升降轴内部阻力上界，不抵扣重力")
    other_unload_ms: Millis = Field(description="卸件中除升降、停稳与夹爪开闭外的串行时间上界")
    other_load_ms: Millis = Field(description="装件中除升降、停稳与夹爪开闭外的串行时间上界")


class LiftRetention(Strict):
    basis: Label = Field(description="失能停车、保持和切换阶段的独立依据，静止保持力不能充当制动力")
    stop_accel_mm_s2: Length = Field(description="失能制动减速度绝对值上界")
    stopping_n: Allowance
    holding_n: Allowance
    hold_seconds: Allowance


class LiftRating(Strict):
    model: Label
    basis: Label = Field(description="装机姿态、有效行程、当前负载和节拍下的出力、速度、停稳及开闭时间依据")
    usable_stroke_mm: Distance
    speed_mm_s: Length
    acceleration_mm_s2: Length
    settle_ms: Millis
    open_ms: ActionTime
    close_ms: ActionTime
    working_n: Length
    carriage_normal_limit_n: Length = Field(description="横移轴在当前组合载荷下允许的法向力")
    retention: LiftRetention | None = None

    def worst_accel(self):
        return max(self.acceleration_mm_s2, self.retention.stop_accel_mm_s2 if self.retention else 0.)


def _durations(req, axis, phases, move):
    base = 2*move+axis.open_ms+axis.close_ms
    return (max(phases["unload_ms"], base+req.other_unload_ms),
            max(phases["load_ms"], base+req.other_load_ms))


def drop_window(req, rating, service, route, handoff):
    """Invert stroke and both time budgets on a whole-mm grid. No geometry is changed."""
    axis = rating.lift
    phases = service["phase_bounds_ms"]
    pitch = service["pitch_limit_ms"]
    x_ms = max(leg["travel_ms"] for leg in route["legs"])+rating.settle_ms
    allowance = min(pitch-x_ms-phases["return_ms"]-route.get("handler_reserve_ms", 0),
                    len(route["stations"])*pitch-phases["autonomous_ms"])
    speed, accel, stroke, reserve = (Fraction(str(n)) for n in (
        axis.speed_mm_s, axis.acceleration_mm_s2, axis.usable_stroke_mm, req.end_allowance_mm))
    lo, hi = 0, max(0, (stroke-2*reserve)//1)
    while lo < hi:
        mid = (lo+hi+1)//2
        _, travel = _move(Fraction(mid), speed, accel)
        if sum(_durations(req, axis, phases, travel+axis.settle_ms)) <= allowance:
            lo = mid
        else:
            hi = mid-1
    minimum = max(1, handoff["sufficient_drop_for_open_jaws_mm"])
    return dict(sufficient_for_overflight_mm=minimum, max_for_stroke_and_time_mm=lo,
                exchange_budget_ms=allowance, has_overlap=lo >= minimum, grid_mm=1,
                applied=False, requires_replan=True)


def screen_lift(drive, rating, payload, total_mass, service):
    req, axis = drive.transfer.lift, rating.lift
    profile, travel = _move(*(Fraction(str(n)) for n in (req.drop_mm, axis.speed_mm_s, axis.acceleration_mm_s2)))
    move = travel+axis.settle_ms
    # Each visit starts and ends open at the top. Two distinct products may be exchanged.
    sequence = [("down_empty", move), ("close_at_nest", axis.close_ms), ("up_loaded", move),
                ("release_at_top", axis.open_ms), ("close_at_top", axis.close_ms),
                ("down_loaded", move), ("release_at_nest", axis.open_ms), ("up_empty", move)]
    unload, load = _durations(req, axis, service["phase_bounds_ms"], move)
    delta = unload+load-service["load_complete_ms"]
    updated = dict(service, handler_free_ms=service["handler_free_ms"]+delta,
                   process_complete_ms=service["process_complete_ms"]+delta,
                   load_complete_ms=unload+load)
    timing = dict(profile=profile, travel_ms=travel, sequence=[dict(action=k, duration_ms=v) for k, v in sequence],
                  unload_ms=unload, load_ms=load, added_ms=delta, handler_before_x_ms=updated["handler_free_ms"],
                  occupied_ms=updated["process_complete_ms"])
    # Count shared bodies exactly once. Treat any externally declared surplus as carried.
    carried = payload["applied_kg"]-payload["tool"]["upper_kg"]-payload["additional_upper_kg"]
    mass = carried+req.moving_hardware_kg
    g, factor = drive.moments.gravity_m_s2, drive.force_factor
    issues = []
    reserve = axis.usable_stroke_mm-req.drop_mm-2*req.end_allowance_mm
    if reserve < 0:
        issues.append("lift_stroke")
    forces = {}

    def check(name, need, capacity):
        forces[name] = dict(required_n=need, capacity_n=capacity, margin_n=capacity-need)
        if capacity < need:
            issues.append("lift_"+name)

    check("working", factor*(mass*(g+axis.acceleration_mm_s2/1000)+req.resistance_n), axis.working_n)
    check("carriage_normal", factor*(total_mass*g+mass*axis.worst_accel()/1000), axis.carriage_normal_limit_n)
    if axis.retention:
        brake = axis.retention
        check("stopping", factor*(mass*(g+axis.worst_accel()/1000)+req.resistance_n), brake.stopping_n)
        check("holding", factor*mass*g, brake.holding_n)
        if brake.hold_seconds < drive.transfer.jaws.holding.hold_seconds:
            issues.append("lift_hold_duration")
    else:
        issues.append("lift_retention_unknown")
    return dict(issues=issues, stroke_margin_mm=reserve, moving_mass_kg=mass, forces=forces,
                timing=timing, rating=axis.model_dump(mode="json"), production_release=False), updated
