"""Common pull yoke and two round stops, with synthetic loads and geometry."""
import json
import math

from pydantic import ValidationError
import pytest

from cadmcp.feed_drive import FeedDrive, screen_feed_drive
from cadmcp.feed_index import FeedIndex


def fixture():
    shape = dict(file="fixture.step", basis="synthetic", sha256="a"*64,
                 drive_from_proxy_mm=[[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]])
    pin = dict(diameter_mm=2, half_pitch_mm=3.4, z_mm=3.55)
    idx = FeedIndex(platform=shape, stop=shape, sensor=shape, basis="test",
                    stop_shift_mm=0, sensor_shift_mm=0, pins=[pin], pin_tip_x_mm=0,
                    pin_length_mm=10, retract_mm=4, pin_error_mm=.1, running_gap_mm=.12,
                    max_follow_mm=.65, axial_error_mm=.1, refill_pitch_mm=20, advances_mm=[2])
    gate = dict(pin=pin, insertion_gaps_mm={"Rear": math.hypot(2.4, 3.55)-4.1, "Product": 1},
                probe_overlap_mm3={"PinL": .1, "PinR": .1}, issues=[])
    return idx, gate


def demand(**kwargs):
    case = dict(push_N=1, queue_mass_kg=.1, accel_mm_s2=2000, impact_N=.3)
    candidate = dict(basis="synthetic", evidence="trial", stroke_mm=4, pull_N=5,
                     radial_limit_N=10, moment_limit_Nmm=100)
    return FeedDrive(**(dict(basis="synthetic", arc_half_pitch_mm=1, arc_radius_mm=3, arc_z_mm=0,
        arc_span_x_mm=[-1, 1], overhang_mm=10, diameter_loss_mm=0, static_error_mm=.01,
        elastic_modulus_mpa=200000, shear_modulus_mpa=75000, shear_factor=.8, allowable_mpa=200,
        factor=2, friction_max=.2, pull_resistance_N=1, loss_axial_N=2, loss_required_ms=5000,
        cases={"load": case}, candidates={"unit": candidate}) | kwargs))


def test_oblique_contact_single_stop_and_common_pull_are_not_shared():
    result = screen_feed_drive(demand(), *fixture())
    row = result["cases"]["load"]
    assert row["queue_N"] == 3 and not row["issues"]
    sine = 2.5/3.9
    normal = 3/(math.sqrt(1-sine**2)-.2*sine)
    assert normal <= row["normal_N"] <= normal+.00003
    assert row["radial_N"] == pytest.approx(normal*math.hypot(1, .2), abs=.00003)
    assert row["lateral_N"] == pytest.approx(math.sqrt(row["radial_N"]**2-9), abs=.00001)
    assert row["root_moment_Nmm"] >= row["radial_N"]*10
    assert row["pull_required_N"] == pytest.approx(2+2*.2*normal, abs=.00002)
    assert row["hold_required_N"] == pytest.approx(4+2*.2*normal, abs=.00002)
    unit = result["candidates"]["unit"]
    assert unit["pull_margin_N"] > 0 and unit["loss"]["pending"] == ["passive_hold"]
    assert not unit["loss"]["verified"] and "drive_evidence" in unit["pending"]
    assert result["status"] == "hold" and result["preferred"] == []
    assert not any(result[k] for k in ("production_release", "motion_authorized", "purchase_authorized"))
    json.dumps(result, allow_nan=False)


def test_bending_plus_shear_on_one_loaded_pin_and_budget():
    q = demand(friction_max=0, static_error_mm=.085, diameter_loss_mm=.02, allowable_mpa=10)
    result = screen_feed_drive(q, *fixture())
    row = result["cases"]["load"]
    area = math.pi*1.98**2/4
    inertia = math.pi*1.98**4/64
    sag = row["radial_N"]*(10**3/(3*200000*inertia)+10/(.8*75000*area))
    assert row["deflection_mm"] == pytest.approx(sag, abs=1e-6)
    assert row["remaining_error_mm"] == pytest.approx(.1-.01-.085-sag, abs=1e-6)
    assert set(row["issues"]) == {"pin_error_budget", "pin_stress"}
    assert result["issues"] == ["pin_load"]
    assert row["pull_required_N"] == 2


def test_dominant_case_capacity_and_loss_are_independent():
    q = demand().model_dump()
    q["cases"]["worst"] = q["cases"]["load"] | {"impact_N": 1}
    q["allowable_mpa"] = None
    q["candidates"]["unit"].update(stroke_mm=3.9, pull_N=4.5, radial_limit_N=None, moment_limit_Nmm=5,
        loss=dict(basis="test", evidence="trial", hold_N=3, duration_ms=4999))
    result = screen_feed_drive(FeedDrive(**q), *fixture())
    assert result["limits"]["pull_required_N"] == result["cases"]["worst"]["pull_required_N"]
    assert "pin_allowable" in result["pending"]
    unit = result["candidates"]["unit"]
    assert set(unit["issues"]) == {"stroke", "pull_required_N", "root_moment_Nmm"}
    assert unit["pull_margin_N"] < 0 and "radial_N" in unit["pending"]
    assert set(unit["loss"]["issues"]) == {"holding_force", "duration"}
    assert unit["loss"]["pending"] and not unit["loss"]["verified"]


@pytest.mark.parametrize("change", [
    {"issues": ["insertion"]}, {"pin": {}}, {"insertion_gaps_mm": {"Rear": 1}},
    {"insertion_gaps_mm": {"Rear": .12, "Product": 1}}, {"probe_overlap_mm3": {"PinL": 1}},
    {"probe_overlap_mm3": {"PinL": float("nan"), "PinR": 1}},
    {"probe_overlap_mm3": {"PinL": 1, "PinR": 1e-6}},
])
def test_unproven_gate_rejected(change):
    idx, gate = fixture()
    with pytest.raises(ValueError):
        screen_feed_drive(demand(), idx, gate | change)


@pytest.mark.parametrize("change, issue", [
    ({"arc_span_x_mm": [1, 4]}, "engagement_or_retraction"),
    ({"arc_span_x_mm": [-2, 0]}, "engagement_or_retraction"),
    ({"arc_z_mm": -1}, "arc_restraint"),
    ({"arc_z_mm": 1}, "arc_insertion"),
    ({"arc_z_mm": .01}, "arc_registration"),
    ({"arc_half_pitch_mm": 4}, "outside_leading_arc"),
    ({"diameter_loss_mm": 2}, "pin_section"),
    ({"friction_max": 1.3}, "unbounded_contact_force"),
])
def test_invalid_arc_or_unbounded_force_never_ranks(change, issue):
    result = screen_feed_drive(demand(**change), *fixture())
    assert issue in result["issues"]
    assert not result["cases"] and not result["candidates"] and not result["preferred"]


@pytest.mark.parametrize("change", [
    {"factor": 1}, {"shear_factor": 0}, {"friction_max": -1}, {"pull_resistance_N": True},
    {"arc_span_x_mm": [2, 1]}, {"candidates": {}}, {"cases": {}}, {"allowable_mpa": float("inf")},
])
def test_reject_invalid_inputs(change):
    with pytest.raises(ValidationError):
        demand(**change)
