import pytest

from cadmcp.port_installation import PortInstallation, screen_installation


def check(coverage="enclosing", *, error=0, clearance=0, move=0, extra=False,
          profile=((2, 2, 2), (4, 1, 1)), **kwargs):
    shaft = dict(obstacle="rod", basis="trial", x_start_mm=-3, axis_y_mm=0, axis_z_mm=0,
                 segments=[dict(length_mm=l, start_radius_mm=r, end_radius_mm=s)
                           for l, r, s in profile]) | kwargs
    if coverage is not None:
        shaft["coverage"] = coverage
    moving = {"rod": [-3, 3, -2, 2, -2, 2]}
    if extra:
        moving["nut"] = moving["rod"]
    spec = PortInstallation.model_validate(dict(
        basis="assembly", travel_x_mm=[-15, 20], clearance_mm=clearance,
        fitting_box_mm=[0, 1, -1, 1, -3, -1.5], stationary_mm={"base": [40, 50, 1, 2, 1, 2]},
        fitting_neighbours_mm=moving, fitting_shaft=shaft))
    return screen_installation(spec, 10, 5, "-Z", 2, 2+move, error)


def test_trial_never_clears_a_co_moving_box_alert():
    r = check(None)
    assert r["fitting_shaft"]["gap_lower_bound_mm"] == .5
    assert r["fitting_shaft"]["exceeds_clearance"] and not r["passed"]
    assert r["review"][0]["obstacle"] == "rod"
    assert check()["passed"]
    r = check(extra=True)
    assert [p["obstacle"] for p in r["review"]] == ["nut"]


def test_seat_motion_offset_and_strict_clearance():
    r = check(move=.3, error=.1, clearance=.7)
    assert r["fitting_shaft"]["gap_lower_bound_mm"] == .7
    assert not r["passed"]
    assert check(move=.3, error=.1, clearance=.6999)["passed"]
    assert not check(error=.5)["passed"]
    assert check(move=1)["fitting_shaft"]["gap_lower_bound_mm"] == pytest.approx(1.25**.5)


def test_conical_side_closest_to_fitting_corner():
    # A 45 degree taper through (0, 1) has nearest point (-.25, 1.25).
    r = check(profile=((2, 2, 2), (1, 2, 1), (3, 1, 1)))["fitting_shaft"]
    assert r["closest_x_mm"] == -.25 and r["segment_index"] == 1
    assert r["gap_lower_bound_mm"] == pytest.approx(.125**.5)


@pytest.mark.parametrize("bad", [
    dict(obstacle="base"), dict(x_start_mm=-2), dict(x_start_mm=-4),
    dict(axis_z_mm=1), dict(profile=((6, 1, 1),)), dict(profile=((6, 0, 0),)),
])
def test_reject_incomplete_bounds_and_wrong_motion(bad):
    with pytest.raises(ValueError):
        check(**bad)


def test_transformed_coordinate_noise_only_decreases_clearance():
    result = check(axis_z_mm=1e-15)
    assert result["passed"]
    assert result["fitting_shaft"]["gap_lower_bound_mm"] <= .5
    assert not check(axis_z_mm=1e-15, clearance=.5)["passed"]
    with pytest.raises(ValueError, match="cover neighbour"):
        check(axis_z_mm=1e-7)
