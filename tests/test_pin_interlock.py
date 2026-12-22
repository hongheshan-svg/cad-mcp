"""Passive stops are credited only across their own registered fault interval."""
import json

from pydantic import ValidationError
import pytest

from cadmcp.pin_interlock import PinInterlock, screen_pin_interlock


def geometry():
    return dict(scope="identical_parts_straight_refill_only", status="collision", retract_mm=6,
                opened_bound=True, clearance_lower_mm=3, collision_upper_mm=3.5,
                pin_bounds={key: dict(opened_bound=True, clearance_lower_mm=value)
                            for key, value in (("L", 3), ("R", 3.2))},
                witnesses=[dict(piece=1, travel_mm=4, return_mm=3.5, overlap_mm3={"L": .01})])


def event(**kw):
    return dict(evidence="trial", basis="synthetic", takeover_ms=200, return_speed_mm_s=20) | kw


def stop(**kw):
    return dict(basis="synthetic", evidence="trial", kind="mechanical_stop",
                sources=["power", "air"], engaged_before_loss=True, duration_ms=200, free_play_mm=2,
                tolerance_mm=.2, wear_mm=.1, deflection_mm=.3) | kw


def inspect(fault=None, catch=None, g=None):
    q = PinInterlock(events={"power": fault or event()}, stops={"catch": catch or stop()})
    return screen_pin_interlock(q, g or geometry())


def protected(report, source="power"):
    return report["stops"]["catch"]["events"][source]


def test_witness_and_bound_not_an_operating_release():
    r = inspect()
    assert r["events"]["power"]["return_upper_mm"] == 4
    assert r["events"]["power"]["witness_in_envelope"]
    assert r["witnesses"] == geometry()["witnesses"]
    bounded = protected(r)
    assert bounded["unrestrained_mm"] == 4
    assert bounded["stop_applied"] and bounded["return_upper_mm"] == 2.6
    assert bounded["margin_mm"] == .4 and bounded["witness_in_envelope"] is False
    assert not bounded["issues"] and "stop_measurement" in bounded["pending"]
    assert r["status"] == "hold" and r["preferred"] == []
    assert not any(r[k] for k in ("production_release", "motion_authorized", "purchase_authorized",
                                  "mechanical_verified", "safe_return_verified"))
    json.dumps(r, allow_nan=False)


@pytest.mark.parametrize("play,issue", [(2.4, "clearance_unproven"), (2.6, "clearance_unproven"),
                                         (2.9, "witness_in_envelope")])
def test_limit_tolerance_and_wear_consume_margin_including_boundary(play, issue):
    row = protected(inspect(catch=stop(free_play_mm=play)))
    assert row["margin_mm"] <= 0 and row["issues"] == [issue]


@pytest.mark.parametrize("change,issue", [
    (dict(kind="control_signal", free_play_mm=0), "signal_only"),
    (dict(engaged_before_loss=False), "stop_not_engaged"),
    (dict(duration_ms=199.99), "stop_duration"),
])
def test_signal_or_late_or_short_stop_does_not_limit_stroke(change, issue):
    r = inspect(event(return_delay_ms=199, delay_basis="control_signal"), stop(**change))
    row = protected(r)
    assert not row["stop_applied"] and row["return_upper_mm"] == 4
    assert row["credited_delay_ms"] == 0 and "delay_not_credited" in row["pending"]
    assert issue in row["issues"] and row["witness_in_envelope"]


def test_missing_combined_failure_never_inherits_single_fault_coverage():
    r = inspect()
    missing = protected(r, "combined")
    assert {"missing_fault", "source_not_covered"} <= set(missing["pending"])
    assert not missing["stop_applied"] and missing["return_upper_mm"] == 6
    unknown = protected(inspect(event(takeover_ms=None)))
    assert not unknown["stop_applied"] and unknown["witness_in_envelope"]
    assert "stop_duration_unproven" in unknown["pending"]


def test_motion_bound_can_be_tighter_than_stop_no_measured_claim_without_record():
    r = inspect(event(return_delay_ms=150, delay_basis="physical", evidence="measured", record="test A"))
    assert protected(r)["return_upper_mm"] == 1
    assert r["events"]["power"]["record"] == "test A"
    assert "event_measurement" not in r["events"]["power"]["pending"]
    with pytest.raises(ValidationError):
        inspect(event(evidence="measured"))


def test_no_witness_is_not_clearance_and_no_initial_bound_is_not_zero_safe_travel():
    g = geometry() | dict(status="unresolved", collision_upper_mm=None, witnesses=[])
    row = inspect(g=g)["events"]["power"]
    assert row["issues"] == ["clearance_unproven"] and row["witness_in_envelope"] is None
    g.update(opened_bound=False, clearance_lower_mm=0)
    g["pin_bounds"]["L"].update(opened_bound=False, clearance_lower_mm=0)
    row = protected(inspect(event(delay_basis="physical", return_delay_ms=250), g=g))
    assert row["return_upper_mm"] == 0 and row["margin_mm"] == 0
    assert "opened_clearance" in row["pending"] and "clearance_unproven" in row["issues"]


@pytest.mark.parametrize("change", [dict(clearance_lower_mm=4), dict(retract_mm=2),
    dict(opened_bound=False), dict(pin_bounds={}), dict(collision_upper_mm=3.1), dict(witnesses=[]),
    dict(scope="other"), dict(collision_upper_mm=float("nan"))])
def test_inconsistent_geometry_does_not_get_credit(change):
    with pytest.raises(ValueError):
        inspect(g=geometry() | change)


@pytest.mark.parametrize("change", [dict(sources=["air", "air"]), dict(tolerance_mm=-.1),
    dict(wear_mm=False), dict(deflection_mm=float("inf")), dict(engaged_before_loss="yes")])
def test_invalid_stop_inputs(change):
    with pytest.raises(ValidationError):
        inspect(catch=stop(**change))


def test_accepts_actual_closed_interval_proof_without_any_force_or_arc_assumptions():
    pytest.importorskip("OCP")
    from cadmcp.learn.pin_return import inspect_pin_return
    from cadmcp.learn.slot_bridge import _box

    g = inspect_pin_return(_box(-2, 0, -1, 1, -2, 2), {"pin": _box(3.5, 8, -.5, .5, -6, -4)},
                           10., 2, 6., .1, .2)
    result = inspect(g=g)
    assert result["events"]["power"]["witness_in_envelope"]
    assert result["witnesses"] == g["witnesses"]
    assert protected(result)["margin_mm"] == pytest.approx(.6, abs=.00001)
