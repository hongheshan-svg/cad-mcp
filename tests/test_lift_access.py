import asyncio
import math

import pytest

from cadmcp.lift_access import _free
from cadmcp.rotary_clearance import plan_rotary_clearance
import retired_entries as retired


def request():
    return dict(basis="Synthetic leaf", axis="Z", origin_mm=[0, 0, 0],
                start_deg=0, end_deg=-90, clearance_mm=1,
                moving={"Door": [-1, 1, 0, 100, 3, 45]},
                stationary={"Load": [-60, -10, 40, 80, 0, 25], "Shelf": [-70, 0, 0, 100, -10, 0]},
                access=dict(basis="nominal", payload="Load", supports=["Shelf"], lift_mm=5,
                            pull_axis="X", exit_plane_mm=10, overrun_mm=20, stop_error_deg=2))


def test_mcp_load_trailing_face_and_stop_interval():
    from cadmcp.gateway import server

    result = asyncio.run(retired.mcp.call_tool("cad_plan_rotary_clearance",
        dict(request=request()))).structured_content
    assert result["ok"] and result["passed"]
    a = result["access"]
    assert a["support_patch_mm2"] == {"Shelf": 2000}
    assert a["pull_mm"] == 90
    assert a["removed_mm"] == [30, 80, 40, 80, 5, 30]
    assert a["lift_sweep_mm"] == [-60, -10, 40, 80, 0, 30]
    assert a["pull_sweep_mm"] == [-60, 80, 40, 80, 5, 30]
    start, end = a["command_windows_deg"][0]
    # At the outer x=80 edge of the pull, resolve corner-to-leaf distance.
    theta = math.degrees(math.atan2(80, 40)+math.asin(2/math.hypot(80, 40)))
    assert start == pytest.approx(-theta-2) and end == -88
    assert end < a["trial_deg"] < start
    assert not a["motion_authorized"] and not result["production_release"]


def test_parking_clear_but_cannot_reach_it():
    q = request()
    q["stationary"]["Bracket"] = [54, 55, 60, 61, 36, 37]
    a = plan_rotary_clearance(q)["access"]
    assert a["parking_only_deg"] and not a["command_windows_deg"]
    assert not a["static_conflicts"] and a["opening_conflicts"][0]["stationary"] == "Bracket"


def test_early_park_still_possible_before_late_obstruction():
    q = request()
    q["stationary"]["End"] = [90, 91, .5, 1, 36, 37]
    r = plan_rotary_clearance(q)
    assert not r["passed"]
    a = r["access"]
    assert a["command_windows_deg"][0][1] > -88
    assert a["trial_deg"] < -60


def test_named_closed_contact_remains_conditional():
    q = request()
    q["stationary"]["Seat"] = [-3, -1, 85, 90, 10, 15]
    assert not plan_rotary_clearance(q)["access"]["command_windows_deg"]
    q["access"]["closed_seats"] = {"Door": ["Seat"]}
    r = plan_rotary_clearance(q)
    assert not r["passed"] and r["access"]["command_windows_deg"]
    assert r["access"]["conditional_seats"][0]["requires_review"]
    q["stationary"]["Seat"][1] = -.9
    with pytest.raises(ValueError, match="only at zero"):
        plan_rotary_clearance(q)


@pytest.mark.parametrize("stage, obstacle", [
    ("lift", [-50, -40, 50, 60, 30.5, 32]),
    ("pull", [20, 24, 50, 60, 0, 5]),
])
def test_static_conflict(stage, obstacle):
    q = request()
    q["stationary"]["Bar"] = obstacle
    a = plan_rotary_clearance(q)["access"]
    assert not a["command_windows_deg"] and a["trial_deg"] is None
    assert any(c["stage"] == stage and c["obstacle"] == "Bar" for c in a["static_conflicts"])


def test_support_still_checked_during_pull_and_tolerance_consumes_window():
    q = request()
    q["access"]["lift_mm"] = 1
    a = plan_rotary_clearance(q)["access"]
    assert a["static_conflicts"] == [dict(stage="pull", obstacle="Shelf", gap_mm=1)]
    q = request()
    q["access"]["stop_error_deg"] = 20
    assert not plan_rotary_clearance(q)["access"]["command_windows_deg"]


def test_reverse_exit_and_lift():
    q = request()
    q["end_deg"] = 90
    q["access"].update(exit_plane_mm=-10, lift_mm=-5)
    for box in [*q["stationary"].values(), *q["moving"].values()]:
        for i in (0, 4):
            box[i:i+2] = [-box[i+1], -box[i]]
    a = plan_rotary_clearance(q)["access"]
    assert a["pull_mm"] == -90 and a["removed_mm"] == [-80, -30, 40, 80, -30, -5]
    assert a["command_windows_deg"][0][1] == 88


def test_single_contact_and_overlapping_forbidden_bands():
    assert _free([(5, 6), (3, 3), (5, 8), (7, 10)], 13, 1, -1) == [[-1, -2], [-11, -12]]
    assert not _free([(10, 15)], 2, 1, 1)


@pytest.mark.parametrize("change", [
    dict(exit_plane_mm=-40), dict(lift_mm=0), dict(pull_axis="Z"), dict(payload="X"),
    dict(supports=["Load"]), dict(supports=["Shelf", "Shelf"]), dict(closed_seats={"Door": ["Load"]}),
])
def test_invalid_inputs(change):
    q = request()
    q["access"].update(change)
    with pytest.raises(ValueError):
        plan_rotary_clearance(q)


def test_support_must_bear_on_lifting_face():
    q = request()
    for shelf in ([-70, 0, 0, 100, -10, 1], [-70, -60, 0, 100, -10, 0]):
        q["stationary"]["Shelf"] = shelf
        with pytest.raises(ValueError, match="support"):
            plan_rotary_clearance(q)


def test_side_step_changes_only_removal_and_rechecks_side_obstacles():
    q = request()
    # Keep this obstacle outside the opening arc by moving the exit plane.
    q["access"]["exit_plane_mm"] = 110
    q["stationary"]["Post"] = [105, 110, 40, 45, 0, 31]
    old = plan_rotary_clearance(q)["access"]
    assert old["static_conflicts"] and not old["command_windows_deg"]
    q["access"]["side_step_mm"] = 12
    new = plan_rotary_clearance(q)["access"]
    assert new["raised_mm"] == old["raised_mm"] and new["command_windows_deg"]
    assert new["side_axis"] == "Y" and new["side_sweep_mm"] == [-60, -10, 40, 92, 5, 30]
    assert new["removed_mm"][2:4] == [52, 92]
    q["stationary"]["SideStop"] = [-41, -40, 84, 86, 11, 12]
    failed = plan_rotary_clearance(q)["access"]
    assert any(c["stage"] == "side_step" for c in failed["static_conflicts"])
    assert not failed["command_windows_deg"]


def test_negative_side_step_can_reduce_parking_range():
    q = request()
    q["access"]["side_step_mm"] = -39
    r = plan_rotary_clearance(q)
    assert not r["access"]["command_windows_deg"]
    assert not r["passed"]
