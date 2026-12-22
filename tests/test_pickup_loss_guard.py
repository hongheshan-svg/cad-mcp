"""An exact reaction or time boundary must not depend on floating-point cancellation."""
from types import SimpleNamespace

import pytest

from cadmcp.pickup_load import PickupPayload, screen
from cadmcp.pickup_vacuum import CupVacuum, load_case, pressure_screen
from test_pickup_load import capacity, duty


def _option(**changes):
    history = dict(basis="intervals", evidence="measured", detection_ms=10, braking_ms=60,
                   securing_ms=30, intervals=[dict(end_ms=100, minimum_kpa=[55, 55])])
    cap = capacity(evidence="documented", normal_N=.5, lateral_N=1, roll_Nmm=1)
    return CupVacuum(basis="test", minimum_kpa=[60, 60], effective_diameter_mm=4.,
                     capacity=cap, loss=history | changes)


def _case(option, accel=1962., pitch=8., depth=20.):
    mass = dict(sha256="1"*64, basis="fixture", mass_upper_kg=.02, center_mm=[0., 0., -depth],
                center_error_mm=[0., 0., 0.], center_z_bounds_mm=[-depth, -depth])
    return load_case(duty(), (accel, 0., 0.), mass, pitch, 0., option.capacity)


@pytest.mark.parametrize("pitch,depth,accel", [(8., 20., 1962.), (10., 30., 1635.)])
def test_exact_zero_reaction_is_unloaded_even_under_sustained_pressure(pitch, depth, accel):
    option = _option()
    case = _case(option, accel, pitch, depth)
    assert case["issues"] == ["left_unloaded", "right_unloaded"]
    assert [c["normal_lower_at_max_mass_N"] for c in case["cups"]] == [0., 0.]
    report = pressure_screen(option, {"braking": case}, 2.)
    assert report["issues"] == ["load_or_contact_limit"]
    assert report["loss"]["pressure_covered_through_ms"] == 100
    assert not report["loss"]["retention_verified"]


@pytest.mark.parametrize("z,dz,accel", [(-20., 0., 1962.), (-1.9, 1.7, 10900.)])
def test_plate_selection_uses_same_strict_reaction_boundary(z, dz, accel):
    payload = PickupPayload(sha256="1"*64, basis="test", mass_upper_kg=.02,
                            center_mm=(0., 0., z), center_error_mm=(0., 0., dz))
    plate = SimpleNamespace(center_xy_mm=(0., 0.), position_error_mm=0.,
                            duty=duty(payloads={"work": payload}, accel_abs_mm_s2=[accel, 0., 0.]))
    option = SimpleNamespace(capacity=capacity())
    result = screen(plate, option, [-4., 4.], 0., [SimpleNamespace(name="work")], [(None, None, 0.)])
    assert result["issues"] == ["payload_outside_limits"]
    assert "maximum_use" not in result


def test_positive_margin_and_decimal_stop_horizon_are_preserved():
    option = _option(detection_ms=.1, braking_ms=.2, securing_ms=0.,
                     intervals=[dict(end_ms=.3, minimum_kpa=[55., 55.]),
                                dict(end_ms=.4, minimum_kpa=[0., 0.])])
    case = _case(option, 1961.99999999)
    assert not case["issues"]
    report = pressure_screen(option, {"braking": case}, 2.)
    assert not report["issues"]
    assert report["loss"]["required_ms"] == .3
    assert report["loss"]["first_unsupported_interval"] is None


def test_short_decimal_history_cannot_be_extended_by_rounding():
    option = _option(detection_ms=1000., braking_ms=1e-14, securing_ms=0.,
                     intervals=[dict(end_ms=1000., minimum_kpa=[55., 55.])])
    report = pressure_screen(option, {"braking": _case(option, 1000)}, 2.)
    assert report["issues"] == ["loss_history_too_short"]
