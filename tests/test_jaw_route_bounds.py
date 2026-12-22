"""Rigid-group contact and close route bounds must stay distinct."""
import pytest

from cadmcp.learn.translation import check_translation
from test_jaw_motion import check, scene
from test_jaw_pickup import box

pytest.importorskip("OCP")


def test_small_positive_corner_overlap_follows_every_candidate_path():
    # A 5 µm incursion on each axis has a very small but measurable volume.
    # The follower is rigid with the head, so path sampling never compares
    # this pair, even if there is ample clearance to the stationary stop.
    req = scene(x=.995, follows=("X", "Z"))
    req.checks_per_path = 1
    report = check(req, box(0, .995, .995, 1, 1, 1))
    assert report["clear_indices"] == []
    hit, = report["rigid_overlaps"]
    assert hit["member"] == "member:plate" and hit["other"] == "Product"
    assert hit["overlap_mm3"] == pytest.approx(.005**3, abs=1e-12)
    for path in report["paths"]:
        assert path["geometry_status"] == path["status"] == "blocked"
        assert not path["waypoints_clear"] and path["distance_checks"] <= 1


def test_coplanar_rigid_contact_is_still_allowed():
    report = check(scene(x=1, follows=("X", "Z")), box(0, .995, .995, 1, 1, 1))
    assert not report["rigid_overlaps"] and report["clear_indices"] == [0, 1]


def test_just_above_required_clearance_stays_unresolved_at_the_last_waypoint():
    moving = {"finger": box(0, 0, 0, 1, 1, 1)}
    fixed = {"stop": box(11.7500005, 0, 0, 1, 1, 1)}
    points = [(0, 0, 0), (10, 0, 0)]
    for budget, reason in ((0, "budget"), (1, "precision")):
        result = check_translation(moving, fixed, points, .75, budget)
        assert result["status"] == "unresolved" and result["reason"] == reason
        assert result["witness"]["waypoint"] == 1 and not result["waypoints_clear"]
        assert result["distance_checks"] == budget
