"""Rigid-group contact and close route bounds must stay distinct."""
import pytest

from cadmcp.learn.translation import check_translation
from test_jaw_pickup import box

pytest.importorskip("OCP")


def test_just_above_required_clearance_stays_unresolved_at_the_last_waypoint():
    moving = {"finger": box(0, 0, 0, 1, 1, 1)}
    fixed = {"stop": box(11.7500005, 0, 0, 1, 1, 1)}
    points = [(0, 0, 0), (10, 0, 0)]
    for budget, reason in ((0, "budget"), (1, "precision")):
        result = check_translation(moving, fixed, points, .75, budget)
        assert result["status"] == "unresolved" and result["reason"] == reason
        assert result["witness"]["waypoint"] == 1 and not result["waypoints_clear"]
        assert result["distance_checks"] == budget
