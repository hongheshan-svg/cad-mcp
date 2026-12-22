"""Source-loss envelopes for a two-pin indexed feed. No restart or safety approval."""
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .feed_drive import FeedDrive, screen_feed_drive
from .feed_index import FeedIndex
from .grip_drive import Nonnegative, Positive, _q, _up
from .ir.common import Strict

Source = Literal["power", "air", "combined"]
Stage = Literal["engaged", "withdrawing", "refill", "inserting"]
SOURCES = ("power", "air", "combined")
STAGES = ("engaged", "withdrawing", "refill", "inserting")


class _Evidence(Strict):
    basis: Label
    evidence: Literal["trial", "documented", "measured"]
    record: Label | None = Field(default=None, description="实测记录标识，仍需独立复核原始记录与上下界")

    @model_validator(mode="after")
    def traceable(self):
        if self.evidence == "measured" and not self.record:
            raise ValueError("measured bounds need a test record")
        return self


class FeedFault(_Evidence):
    speed_mm_s: Nonnegative = Field(description="各相位整列沿 +Z 初速度上界")
    delay_ms: Nonnegative = Field(description="检测、切换、制动建立的总延时上界")
    accel_mm_s2: Nonnegative = Field(description="延时内仍向前加速的上界")
    brake_min_mm_s2: Nonnegative | None = Field(default=None, description="失源后持续有效的净减速度下界")
    brake_max_mm_s2: Positive | None = Field(default=None, description="制动峰值加速度上界，另核撞击")
    takeover_ms: Positive = Field(description="从故障起至独立接管整列和双销的时间上界")
    travel_mm: dict[Stage, Nonnegative] = Field(default_factory=dict,
        description="各相位任意故障点至危险边界的最小剩余行程，扣除误差，不得填整节距")

    @model_validator(mode="after")
    def deceleration(self):
        if self.brake_min_mm_s2 and self.brake_min_mm_s2 < 1e-6:
            raise ValueError("braking lower bound too small, use zero if unproven")
        if self.brake_min_mm_s2 and self.brake_max_mm_s2 and self.brake_min_mm_s2 > self.brake_max_mm_s2:
            raise ValueError("reversed braking bounds")
        return self


class HoldInterval(Strict):
    until_ms: Positive = Field(description="从失源起的累计区间终点，前段终点至本终点含交界，首段始于零")
    hold_N: Nonnegative = Field(description="该区间共同锁住已伸出双销的被动轴向力下界，含瞬态衰减")


class FeedResponse(_Evidence):
    periods: list[HoldInterval] = Field(default_factory=list, max_length=32)
    return_delay_ms: Nonnegative | None = Field(default=None,
        description="失源后直到可能开始向工件运动的最短时间，含中途惯性续插；不明按立即")
    return_speed_mm_s: Positive | None = Field(default=None,
        description="失源后向工件运动的峰值上界，含弹簧、残压与重力；不明按整程")
    refill_clearance_mm: Nonnegative | None = Field(default=None,
        description="完全退销后，任意补料位置沿 −X 至首次越过净空边界的最小行程，含误差")

    @model_validator(mode="after")
    def ordered(self):
        if any(a.until_ms >= b.until_ms for a, b in zip(self.periods, self.periods[1:])):
            raise ValueError("holding periods must advance from zero")
        return self


class FeedLoss(Strict):
    events: dict[Source, FeedFault] = Field(min_length=1)
    responses: dict[Label, dict[Source, FeedResponse]] = Field(default_factory=dict, max_length=24,
        description="按 FeedDrive 候选名和故障类型登记，失电与失气不得互用")

    @model_validator(mode="after")
    def known_events(self):
        if any(set(responses)-self.events.keys() for responses in self.responses.values()):
            raise ValueError("response references an unregistered event")
        return self


def _coast(event, drive):
    t = _q(event.delay_ms)/1000
    v0, accel = _q(event.speed_mm_s), _q(event.accel_mm_s2)
    peak = v0+accel*t
    coast = (v0+peak)*t/2
    issues, pending = [], []
    required = max(_q(event.takeover_ms), _q(drive.loss_required_ms))
    brake = stop = None
    if event.brake_min_mm_s2:
        braking_time = peak/_q(event.brake_min_mm_s2)
        brake = peak*braking_time/2
        stop = (t+braking_time)*1000
        required = max(required, stop)
        if stop > _q(event.takeover_ms):
            issues.append("takeover_before_stop")
    else:
        pending.append("no_stop_bound")
    if not event.brake_max_mm_s2:
        pending.append("peak_deceleration")
    if event.evidence != "measured":
        pending.append("event_measurement")
    return dict(evidence=event.evidence, record=event.record, peak_mm_s=_up(peak), coast_mm=_up(coast),
                brake_mm=None if brake is None else _up(brake),
                stop_mm=None if brake is None else _up(coast+brake),
                stop_ms=None if stop is None else _up(stop), required_ms=_up(required),
                issues=issues, pending=pending)


def _holding(response, required_N, required_ms):
    issues, pending, periods = [], [], []
    start = 0
    for segment in (response.periods if response else ()):
        end = min(segment.until_ms, required_ms)
        margin = _q(segment.hold_N)-_q(required_N)
        periods.append(dict(start_ms=start, end_ms=end, margin_N=-_up(-margin)))
        if margin < 0 and "holding_force" not in issues:
            issues.append("holding_force")
        start = end
        if end == required_ms:
            break
    if start < required_ms:
        pending.append("hold_coverage")
    return dict(required_N=required_N, periods=periods, coverage_ms=start, issues=issues, pending=pending)


def _return(response, event, drive, idx):
    # A stopped queue may still occupy the swept volume. Protect until
    # independent capture, including a later stop and the drive duty minimum.
    pending = []
    delay = response.return_delay_ms if response else None
    if delay is None:
        pending.append("return_start")
    exposure = _q(event["required_ms"])-_q(delay or 0)
    stroke = _q(idx.retract_mm)
    travel = 0
    if exposure >= 0 or event["stop_ms"] is None:
        travel = stroke
        if event["stop_ms"] is None:
            pending.append("unbounded_stop_time")
        elif not response or response.return_speed_mm_s is None:
            pending.append("return_speed")
        else:
            travel = min(stroke, _q(response.return_speed_mm_s)*exposure/1000)
    cap = (_q(idx.pin_tip_x_mm)+stroke-_q(idx.pin_error_mm)
           -_q(drive.arc_span_x_mm[1])-_q(idx.running_gap_mm))
    clearance = response.refill_clearance_mm if response else None
    return dict(travel_mm=_up(travel), enabled=exposure >= 0 or event["stop_ms"] is None,
                refill_bound_mm=-_up(-max(0, min(cap, _q(clearance or 0)))), pending=pending)


def _stages(fault, response, event, drive, idx, contact_gap):
    stages = {}
    insertion = _return(response, event, drive, idx)
    for stage in STAGES:
        row = stages[stage] = dict(issues=[], pending=[])
        budget = fault.travel_mm.get(stage)
        if stage == "engaged":
            # The stop probe is not the distance to first contact. A motion
            # exceeding the initial gap cannot exclude earlier pin impact.
            if budget is not None:
                budget = min(idx.max_follow_mm, budget)
            row.update(_holding(response, event["limits"]["hold_required_N"], event["required_ms"]))
            row["initial_gap_mm"] = contact_gap
            if (event["stop_mm"] or event["coast_mm"]) >= contact_gap:
                row["issues"].append("pin_impact_possible")
        else:
            row["pending"].extend(insertion["pending"])
            allowed = insertion["refill_bound_mm"] if stage == "refill" else 0
            row.update(return_mm=insertion["travel_mm"], return_clearance_mm=allowed)
            if stage == "refill" and (not response or response.refill_clearance_mm is None):
                row["pending"].append("refill_clearance")
            if insertion["enabled"] and insertion["travel_mm"] >= allowed:
                row["issues"].append("pin_intrusion_risk")
        if budget is None:
            row["pending"].append("travel_bound")
        else:
            row["travel_bound_mm"] = budget
            if event["coast_mm"] >= budget:
                row["issues"].append("delay_overrun")
            elif event["stop_mm"] is not None and event["stop_mm"] >= budget:
                row["issues"].append("stop_overrun")
        if event["stop_mm"] is None:
            row["pending"].append("no_stop_bound")
    return stages


def screen_feed_loss(q: FeedLoss, drive: FeedDrive, indexing: FeedIndex, gate: dict) -> dict:
    """Assess one validated gate. Unlisted faults and candidates never inherit evidence."""
    if q.responses.keys()-drive.candidates.keys():
        raise ValueError("unknown feed drive candidate")
    candidates = {name: dict(events={}) for name in drive.candidates}
    report = dict(status="hold", events={}, candidates=candidates, issues=[],
                  pending=["impact_and_rebound", "partial_pin_and_workpiece_sweep",
                           "independent_capture_and_restart", "fault_test_records"],
                  preferred=[], motion_authorized=False, purchase_authorized=False, production_release=False)
    for source in SOURCES:
        if source not in q.events:
            report["pending"].append("missing_"+source)
            continue
        fault = q.events[source]
        event = report["events"][source] = _coast(fault, drive)
        peak = max(fault.accel_mm_s2, fault.brake_max_mm_s2 or fault.brake_min_mm_s2 or 0)
        cases = {name: load.model_copy(update={"accel_mm_s2": max(load.accel_mm_s2, peak)})
                 for name, load in drive.cases.items()}
        duty = drive.model_copy(update={"cases": cases, "loss_required_ms": event["required_ms"]})
        check = screen_feed_drive(duty, indexing, gate)
        report["pin"] = check["pin"]
        event.update(drive_issues=check["issues"], drive_pending=check["pending"], limits=check.get("limits"))
        if check["issues"]:
            event["issues"].append("drive")
        if event["issues"]:
            report["issues"].append(source)
        for name, candidate in candidates.items():
            result = candidate["events"][source] = dict(issues=[], pending=[], stages={})
            if not check.get("limits"):
                result["issues"].append("unresolved_geometry")
                continue
            registered = result["drive"] = check["candidates"][name]
            if registered["issues"] or registered["loss"]["issues"]:
                result["issues"].append("drive_capacity")
            if registered["pending"] or registered["loss"]["pending"]:
                result["pending"].append("drive_evidence")
            response = q.responses.get(name, {}).get(source)
            if response is None:
                result["pending"].append("fault_response")
            else:
                result.update(evidence=response.evidence, record=response.record)
                if response.evidence != "measured":
                    result["pending"].append("response_measurement")
            stages = result["stages"] = _stages(fault, response, event, drive, indexing,
                                                gate["insertion_gaps_mm"]["Rear"])
            for stage, row in stages.items():
                if row["issues"]:
                    result["issues"].append(stage)
                if row["pending"]:
                    result["pending"].append(stage)
    return report
