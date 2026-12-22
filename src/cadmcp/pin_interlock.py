"""Screen premature pin return over a whole refill, independent of the contact-force model."""
import math
from typing import Literal

from pydantic import Field, StrictBool, model_validator

from .drawing_delivery import Label
from .feed_loss import SOURCES, Source, _Evidence
from .grip_drive import Nonnegative, Positive, _q, _up
from .ir.common import Strict


class ReturnEvent(_Evidence):
    takeover_ms: Positive | None = Field(default=None,
        description="失源至独立锁住双销并接管队列的最长时间，含检测、切换和制停")
    return_speed_mm_s: Positive | None = Field(default=None,
        description="任一销向工件运动的全时段速度上界，含弹簧、惯性、残压和重力")
    return_delay_ms: Nonnegative = Field(default=0,
        description="确认两销均不向工件运动的最短时间。仅电控延时按零计")
    delay_basis: Literal["physical", "control_signal"] | None = None


class ReturnStop(_Evidence):
    kind: Literal["mechanical_stop", "control_signal"]
    sources: list[Source] = Field(min_length=1, max_length=3, description="独立覆盖的失源组合")
    engaged_before_loss: StrictBool = Field(description="失源前已对两销建立物理约束")
    duration_ms: Nonnegative = Field(description="从失源起保证连续有效的最短时间")
    free_play_mm: Nonnegative = Field(description="完全退销后任一销至刚性限位的最大名义空程")
    tolerance_mm: Nonnegative = Field(description="限位尺寸及安装误差，另于销相对工件误差")
    wear_mm: Nonnegative
    deflection_mm: Nonnegative = Field(description="撞击、弹性变形和连接松动引起的附加行程上界")

    @model_validator(mode="after")
    def distinct_sources(self):
        if len(self.sources) != len(set(self.sources)):
            raise ValueError("duplicate stop coverage")
        return self


class PinInterlock(Strict):
    events: dict[Source, ReturnEvent] = Field(min_length=1)
    stops: dict[Label, ReturnStop] = Field(default_factory=dict, max_length=16)

    @model_validator(mode="after")
    def unique_stops(self):
        if len(self.stops) != len({name.casefold() for name in self.stops}):
            raise ValueError("ambiguous stop identifiers")
        return self


def _geometry(g):
    """Take the bound from the geometry pass, never from the requested stop."""
    def length(value):
        return type(value) in (float, int) and math.isfinite(value) and value >= 0

    lower, stroke, upper = (g.get(k) for k in ("clearance_lower_mm", "retract_mm", "collision_upper_mm"))
    pins = g.get("pin_bounds")
    if (g.get("scope") != "identical_parts_straight_refill_only" or not length(stroke) or not stroke
            or not length(lower) or lower > stroke or not isinstance(pins, dict) or not pins
            or any(not isinstance(p, dict) or not length(p.get("clearance_lower_mm"))
                   or p["clearance_lower_mm"] > stroke or type(p.get("opened_bound")) is not bool
                   for p in pins.values())
            or lower != min(p["clearance_lower_mm"] for p in pins.values())
            or g.get("opened_bound") is not all(p["opened_bound"] for p in pins.values())
            or not g["opened_bound"] and lower > 0):
        raise ValueError("inconsistent pin return geometry")
    hits = g.get("witnesses")
    if not isinstance(hits, list):
        raise ValueError("expected pin return witnesses")
    if upper is None:
        if hits or g.get("status") != "unresolved":
            raise ValueError("missing collision upper bound")
    elif (not length(upper) or not lower <= upper <= stroke or g.get("status") != "collision"
          or not any(isinstance(hit, dict) and hit.get("return_mm") == upper
                     and isinstance(hit.get("overlap_mm3"), dict)
                     and any(k in pins and length(v) and v > 0 for k, v in hit["overlap_mm3"].items())
                     for hit in hits)):
        raise ValueError("missing or contradictory pin collision witness")
    return _q(lower), _q(stroke), None if upper is None else _q(upper)


def _event(source, event, stop, bounds):
    lower, stroke, upper = bounds
    issues, pending = [], []
    duration = event.takeover_ms if event else None
    speed = event.return_speed_mm_s if event else None
    delay = 0
    if not event:
        pending.append("missing_fault")
    else:
        if event.evidence != "measured":
            pending.append("event_measurement")
        if event.delay_basis == "physical":
            delay = event.return_delay_ms
        elif event.return_delay_ms:
            pending.append("delay_not_credited")
    # In the absence of a finite handover or speed bound expose the entire
    # modeled stroke. Never assume a stopped queue has cleared the pin path.
    travel = stroke
    if duration is None:
        pending.append("independent_takeover")
    if speed is None:
        pending.append("return_speed")
    if duration is not None and speed is not None:
        travel = min(stroke, max(0, _q(duration)-_q(delay))*_q(speed)/1000)
    unrestrained = travel
    cap = None
    if stop is not None:
        if stop.evidence != "measured":
            pending.append("stop_measurement")
        if stop.kind != "mechanical_stop":
            issues.append("signal_only")
        elif source not in stop.sources:
            pending.append("source_not_covered")
        elif not stop.engaged_before_loss:
            issues.append("stop_not_engaged")
        elif duration is None:
            pending.append("stop_duration_unproven")
        elif stop.duration_ms < duration:
            issues.append("stop_duration")
        else:
            cap = sum(map(_q, (stop.free_play_mm, stop.tolerance_mm, stop.wear_mm, stop.deflection_mm)))
            travel = min(travel, cap)
    # A reachable displacement is an envelope witness, not proof of temporal
    # coincidence. A miss in the witness search never enlarges the safe bound.
    exposed = upper is not None and travel >= upper
    margin = -_up(travel-lower)
    if exposed:
        issues.append("witness_in_envelope")
    elif margin <= 0:
        issues.append("clearance_unproven")
    if lower == 0:
        pending.append("opened_clearance")
    return dict(issues=issues, pending=pending, evidence=event.evidence if event else None,
                record=event.record if event else None, takeover_ms=duration, credited_delay_ms=delay,
                unrestrained_mm=_up(unrestrained), stop_applied=cap is not None,
                stop_upper_mm=_up(cap) if cap is not None else None, return_upper_mm=_up(travel),
                margin_mm=margin, witness_in_envelope=exposed if upper is not None else None)


def screen_pin_interlock(q: PinInterlock, geometry: dict) -> dict:
    """Screen the full retracted-to-inserted stroke at arbitrary refill phase."""
    bounds = _geometry(geometry)

    def cases(stop=None):
        return {source: _event(source, q.events.get(source), stop, bounds) for source in SOURCES}

    return dict(status="hold", scope="fully_retracted_identical_refill_only",
                clearance_lower_mm=geometry["clearance_lower_mm"], retract_mm=geometry["retract_mm"],
                collision_upper_mm=geometry.get("collision_upper_mm"), witnesses=geometry["witnesses"],
                events=cases(), stops={name: dict(evidence=stop.evidence, record=stop.record,
                    kind=stop.kind, events=cases(stop)) for name, stop in q.stops.items()},
                pending=["independent_capture_and_reset", "stop_strength_impact_and_retention",
                         "trajectory_and_fault_test_records", "stroke_limits_and_other_obstacles"],
                preferred=[], safe_return_verified=False, mechanical_verified=False,
                motion_authorized=False, purchase_authorized=False, production_release=False)
