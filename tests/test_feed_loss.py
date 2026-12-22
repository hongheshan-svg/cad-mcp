"""Time and distance bounds under independent supply failures, without a CAD session."""
import json

from pydantic import ValidationError
import pytest

from cadmcp.feed_loss import FeedLoss, screen_feed_loss
from test_feed_drive import demand, fixture


def fault(**changes):
    return dict(basis="synthetic", evidence="trial", speed_mm_s=10, delay_ms=10, accel_mm_s2=0,
                brake_min_mm_s2=500, brake_max_mm_s2=1000, takeover_ms=5000,
                travel_mm=dict(engaged=.3, withdrawing=.5, refill=1, inserting=.5)) | changes


def action(**changes):
    return dict(basis="independent catch", evidence="trial", periods=[dict(until_ms=5000, hold_N=10)],
                return_delay_ms=5100, return_speed_mm_s=10, refill_clearance_mm=1) | changes


def screen(event=None, response=None, drive=None):
    q = FeedLoss(events={"power": event or fault()}, responses={"unit": {"power": response or action()}})
    return screen_feed_loss(q, drive or demand(), *fixture())


def power(report):
    return report["candidates"]["unit"]["events"]["power"]


def test_delay_and_stopping_distances_include_acceleration_and_all_phase_limits():
    r = screen(fault(speed_mm_s=20, delay_ms=20, accel_mm_s2=100, brake_min_mm_s2=400))
    event = r["events"]["power"]
    assert (event["peak_mm_s"], event["coast_mm"], event["brake_mm"]) == (22, .42, .605)
    assert event["stop_mm"] == 1.025 and event["stop_ms"] == 75
    stages = power(r)["stages"]
    assert "delay_overrun" in stages["engaged"]["issues"]
    assert all(stages[k]["issues"] == ["stop_overrun"] for k in ("withdrawing", "refill", "inserting"))
    assert r["status"] == "hold" and r["preferred"] == []
    assert not any(r[k] for k in ("production_release", "purchase_authorized", "motion_authorized"))
    assert "event_measurement" in event["pending"]
    assert "response_measurement" in power(r)["pending"]
    json.dumps(r, allow_nan=False)


def test_weak_transition_and_short_coverage_not_hidden_by_late_force():
    r = screen(fault(takeover_ms=6000), action(periods=[
        dict(until_ms=1, hold_N=0), dict(until_ms=5500, hold_N=100)]))
    row = power(r)["stages"]["engaged"]
    assert row["coverage_ms"] == 5500 and row["periods"][1]["start_ms"] == 1
    assert row["periods"][0]["margin_N"] < 0 < row["periods"][1]["margin_N"]
    assert "hold_coverage" in row["pending"] and "holding_force" in row["issues"]
    assert "pin_intrusion_risk" in power(r)["stages"]["refill"]["issues"]


def test_free_coast_can_reach_closed_stop_before_full_follow_probe():
    r = screen()
    row = power(r)["stages"]["engaged"]
    assert row["initial_gap_mm"] < r["events"]["power"]["stop_mm"] < row["travel_bound_mm"]
    assert row["issues"] == ["pin_impact_possible"]


def test_force_recomputed_for_peak_braking_and_original_hold_evidence_is_required():
    baseline = screen()
    severe = screen(fault(brake_max_mm_s2=40000))
    assert severe["events"]["power"]["limits"]["hold_required_N"] > (
        baseline["events"]["power"]["limits"]["hold_required_N"])
    assert "drive" in severe["events"]["power"]["issues"]
    assert "passive_hold" in power(severe)["drive"]["loss"]["pending"]
    assert "drive_evidence" in power(severe)["pending"]


def test_late_return_can_hit_stopped_workpiece_and_partial_pin_has_no_free_travel():
    r = screen(response=action(return_delay_ms=4900, return_speed_mm_s=10))
    assert r["events"]["power"]["stop_ms"] == 30
    assert power(r)["stages"]["refill"]["return_mm"] == 1
    for phase in ("withdrawing", "inserting", "refill"):
        assert "pin_intrusion_risk" in power(r)["stages"][phase]["issues"]
    early = screen(response=action(return_delay_ms=4999, return_speed_mm_s=1))
    assert not power(early)["stages"]["refill"]["issues"]
    assert "pin_intrusion_risk" in power(early)["stages"]["inserting"]["issues"]


def test_refill_guaranteed_clearance_cannot_exceed_geometric_limit_or_retracted_stroke():
    row = power(screen(response=action(return_delay_ms=0, return_speed_mm_s=1000,
                                      refill_clearance_mm=100)))["stages"]["refill"]
    assert row["return_clearance_mm"] == 4-.1-1-.12
    assert row["return_mm"] == 4 and row["issues"] == ["pin_intrusion_risk"]


def test_takeover_and_drive_duty_do_not_truncate_later_stop():
    r = screen(fault(brake_min_mm_s2=1, takeover_ms=100))
    assert r["events"]["power"]["required_ms"] == 10010
    assert "takeover_before_stop" in r["events"]["power"]["issues"]
    assert "hold_coverage" in power(r)["stages"]["engaged"]["pending"]
    assert "pin_intrusion_risk" in power(r)["stages"]["refill"]["issues"]


@pytest.mark.parametrize("brake", [None, 0])
def test_no_brake_bound_never_infers_standstill_or_credits_finite_return_delay(brake):
    r = screen(fault(brake_min_mm_s2=brake, brake_max_mm_s2=None))
    event = r["events"]["power"]
    assert event["stop_ms"] is None and event["stop_mm"] is None and event["brake_mm"] is None
    assert {"no_stop_bound", "peak_deceleration"} <= set(event["pending"])
    row = power(r)["stages"]["refill"]
    assert "unbounded_stop_time" in row["pending"] and "pin_intrusion_risk" in row["issues"]


def test_missing_independent_fault_evidence_still_shows_motion_exposure():
    q = FeedLoss(events=dict(power=fault(), air=fault(travel_mm={})),
                 responses={"unit": {"power": action()}})
    result = screen_feed_loss(q, demand(), *fixture())
    assert "missing_combined" in result["pending"]
    air = result["candidates"]["unit"]["events"]["air"]
    assert "fault_response" in air["pending"]
    assert "hold_coverage" in air["stages"]["engaged"]["pending"]
    assert "travel_bound" in air["stages"]["refill"]["pending"]
    assert "pin_intrusion_risk" in air["stages"]["refill"]["issues"]
    assert not power(result)["stages"]["refill"]["issues"]


def test_record_labels_preserved_without_claiming_measurement_verified():
    r = screen(fault(evidence="measured", record="record1"), action(evidence="measured", record="record2"))
    assert r["events"]["power"]["record"] == "record1" and power(r)["record"] == "record2"
    assert "fault_test_records" in r["pending"] and r["status"] == "hold"


@pytest.mark.parametrize("change", [dict(evidence="measured"), dict(speed_mm_s=-1),
    dict(brake_min_mm_s2=2000), dict(delay_ms=True), dict(brake_min_mm_s2=1e-320)])
def test_invalid_bounds_rejected(change):
    with pytest.raises(ValidationError):
        screen(fault(**change))


def test_mismatched_response_identity_failed_gate_and_ambiguous_intervals_rejected():
    idx, gate = fixture()
    for periods in ([dict(until_ms=0, hold_N=1)], [dict(until_ms=4, hold_N=1)]*2):
        with pytest.raises(ValidationError):
            screen(response=action(periods=periods))
    with pytest.raises(ValidationError):
        FeedLoss(events={"power": fault()}, responses={"unit": {"air": action()}})
    with pytest.raises(ValueError, match="unknown feed drive"):
        q = FeedLoss(events={"power": fault()}, responses={"other": {"power": action()}})
        screen_feed_loss(q, demand(), idx, gate)
    with pytest.raises(ValueError, match="geometry gate"):
        screen_feed_loss(FeedLoss(events={"power": fault()}), demand(), idx, gate | {"issues": ["insertion"]})
