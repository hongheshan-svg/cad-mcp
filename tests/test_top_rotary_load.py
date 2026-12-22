"""Review turn accelerations in the cup-pair frame using the carried mass."""
from copy import deepcopy
import json
import math

import pytest
from pydantic import ValidationError

from cadmcp.jaw_grip_trial import TrialDuty
from cadmcp.pickup_vacuum import CupVacuum, load_case
from cadmcp.top_rotary_load import TurnDuty, review_turn


def _inputs():
    duty = TrialDuty(native_sha256="0"*64, step_sha256="1"*64, configuration="Main",
                     basis="test drive X up", vertical_axis="X", mass_kg=.02, allowance_fraction=0.,
                     horizontal_accel_mm_s2=100, vertical_accel_mm_s2=200, factor=2, friction_min=.2,
                     lever_error_mm=(.5, .4, .3),
                     loss_cases={"brake": dict(basis="trial", stopped_ms=800, supported_ms=1500,
                                               friction_min=.1, horizontal_accel_mm_s2=300,
                                               vertical_accel_mm_s2=10)})
    vac = CupVacuum(basis="bench", effective_diameter_mm=12., minimum_kpa=(65., 65.),
                    capacity=dict(basis="fixture", evidence="documented", vacuum_required_kpa=40,
                                  normal_N=3, lateral_N=5, roll_Nmm=20, residual_risk=1),
                    loss=dict(basis="test", evidence="measured", detection_ms=100, braking_ms=700,
                              securing_ms=700, intervals=[dict(end_ms=1500, minimum_kpa=[55., 55.])]))
    mass = dict(sha256=duty.step_sha256, basis=duty.basis, mass_upper_kg=.02,
                center_mm=[1., -2., -5.], center_error_mm=[.3, .4, .5], center_z_bounds_mm=[-5.5, -4.5])
    row = dict(loads=dict(mass=mass), maximum_play_mm=.05, local_x_mm=[0., 20.])
    turn = TurnDuty(basis="peak rates including stops", max_speed_deg_s=math.degrees(2.),
                    max_accel_deg_s2=math.degrees(3.))
    return dict(turn=turn, duty=duty, vacuum=vac, row=row, pitch_mm=20.,
                pivot_xy_mm=(-10., 4.), position_error_mm=.2, outer_radius_mm=6.)


def test_rate_units_pivot_errors_and_braking_extremes_are_kept_per_case():
    args = _inputs()
    old = deepcopy(args)
    result = review_turn(**args)
    assert args == old
    assert result["center_to_axis_abs_upper_mm"] == pytest.approx([11.5, 6.6])
    assert result["centripetal_accel_mm_s2"] == pytest.approx([46., 26.4, 0.])
    assert result["tangential_accel_mm_s2"] == pytest.approx([19.8, 34.5, 0.])
    assert result["added_accel_mm_s2"] == pytest.approx([65.8, 60.9, 0.])
    normal, stop = (result["cases"][k] for k in ("normal", "stop:brake"))
    assert normal["accel_abs_mm_s2"] == pytest.approx([165.8, 160.9, 200.])
    assert stop["accel_abs_mm_s2"] == pytest.approx([365.8, 360.9, 200.])
    assert result["cases"]["holding"]["accel_abs_mm_s2"] == [0., 0., 0.]
    assert not result["issues"]
    assert {"distributed_inertia", "yaw_torque", "combined_rotary_capacity"} <= set(result["pending"])
    assert not any(result[k] for k in ("motion_authorized", "lifting_verified", "production_release"))
    json.dumps(result, allow_nan=False)


def test_centered_ideal_point_has_no_turn_acceleration_but_still_needs_inertia():
    args = _inputs()
    mass = args["row"]["loads"]["mass"]
    mass["center_error_mm"] = [0., 0., .5]
    args["row"]["maximum_play_mm"] = args["position_error_mm"] = 0.
    args["pivot_xy_mm"] = tuple(mass["center_mm"][:2])
    result = review_turn(**args)
    assert result["added_accel_mm_s2"] == [0., 0., 0.]
    ref = load_case(args["duty"], [100, 100, 200], mass, 20., 0., args["vacuum"].capacity)
    assert result["cases"]["normal"]["cups"] == ref["cups"]
    assert "distributed_inertia" in result["pending"]


@pytest.mark.parametrize("pivot,speed,accel", [
    ((-100., 0.), 3600., 1.), ((100., 0.), 3600., 1.),
    ((0., -200.), 1., 9000.), ((0., 200.), 1., 9000.),
])
def test_either_rotary_term_can_unload_a_translation_candidate(pivot, speed, accel):
    args = _inputs()
    assert not review_turn(**args)["cases"]["normal"]["issues"]
    args.update(pivot_xy_mm=pivot, turn=TurnDuty(basis="fast", max_speed_deg_s=speed, max_accel_deg_s2=accel))
    result = review_turn(**args)
    assert "left_unloaded" in result["cases"]["normal"]["issues"]
    assert "load_or_contact_limit" in result["pressure"]["issues"]
    assert not result["cases"]["holding"]["issues"]


def test_combined_stopping_demand_and_loss_horizon_are_not_replaced_by_nominal():
    args = _inputs()
    stop = args["duty"].loss_cases["brake"]
    stop.vertical_accel_mm_s2 = 9500.
    stop.horizontal_accel_mm_s2 = 460.
    stop.supported_ms = 1501
    result = review_turn(**args)
    assert not result["cases"]["normal"]["issues"]
    assert "left_unloaded" in result["cases"]["stop:brake"]["issues"]
    assert "loss_horizon_shorter_than_shared_duty" in result["pressure"]["issues"]
    assert not result["pressure"]["loss"]["retention_verified"]


@pytest.mark.parametrize("key,bad", [("max_speed_deg_s", 0.), ("max_speed_deg_s", True),
                                      ("max_accel_deg_s2", float("inf")), ("basis", "")])
def test_turn_requires_finite_positive_rate_bounds_and_a_basis(key, bad):
    values = dict(basis="fixture", max_speed_deg_s=90., max_accel_deg_s2=180.)
    with pytest.raises(ValidationError):
        TurnDuty(**(values | {key: bad}))


def test_stale_layout_and_mass_do_not_become_a_trial():
    args = _inputs()
    for values in (dict(pivot_xy_mm=[1., float("nan")]), dict(pitch_mm=22.),
                   dict(position_error_mm=.01), dict(outer_radius_mm=5.)):
        with pytest.raises(ValueError):
            review_turn(**(args | values))
    args["row"]["loads"]["mass"]["sha256"] = "2"*64
    with pytest.raises(ValueError, match="different products"):
        review_turn(**args)
