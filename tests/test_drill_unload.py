import itertools
import math

import pytest

from test_drill_arm import design, option, screen
from test_drill_route import bound


def handoff(**updates):
    row = option()
    row["unload"] = dict(basis="trial release", park_mm=[40, 11], exit_y_mm=50, xy_loss_mm=.2,
                         lift_max_mm=12, lift_step_mm=.1, lift_error_mm=.1,
                         opening_loss_mm=.2, opening_limit_mm=10) | updates
    row["bounds"]["fence"] = bound(-12, 19.5, 8, 21, -10.6)
    return row


def test_release_grid_checks_both_limits_against_independent_corner_enumeration():
    r = screen(design(a=handoff()))
    assert r["comparison"]["preferred"] == ["a"] and not r["production_release"]
    assert {"edge_release", "hold_open_interlock", "gripper_sweep"} <= set(r["pending"])
    row = r["setups"]["a"]
    assert row["parking"]["lift_mm"] >= row["minimum_lift"]["lift_mm"]
    arm = row["fixture"]["arm"]
    env = arm["unload"]
    assert env["floor_sources"] == ["fence"] and env["required_exit_y_mm"] == 38.7
    trial = arm["trial"]
    window = trial["unload_window"]
    assert window["required_stroke_mm"] <= trial["required_stroke_mm"] <= 9
    valid = []
    bend = trial["section"]["bending_deflection_mm"]
    for k in range(121):
        h = k/10
        if all(h+dh-thick >= -10.6+.5 and h+dh+.5 <= 9-bend-loss and h+dh <= 12
               for dh, thick, loss in itertools.product([-.1, .1], [13.45, 13.55], [0, .2])):
            valid.append(h)
    assert window["lift_grid_mm"] == [min(valid), max(valid)]
    assert window["trial_lift_mm"] == 3.6
    assert window["max_floor_top_mm"] == pytest.approx(max(valid)-.1-.5-13.55)


@pytest.mark.parametrize(("options", "reason"), [
    (dict(park_mm=[0, 11]), "park_footprint"),  # over the initial plate
    (dict(park_mm=[0, 50]), "park_footprint"),  # only the handoff path
    (dict(park_mm=[31.5, 14]), "park_footprint"),  # chuck reaches across the path
    (dict(lift_max_mm=3.69), "lift_travel"),
    (dict(exit_y_mm=38.69), "exit_distance"),
    (dict(opening_limit_mm=8.99), "overhead"),
    (dict(opening_loss_mm=5.2), "unload_opening"),
])
def test_cheap_unload_conflict_cannot_win(options, reason):
    cheap = handoff(**options)
    cheap.update(total_cost_minor=1, residual_risk=0)
    r = screen(design(bad=cheap, a=handoff()))
    assert r["comparison"]["preferred"] == ["a"]
    row = r["setups"]["bad"]
    assert "visits" not in row and row["status"] == "fixture_conflict"
    arm = row["fixture"]["arm"]
    assert reason in (arm["unload"]["issues"] or arm["issues"])
    if reason == "unload_opening":
        assert arm["trial"]["unload_window"]["lift_grid_mm"] is None
        assert arm["trial"]["required_stroke_mm"] > 9


def test_crossing_before_park_can_require_an_additional_lift_or_reject():
    design_row = handoff()
    design_row["bounds"]["outside"] = bound(24, 10, 25, 12, 3)
    row = screen(design(a=design_row))["setups"]["a"]
    assert row["parking"]["obstacle"] == "outside"
    assert row["minimum_lift"]["lift_mm"] < row["parking"]["lift_mm"] == 3.6
    design_row["bounds"]["outside"]["top_mm"] = 8
    row = screen(design(a=design_row))["setups"]["a"]
    assert row["status"] == "park_leg_conflict" and row["parking"]["travel_margin_mm"] < 0


def test_no_silent_exclusions_or_unreachable_park():
    with pytest.raises(ValueError, match="unloading"):
        design(a=option(), b=handoff())
    row = handoff(exit_y_mm=38.85, xy_loss_mm=.35)
    row["bounds"]["far"] = bound(-5, 80, 5, 90, 80)
    row["bounds"]["near"] = bound(23.85, 23.5, 24.2, 25.5, 80)
    r = screen(design(a=row))["setups"]["a"]
    assert r["status"] == "route_found" and r["fixture"]["arm"]["unload"]["exit_margin_mm"] == 0
    row["bounds"]["near"]["low_mm"][0] = math.nextafter(23.85, 0)
    r = screen(design(a=row))["setups"]["a"]
    assert r["status"] == "fixture_conflict"
    assert r["fixture"]["arm"]["unload"]["floor_sources"] == ["near"]
