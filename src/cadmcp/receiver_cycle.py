"""Screen a friction-only, level three-pad receiver moving one homogeneous part."""
from fractions import Fraction
import math

from pydantic import Field, StrictBool, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .learn.tripod import Distance
from .row_lift import ActionTime, Millis
from .row_traverse import _move
from .slot_layout import Allowance, Length


class TransportLoad(Strict):
    basis: Label = Field(description="单一均质工件自由搁置，水平分轴平移。说明摩擦、误差、制停、时间及参数依据")
    friction_min: float = Field(strict=True, gt=0, le=5, allow_inf_nan=False)
    center_error_mm: Allowance = Field(description="重心相对名义位置的空间误差半径上界，含放置偏差")
    factor: float = Field(strict=True, ge=1, le=100, allow_inf_nan=False, description="横向惯性放大倍数")
    acceleration_mm_s2: Length = Field(description="沿工位排布的横向 Y 运动加速度上界，初排支点时不允许降速")
    stop_acceleration_mm_s2: Length = Field(description="载件异常制停水平减速度绝对值上界")


class ReceiverStop(Strict):
    basis: Label = Field(description="两向、空载和满载时，延迟、延迟期间加速及持续制动下界的共同依据。仅作空间筛查")
    delay_ms: Millis = Field(description="触发到保证减速的最长时间，含检测、控制和制动建立")
    forward_acceleration_mm_s2: Allowance = Field(description="延迟期间沿原方向继续加速的上界，匀速滑行填零")
    min_deceleration_mm_s2: float = Field(strict=True, ge=.001, le=1e6,
        description="制动建立后至停稳可保证的持续减速度下界，不能用峰值代替")


class ReceiverCycle(TransportLoad):
    usable_stroke_mm: Distance
    end_allowance_mm: Allowance
    speed_mm_s: Length
    allow_loaded_derating: StrictBool = Field(description="允许按整 mm/s² 下调带件加速度，不能下调失能制动上界")
    settle_ms: Millis = Field(description="每次水平移动后的额外停稳时间")
    support_ms: ActionTime = Field(description="承接件插入后抬升及停稳时间上界")
    handover_reset_ms: ActionTime = Field(description="退出后移交工件、空托下降复位及停稳时间上界")
    included_unload_ms: Millis = Field(description="原 other_unload_ms 已明确包含的承接时间，未知重叠填 0")
    stop: ReceiverStop | None = Field(None, description="可选异常制停越程筛查。缺省时只算正常行程，未核制停距离")

    @model_validator(mode="after")
    def stop_bounds(self):
        if self.stop and max(self.stop.min_deceleration_mm_s2,
                             self.stop.forward_acceleration_mm_s2) > self.stop_acceleration_mm_s2:
            raise ValueError("receiver stop bounds exceed the acceleration used for support checks")
        return self


def _overrun(stop, distance, speed, acceleration):
    """Maximize signed excess beyond a leg end for a stop triggered anywhere.

    At speed v the latest position is on the deceleration ramp, with v²/(2a)
    still to travel. The excess is a quadratic in v. Evaluate the stationary
    point when concave and inside the speed interval, otherwise the peak.
    Keep v² exact. Round just the positive square-root term outward to um.
    """
    a = Fraction(str(acceleration))
    b = Fraction(str(stop.min_deceleration_mm_s2))
    q = Fraction(str(stop.forward_acceleration_mm_s2))
    t = Fraction(stop.delay_ms, 1000)
    peak2 = min(distance*a, speed**2)
    v2 = peak2
    if b > a:
        v2 = min(peak2, (t*a*(b+q)/(b-a))**2)
    constant = (q*t*t*(1+q/b) + v2*(1/b-1/a))/2
    radical2 = v2*(t*(1+q/b)*1000)**2
    # ceil(1000*constant + sqrt(radical2)), including exact grid ties.
    microns = math.floor(1000*constant) + math.isqrt(math.floor(radical2))
    while microns < constant*1000 or (microns-constant*1000)**2 < radical2:
        microns += 1
    return dict(peak_mm_s=math.sqrt(peak2), critical_speed_mm_s=math.sqrt(v2),
                trigger_before_end_mm=float(v2/(2*a)), overrun_mm=microns/1000)


def cycle_inputs(spec, drive, route, service, rest):
    if spec.included_unload_ms > drive.transfer.lift.other_unload_ms:
        raise ValueError("receiver time credit exceeds other_unload_ms")
    timing = route["lift"]["timing"]
    selected = route["alternatives"][route["selected"]]
    legs = selected["legs"]
    return dict(gravity_m_s2=drive.moments.gravity_m_s2, pad_error_mm=rest.pad_error_mm,
                margin_mm=rest.minimum_margin_mm, pitch_limit_ms=service["pitch_limit_ms"],
                unload_ms=timing["unload_ms"], unload_base_ms=sum(s["duration_ms"] for s in timing["sequence"][:4])
                + drive.transfer.lift.other_unload_ms,
                handler_ms=max(v["handler_ms"] for v in legs), occupied_ms=timing["occupied_ms"], count=len(legs),
                handler_reserve_ms=selected.get("handler_reserve_ms", 0),
                **(dict(channel_pitch_ms=selected["channel"]["pitch_required_ms"]) if "channel" in selected else {}))


def stability(spec, context, pads, center, plane):
    """Erode each edge by the required margin and bounded horizontal errors.

    Check both signs of acceleration. For a given edge normal n, the shift
    of the resultant at the contact plane is bounded by |ny| * height * a/g.
    """
    x, y, z = center
    if z <= plane or len(pads) != 3 or not all(math.isfinite(q) for q in center):
        raise ValueError("invalid_receiver_center")
    height = z-plane+spec.center_error_mm
    erosion = spec.center_error_mm+context["pad_error_mm"]+context["margin_mm"]
    g = context["gravity_m_s2"]*1000
    slip = spec.friction_min*g/spec.factor
    edges = []
    for i, (u, v) in enumerate(pads):
        a, b = pads[i-1], pads[i-2]
        dx, dy = b[0]-a[0], b[1]-a[1]
        det = dx*(v-a[1])-dy*(u-a[0])
        if abs(det) < 1e-8:
            raise ValueError("degenerate_receiver_triangle")
        length = math.copysign(math.hypot(dx, dy), det)
        distance = (dx*(y-a[1])-dy*(x-a[0]))/length
        slope = abs(dx/length)*height*spec.factor/g
        clearance = distance-erosion
        edges.append(dict(opposite_pad=i, distance_mm=distance, static_margin_mm=clearance,
                          tip_limit_mm_s2=max(0., clearance/slope) if slope else None,
                          acceleration_slope=slope, stop_margin_mm=clearance-slope*spec.stop_acceleration_mm_s2))
    tip = min(e["tip_limit_mm_s2"] for e in edges if e["tip_limit_mm_s2"] is not None)
    limit = min(tip, slip)
    loaded = spec.acceleration_mm_s2
    issues = []
    if min(e["static_margin_mm"] for e in edges) <= 0:
        issues.append("static_margin")
    if loaded >= limit and isinstance(spec, ReceiverCycle) and spec.allow_loaded_derating:
        loaded = max(0, math.ceil(limit)-1)
    if not loaded or loaded >= tip:
        issues.append("overturn")
    if loaded >= slip:
        issues.append("slide")
    if spec.stop_acceleration_mm_s2 >= tip:
        issues.append("stop_overturn")
    if spec.stop_acceleration_mm_s2 >= slip:
        issues.append("stop_slide")
    for edge in edges:
        slope = edge.pop("acceleration_slope")
        edge["loaded_margin_mm"] = edge["static_margin_mm"]-slope*loaded
    return dict(centroid_mm=center, height_bound_mm=height, edges=edges, slide_limit_mm_s2=slip,
                tip_limit_mm_s2=tip, loaded_acceleration_mm_s2=loaded, derated=loaded < spec.acceleration_mm_s2,
                issues=issues, retention_verified=False)


def screen_cycle(spec, context, support, offset, horizontal_budget):
    issues = list(support["issues"])
    distance = Fraction(str(abs(offset)))
    reserve = Fraction(str(spec.usable_stroke_mm))-2*Fraction(str(spec.end_allowance_mm))-distance
    if reserve < 0:
        issues.append("receiver_stroke")
    result = dict(stroke_margin_mm=float(reserve), issues=issues, timing_verified=False)
    if not support["loaded_acceleration_mm_s2"]:
        return result
    speed = Fraction(str(spec.speed_mm_s))
    if spec.stop:
        insert = _overrun(spec.stop, distance, speed, spec.acceleration_mm_s2)
        withdraw = _overrun(spec.stop, distance, speed, support["loaded_acceleration_mm_s2"])
        extra = sum(Fraction(str(leg["overrun_mm"])) for leg in (insert, withdraw))
        result["stop"] = dict(insert=insert, withdraw=withdraw, stroke_margin_mm=float(reserve-extra),
                              required_stroke_mm=float(Fraction(str(spec.usable_stroke_mm))-reserve+extra),
                              stop_verified=False)
        if extra > reserve:
            issues.append("receiver_stop_stroke")
    empty, loaded = [_move(distance, speed, Fraction(str(a))) for a in
                     (spec.acceleration_mm_s2, support["loaded_acceleration_mm_s2"])]
    horizontal = empty[1]+loaded[1]+2*spec.settle_ms
    total = horizontal+spec.support_ms+spec.handover_reset_ms
    # Replace only an explicit allocation inside other_unload_ms, once.
    # Keep the original phase floor even when the allocation exceeds need.
    added = max(0, context["unload_base_ms"]+total-spec.included_unload_ms-context["unload_ms"])
    handler = context["handler_ms"]+added
    nest = context["occupied_ms"]+added
    count, limit = context["count"], context["pitch_limit_ms"]
    reserved = context.get("handler_reserve_ms", 0)
    pitch = max(handler+reserved, (nest+count-1)//count, context.get("channel_pitch_ms", 0))
    if horizontal_budget is not None and horizontal > horizontal_budget:
        issues.append("receiver_horizontal_budget")
    if handler > limit:
        issues.append("receiver_handler")
    elif handler+reserved > limit:
        issues.append("handler_reserve")
    if nest > count*limit:
        issues.append("receiver_nest")
    if context.get("channel_pitch_ms", 0) > limit:
        issues.append("shared_channel")
    return dict(result, insert_profile=empty[0], insert_ms=empty[1], withdraw_profile=loaded[0],
                withdraw_ms=loaded[1], horizontal_ms=horizontal, receiver_ms=total, extra_ms=added,
                handler_ms=handler, nest_ms=nest, pitch_required_ms=pitch, slack_ms=limit-pitch)
