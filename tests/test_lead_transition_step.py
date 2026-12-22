"""Geometric witnesses of a conical pin translated laterally inside a throat."""
import json
import math

import pytest

pytest.importorskip("OCP")

from cadmcp.learn import lead_transition as lead


CASE = dict(shaft_radius_mm=4.985, tip_radius_mm=4.275, lead_mm=1.47, tilt_deg=.012,
            depth_mm=.62, initial_offset_mm=.21, final_offset_mm=.006, throat_mm=4.993837722339832)


def check(**changes):
    result = lead.verify_transition(**(CASE | changes))
    json.dumps(result, allow_nan=False)
    assert result["passed"] == result["continuous_clear"] == (not result["issues"])
    assert not result["self_centering_verified"] and not result["motion_authorized"]
    assert not result["production_release"]
    return result


def test_actual_throat_radial_and_perpendicular_clearances_differ():
    r = check()
    assert r["passed"] and r["overlap_mm3"] == 0
    assert r["clearance_mm"] == pytest.approx(.20878919165)
    assert r["measured_gap_mm"] == pytest.approx(.18798915549)
    assert r["measured_gap_mm"] == pytest.approx(r["extreme_gap_mm"])
    assert r["lead_station_mm"] > CASE["depth_mm"]
    assert r["envelope_radius_mm"] + r["clearance_mm"] == pytest.approx(CASE["throat_mm"])


def test_endpoint_azimuth_independent_and_no_false_credit_from_final_alignment():
    approach = check(initial_offset_mm=.45, final_offset_mm=0)
    retreat = check(initial_offset_mm=0, final_offset_mm=.45)
    for result in [approach, retreat]:
        assert "throat_interference" in result["issues"]
        assert result["overlap_mm3"] > 0
        assert result["max_offset_mm"] == .45
        assert result["clearance_mm"] < 0
    assert approach["overlap_mm3"] == pytest.approx(retreat["overlap_mm3"])


def test_tilt_or_progression_changes_an_initially_clear_path_to_actual_interference():
    assert check(tilt_deg=0, initial_offset_mm=.4)["passed"]
    for row in (check(tilt_deg=1, initial_offset_mm=.4), check(depth_mm=1.1)):
        assert not row["passed"] and row["overlap_mm3"] > 0
        assert row["measured_gap_mm"] == 0


def test_orthogonal_cone_extreme_and_clipped_distance_to_the_back_edge():
    slope = (.5/2.2)
    dims = dict(tilt_deg=0, shaft_radius_mm=5, tip_radius_mm=4.5,
                lead_mm=2.2, depth_mm=1.1, initial_offset_mm=.12)
    r = check(**dims, throat_mm=5)
    assert r["passed"] and r["cone_radius_at_plane_mm"] == pytest.approx(4.75)
    assert r["measured_gap_mm"] == pytest.approx(.13/math.hypot(1, slope))
    clipped = check(**dims, throat_mm=10)
    assert clipped["passed"]
    assert clipped["measured_gap_mm"] == pytest.approx(math.hypot(10-5-.12, 1.1))
    touch = check(**dims, throat_mm=4.87)
    assert "insufficient_radial_clearance" in touch["issues"]


def test_tilted_lead_with_shoulder_entering_is_outside_scope_even_for_oversized_bore():
    r = check(depth_mm=1.4, tilt_deg=1, throat_mm=20)
    assert r["shoulder_setback_mm"] < 0
    assert r["issues"] == ["outside_conical_lead"]
    assert r["measured_gap_mm"] is None


def test_missing_or_contradictory_kernel_evidence_is_not_a_pass(monkeypatch):
    def unavailable(*args):
        raise ValueError("invalid result")

    monkeypatch.setattr(lead, "_extreme", unavailable)
    assert "indeterminate_throat_geometry" in check()["issues"]
    monkeypatch.setattr(lead, "_extreme", lambda *args: dict(measured_gap_mm=1., overlap_mm3=0.))
    assert "inconsistent_throat_measurement" in check()["issues"]


@pytest.mark.parametrize("changes", [
    dict(shaft_radius_mm=4.275), dict(shaft_radius_mm=2.), dict(tip_radius_mm=0),
    dict(lead_mm=0), dict(throat_mm=-1), dict(depth_mm=-.1), dict(initial_offset_mm=-.2),
    dict(final_offset_mm=-.2), dict(tilt_deg=90), dict(tilt_deg=-1), dict(tilt_deg=True),
    dict(throat_mm=math.nan), dict(depth_mm=math.inf),
])
def test_invalid_geometry(changes):
    with pytest.raises(ValueError):
        lead.verify_transition(**(CASE | changes))
