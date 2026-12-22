"""Screen single-axis indexing at constant launch pitch, including the wraparound leg."""
import math
from fractions import Fraction
from typing import Annotated, Literal

from pydantic import Field, StrictInt

from .channel_network import check_network, review_rewire
from .drawing_delivery import Label
from .ir.common import Strict
from .shared_stage import Changeover, SharedStage, channel_plan, lot_plan
from .slot_layout import Allowance


VisitOrder = Literal["sequential", "reorder_allowed", "min_round_travel"]
HandlerReserve = Annotated[StrictInt, Field(ge=0, le=86_400_000, description="每拍上下料、返回、横移和停稳后额外保留的时间，毫秒")]


class RowTraverse(Strict):
    basis: Label
    order: VisitOrder = Field(description="允许独立跨站时可比较交错轮访，或对至多八站枚举最短往返路线")
    handler_reserve_ms: HandlerReserve = 0
    speed_mm_s: float = Field(strict=True, gt=0, le=1e6, allow_inf_nan=False)
    acceleration_mm_s2: float = Field(strict=True, gt=0, le=1e7, allow_inf_nan=False)
    settle_ms: StrictInt = Field(ge=0, le=86_400_000, description="每次移动后额外稳定时间。return_ms 只计其余串行动作")
    usable_stroke_mm: float = Field(strict=True, gt=0, le=1e6, allow_inf_nan=False)
    end_allowance_mm: Allowance = Field(description="两端各需预留的行程，独立于板端余量")


def _move(distance, speed, accel):
    """Symmetric rest-to-rest move, rounded up exactly at whole millisecond boundaries."""
    if distance*accel <= speed*speed:
        squared_ms = 4_000_000*distance/accel
        floor = math.isqrt(math.floor(squared_ms))
        return "triangular", floor if floor*floor == squared_ms else floor+1
    return "trapezoidal", math.ceil(1000*(distance/speed+speed/accel))


def _orders(mode, n):
    stations = list(range(1, n+1))
    yield "sequential", stations
    if mode == "sequential" or n <= 3:
        return
    if mode == "reorder_allowed":
        yield "interleaved", stations[::2]+stations[1::2][::-1]
        return
    if n > 8:
        raise ValueError("min_round_travel supports at most eight stations")
    # Equality in the 2*span lower bound requires monotone outward and
    # return legs. Fix station 2 outbound to remove time-reversed cycles.
    # Travel and same-channel separation are symmetric in this model.
    for mask in range(1, 1 << (n-3)):
        outward, back = [1, 2], []
        for i in range(3, n):
            (back if mask & (1 << (i-3)) else outward).append(i)
        yield "minimum_distance", outward+[n]+back[::-1]


def select_route(timing):
    """Repeat selection after drive, transfer and load checks add conflicts."""
    routes = timing["alternatives"]
    choices = [i for i, row in enumerate(routes) if not row["issues"]]
    optimize = timing["assumptions"]["order"] == "min_round_travel"
    if optimize:
        def rank(index):
            route = routes[index]
            return -route["slack_ms"], route.get("channel", {}).get("links", 0), route["max_move_mm"]
        choices.sort(key=rank)
    timing["selected"] = choices[0] if choices else None
    if choices:
        timing["issues"] = []
    elif optimize:
        timing["issues"] = list(dict.fromkeys(issue for row in routes for issue in row["issues"]))
    else:
        timing["issues"] = routes[-1]["issues"]


def add_rewire_review(timing, network, service):
    if network and network.rewire:
        stage = SharedStage(**service["assumptions"]["shared_stage"])
        timing["rewire_review"] = review_rewire(timing, network, stage, service["pitch_limit_ms"],
                                                service["load_complete_ms"])


def screen_traverse(req, pitch, active, service, network=None, *, defer_rewire=False):
    # All input distances are decimal mm. Keep exact rationals through the acceptance checks.
    speed, accel, stroke, reserve = (Fraction(str(x)) for x in (
        req.speed_mm_s, req.acceleration_mm_s2, req.usable_stroke_mm, req.end_allowance_mm))
    step = Fraction(pitch)
    span = (active-1)*step
    needed = span+2*reserve
    fixed = service["handler_free_ms"] + req.settle_ms
    reserved = req.handler_reserve_ms
    limit = service["pitch_limit_ms"]
    occupied = service["process_complete_ms"]
    inputs = service.get("assumptions", {})
    stage = SharedStage(**inputs["shared_stage"]) if inputs.get("shared_stage") else None
    if network and not stage:
        raise ValueError("channel network requires a shared stage")
    change = Changeover(**inputs["changeover"]) if inputs.get("changeover") else None
    budget = Fraction(max(0, limit-fixed-reserved), 1000)
    reach = (accel*budget**2/4 if accel*budget <= 2*speed else speed*(budget-speed/accel))
    stroke_step = max(Fraction(0), stroke-2*reserve)/(active-1)
    alternatives = []
    for name, order in _orders(req.order, active):
        legs = []
        for i, j in zip(order, order[1:]+order[:1], strict=True):
            delta = (j-i)*step
            profile, travel = _move(abs(delta), speed, accel)
            legs.append(dict(start=i, end=j, delta_mm=float(delta), profile=profile, travel_ms=travel,
                             handler_ms=fixed+travel, slack_ms=limit-fixed-travel))
        longest = max(legs, key=lambda item: abs(item["delta_mm"]))
        jumps = abs(longest["end"]-longest["start"])
        time_step = reach/jumps
        # Floor at the reporting grid only. Acceptance uses the exact motion
        # model above, including the wrap, even for sub-micron inputs.
        ceiling = min(stroke_step, time_step)
        pitch_bound = dict(longest_jump_steps=jumps, by_time_um=int(time_step*1000),
                           by_stroke_um=int(stroke_step*1000), max_pitch_um=int(ceiling*1000),
                           exceeds_bound=step > ceiling, axis_only=True)
        required = max(longest["handler_ms"]+reserved, (occupied+active-1)//active)
        conflicts = []
        if needed > stroke:
            conflicts.append("axis_stroke")
        if longest["handler_ms"] > limit:
            conflicts.append("axis_cycle")
        elif longest["slack_ms"] < reserved:
            conflicts.append("handler_reserve")
        if occupied > active*limit:
            conflicts.append("nest")
        details = {}
        if stage:
            channel = channel_plan(stage, active, limit, service["load_complete_ms"], order)
            required = max(required, channel["pitch_required_ms"])
            if network:
                details["unconstrained_channel"] = channel
                channel = check_network(network, stage, order, limit, service["load_complete_ms"])
                if not channel["within_limit"]:
                    conflicts.append(channel["issue"])
                    details["pitch_lower_bound_only"] = True
                else:
                    required = max(required, channel["pitch_required_ms"])
            elif not channel["within_limit"]:
                conflicts.append("shared_channel")
            details["channel"] = channel
        if change and not conflicts:
            details["lot"] = lot_plan(change, active, limit, service["load_complete_ms"], stage)
        alternatives.append(dict(order=name, stations=order, legs=legs, max_move_mm=abs(longest["delta_mm"]),
                                 axis_pitch_bound=pitch_bound,
                                 travel_per_round_mm=float(2*span), handler_free_ms=longest["handler_ms"],
                                 handler_slack_ms=longest["slack_ms"], handler_reserve_ms=reserved,
                                 pitch_required_ms=required, slack_ms=limit-required, issues=conflicts, **details))
    timing = dict(assumptions=req.model_dump(mode="json"), alternatives=alternatives,
                  center_span_mm=float(span), required_stroke_mm=float(needed), stroke_margin_mm=float(stroke-needed),
                  travel_budget_ms=limit-fixed-reserved, max_travel_in_budget_mm=float(reach),
                  path_verified=False, timing_verified=False, production_release=False)
    if network:
        timing["channel_search_complete"] = all(r["channel"]["search_complete"] for r in alternatives)
    select_route(timing)
    if not defer_rewire:
        add_rewire_review(timing, network, service)
    return timing
