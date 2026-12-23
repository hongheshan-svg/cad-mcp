"""A clear pickup and drop-off do not establish clearance during transfer."""
import pytest

from cadmcp.learn.translation import check_translation
from test_jaw_pickup import box


def sweep(fixed, points, budget=128):
    return check_translation({"pad": box(0, 0, 0, 2, 2, 2)}, {"stop": fixed}, points, .25, budget)


def test_midpoint_can_miss_a_narrow_obstacle_and_budget_cannot_pass():
    pytest.importorskip("OCP")
    fixed = box(25, 25, .5, .5, .5, .5)
    points = [(0, 0, 0), (100, 100, 0)]
    assert sweep(fixed, points, 1)["status"] == "unresolved"
    result = sweep(fixed, points)
    assert result["status"] == "blocked" and result["waypoints_clear"]
    assert result["witness"]["overlap_mm3"] == pytest.approx(.125)
    assert result["witness"]["offset_mm"] == (25, 25, 0)
    assert sweep(box(25, 35, 0, 1, 1, 1), points)["status"] == "clear"


def test_return_segment_and_last_waypoint_are_checked():
    pytest.importorskip("OCP")
    path = [(0, 0, 0), (0, 20, 0), (20, 20, 0), (20, 0, 0)]
    assert sweep(box(20, 10, 0, 1, 1, 1), path)["witness"]["segment"] == 2
    result = sweep(box(22.25, 0, 0, 1, 1, 1), path)
    assert result["witness"]["waypoint"] == 3 and result["status"] == "blocked"
    result = sweep(box(22.2500001, 0, 0, 1, 1, 1), path)
    assert result["status"] == "unresolved" and result["reason"] == "precision"


@pytest.mark.parametrize("budget,complete,count", [(1, False, 1), (4, True, 2)])
def test_same_pose_reports_simultaneous_hits_within_budget(budget, complete, count):
    pytest.importorskip("OCP")
    moving = {"work": box(0, 0, 0, 1, 1, 1), "jaw": box(0, 1, 0, 1, 1, 1)}
    result = check_translation(moving, {"stop": box(10, 0, 0, 1, 2, 1)},
                               [(0, 0, 0), (20, 0, 0)], .2, budget)
    assert result["status"] == "blocked" and result["distance_checks"] <= budget
    assert result["offset_scan_complete"] is complete
    assert len(result["violations_at_offset"]) == count
