from copy import deepcopy
from fractions import Fraction

import pytest
from pydantic import ValidationError

from cadmcp.grip_drive import GripStudy, screen_grip
from cadmcp.grip_stop import GripStop
from test_grip_drive import option, request


def response(mode="absolute", **updates):
    data = dict(mode=mode, basis="test envelope", evidence="bounded", step_mm=.1, overrun_mm=.1,
                stop_error_mm=.1, curve=[dict(compression_mm=x, low_N=y, high_N=y)
                                         for x, y in [(0, 0), (1, 10), (2, 20), (3, 30), (5, 50)]])
    if mode == "individual_touch":
        data["touch_error_mm"] = .1
    return data | updates


def fixture(**changes):
    data = request()
    data.update(radius_min_mm=46, contact=dict(basis="held", diameter_mm=94, diameter_error_mm=.2, offset_mm=0,
                             face_error_mm=.1) | changes)
    data["candidates"]["a"]["stop"] = response()
    return data


def solve(data, **kw):
    return screen_grip(GripStudy(**data), **kw)["proposals"]["a"]["contact_stop"]


def test_fixed_stop_is_a_grid_interval_not_nominal_touch():
    r = solve(fixture())
    assert r["contact_mm"] == [4.8, 5.2]
    assert r["grid_interval_mm"] == [7.3, 7.6] and r["grid_count"] == 4
    assert r["preload_at_first_N"] == [20, 27]
    assert r["compression_spread_mm"] == .7
    assert r["overrun_budget_mm"] == .4
    assert not r["motion_authorized"] and not r["production_release"]
    assert solve(fixture(offset_mm=.2))["issues"] == ["no_grid_stop"]
    assert "root_load_budget" in solve(fixture(), root_limits={"a": 26.99})["issues"]


def test_individual_detection_does_not_cancel_late_contact_travel():
    data = fixture(offset_mm=.4)
    data["candidates"]["a"]["stop"] = response("individual_touch")
    r = solve(data)
    assert r["grid_interval_mm"] == [2.2, 2.7]
    assert r["travel_at_first_mm"] == 8.1
    assert r["compression_spread_mm"] == .5
    data["candidates"]["a"]["stroke_mm"] = 18
    assert "stop_stroke" in solve(data)["issues"]


def test_plateau_endpoints_and_no_extrapolation():
    data = fixture()
    stop = data["candidates"]["a"]["stop"]
    stop["curve"] = [dict(compression_mm=x, low_N=y, high_N=y)
                     for x, y in [(0, 0), (1, 20), (2, 20), (3, 30), (4, 30)]]
    assert solve(data)["grid_interval_mm"] == [6.3, 8.6]
    stop["curve"] = stop["curve"][:2]
    assert "compression_outside_calibration" in solve(data)["issues"]
    stop["curve"][1]["low_N"] = 19.999
    assert "insufficient_calibrated_force" in solve(data)["issues"]


def test_narrower_actuator_bounds_and_step_size_can_exclude_a_stop():
    data = fixture()
    data["candidates"]["a"]["closing"].update(low_N=21, high_N=28)
    assert solve(data)["grid_interval_mm"] == [7.4, 7.4]
    data["candidates"]["a"]["stop"]["step_mm"] = .3
    assert "no_grid_stop" in solve(data)["issues"]
    assert not screen_grip(GripStudy(**data))["selected"]


def test_clearance_and_contact_are_checked_before_selection():
    assert "open_contact" in solve(fixture(diameter_mm=104))["issues"]
    assert "no_compression_travel" in solve(fixture(diameter_mm=83))["issues"]
    data = fixture(offset_mm=.2)
    data["candidates"]["b"] = option(total_cost_minor=2000, stop=response("individual_touch"))
    result = screen_grip(GripStudy(**data))
    assert result["selected"] == "b" and "contact_stop" in result["proposals"]["a"]["issues"]
    assert not any(result[k] for k in ("production_release", "motion_authorized", "purchase_authorized"))


def test_missing_wall_or_uncalibrated_candidate_cannot_win():
    data = fixture()
    data["candidates"]["a"]["stop"]["evidence"] = "trial"
    data["candidates"]["b"] = option(total_cost_minor=0)
    assert not screen_grip(GripStudy(**data))["selected"]
    data["duty"].update(wall_limit_N=None, wall_basis=None)
    r = solve(data)
    assert "grid_interval_mm" not in r and "wall_limit" in r["missing"]
    assert r["required_wall_limit_N"] == 27
    data.pop("contact")
    assert "contact_geometry" in screen_grip(GripStudy(**data))["proposals"]["a"]["missing"]


def test_stop_bounds_cover_every_extreme_on_the_returned_grid():
    for mode in ("absolute", "individual_touch"):
        for error in (0, .04, .15, .21):
            data = fixture(offset_mm=error)
            stop = data["candidates"]["a"]["stop"] = response(mode, step_mm=.03)
            r = solve(data)
            if not r["issues"]:
                for point in r["grid_interval_mm"]:
                    for contact in r["contact_mm"]:
                        for sign in (-1, 1):
                            x = Fraction(str(point))+sign*Fraction(1, 10)
                            x += Fraction(1, 10) if sign > 0 else 0
                            if mode == "absolute":
                                x -= Fraction(str(contact))
                            else:
                                x += sign*Fraction(str(stop["touch_error_mm"]))
                            assert 20 <= 10*x <= 30


def test_reject_invalid_curves_and_mixed_contact_references():
    for key, value in (("compression_mm", 0), ("low_N", 11), ("high_N", 31), ("high_N", -1)):
        r = deepcopy(response())
        r["curve"][1][key] = value
        with pytest.raises(ValidationError):
            GripStop(**r)
    with pytest.raises(ValidationError):
        GripStop(**response(touch_error_mm=0))
