"""A clear pickup and drop-off do not establish clearance during transfer."""
import pytest
from pydantic import ValidationError

from cadmcp.ir.assembly_resolve import translate
from cadmcp.jaw_contact import verify_contact
from cadmcp.jaw_fit import JawFit
from cadmcp.jaw_route import JawRoute
from cadmcp.learn.translation import check_translation
from test_jaw_contact import fixture, request
from test_jaw_fit import drive
from test_jaw_pickup import box


def route(**kw):
    fixed = dict(basis="mounted at mid travel", source=request().contact.readback.product,
                 drive_from_obstacle_mm=translate(-39.5, -1, 19))
    return dict(basis="test stroke", obstacles=dict(stop=fixed), offsets_mm=[(0, 0, 40)],
                clearance_mm=.5, error_mm=.25, lift=dict(axis="+X", increment_mm=1, steps=4)) | kw


def test_transfer_detects_only_workpiece_and_rechecks_lift_and_drop(drive):
    args = fixture(drive)
    args[0].contact.route = JawRoute(**route())
    verify_contact(*args, obstacles={"stop": box(0, 0, 0, 2, 2, 2)})
    r = args[1]["route_review"]
    assert len(r["moving"]) == 6 and r["assembly_sha256"] == "a"*64
    assert r["clear_indices"] == [3, 4]
    direct, _, near, lifted, _ = r["paths"]
    assert direct["waypoints_clear"] and direct["status"] == "blocked"
    assert direct["witness"]["moving"] == "Product" and direct["witness"]["overlap_mm3"] > 0
    assert near["witness"]["gap_mm"] == pytest.approx(.5)
    assert lifted["length_mm"] == 46 and lifted["limiting_bound"]["gap_lower_mm"] > .75
    assert not r["motion_authorized"] and not r["selection_review"]["preferred"]


def test_incomplete_or_mismatched_scene_is_not_a_free_path(drive):
    args = fixture(drive)
    args[0].contact.route = JawRoute(**route())
    with pytest.raises(ValueError, match="every fixed"):
        verify_contact(*args, obstacles={})
    args[0].contact.route = JawRoute(**route(error_mm=.01))
    with pytest.raises(ValueError, match="pickup error"):
        verify_contact(*args, obstacles={"stop": box()})
    args[5] = box(y=-11.9, width=23.8)
    verify_contact(*args, obstacles={"stop": box()})
    assert "route_review" not in args[1]


def test_only_final_readback_and_valid_rigid_scene_accepted():
    data = request().model_dump()
    data["contact"].update(route=route(), readback=None)
    with pytest.raises(ValidationError, match="route requires"):
        JawFit(**data)
    scene = route()
    scene["obstacles"]["stop"]["drive_from_obstacle_mm"][0][0] = -1
    with pytest.raises(ValidationError, match="rigid"):
        JawRoute(**scene)
    for kw in [dict(offsets_mm=[(0, 0, 0)]), dict(offsets_mm=[(1, 0, 40)]),
               dict(clearance_mm=0), dict(obstacles={}), dict(checks_per_path=0)]:
        with pytest.raises(ValidationError):
            JawRoute(**route(**kw))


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
