"""Offline checks for the rigid tool group, in separate local and world frames."""
import json

import pytest

from cadmcp.learn import arc_handling as handling
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_pair import _read, _write_step

pytest.importorskip("OCP")


@pytest.fixture
def scene():
    plate = _box(-2, 2, -2, 2, 0, 2)
    tools = {"foot": _read(_write_step(_box(-.5, .5, -.5, .5, 2, 4))),
             "bridge": _box(-.5, .5, -.5, 4, 4, 5)}
    fixed = {"seat": _box(95, 130, 10, 30, 8, 12)}
    return dict(plate=plate, fixed=fixed, tools=tools,
                centers=[[100, 20, 18], [120, 20, 18], [120, 20, 12]], clearance_mm=.1)


def test_touching_tools_and_clear_translation_are_not_a_gripping_claim(scene):
    result = handling.check_handling(**scene)
    json.dumps(result, allow_nan=False)
    assert result["passed"] and result["status"] == "clear" and not result["issues"]
    assert result["detached_from_plate"] == ["bridge"]
    assert not result["motion_authorized"] and not result["grip_verified"] and not result["production_release"]
    assert [r["status"] for r in result["pairs"]] == ["contact_review", "separated", "contact_review"]
    travel = result["travel"]
    assert travel["length_mm"] == 26 and travel["waypoints_clear"]
    assert travel["limiting_bound"]["gap_lower_mm"] == pytest.approx(2, abs=2e-6)
    assert travel["distance_checks"] == 0


@pytest.mark.parametrize("segment,x,z", [(0, 105, 22.2), (1, 120, 19.2)])
def test_intermediate_collision_with_all_three_waypoints_clear(scene, segment, x, z):
    scene["fixed"]["post"] = _box(x-.1, x+.1, 23, 23.5, z, z+.2)
    result = handling.check_handling(**scene)
    assert not result["passed"] and result["status"] == "blocked"
    assert result["travel"]["waypoints_clear"]
    w = result["travel"]["witness"]
    assert w["moving"] == "bridge" and w["obstacle"] == "post" and w["segment"] == segment
    assert w["offset_mm"][0] == pytest.approx(x) and w["overlap_mm3"] == pytest.approx(.02)


def test_seated_clearance_includes_tool_even_when_plate_contact_intentional(scene):
    scene["clearance_mm"] = 2.
    result = handling.check_handling(**scene)
    hit = result["travel"]["witness"]
    assert not result["passed"] and hit["waypoint"] == 2 and hit["moving"] == "foot"
    assert hit["overlap_mm3"] == 0. and hit["gap_mm"] == pytest.approx(2.)


@pytest.mark.parametrize("occupied,z", [("plate", .2), ("foot", 2.2)])
def test_internal_penetration_even_when_contained_and_travel_clear(scene, occupied, z):
    scene["tools"]["pin"] = _box(-.2, .2, -.2, .2, z, z+.2)
    result = handling.check_handling(**scene)
    assert result["status"] == "blocked" and not result["passed"] and result["travel"]["status"] == "clear"
    assert result["issues"] == [f"penetration:{occupied}:pin"]
    row, = [p for p in result["pairs"] if p["status"] == "overlap"]
    assert row["overlap_mm3"] == row["reverse_overlap_mm3"] == pytest.approx(.032)


def test_budget_exhausted_after_waypoints_is_not_clear(scene, monkeypatch):
    scene["fixed"]["post"] = _box(104, 106, 23, 23.5, 22, 23)
    monkeypatch.setattr(handling, "_BUDGET", 1)
    result = handling.check_handling(**scene)
    assert not result["passed"] and result["status"] == "unresolved"
    assert result["issues"] == ["travel:budget"] and result["travel"]["waypoints_clear"]


@pytest.mark.parametrize("key,bad", [
    ("fixed", {}), ("tools", {}), ("clearance_mm", 0.), ("clearance_mm", float("nan")),
    ("centers", [[1, 2, 3], [0, 0, 4], [0, 0, 1]]),
    ("centers", [[1, 2, 3], [0, 0, 3], [0, 0, 5]]),
    ("centers", [[1, 2, 3], [0, 0, 3], [0, 1, 0]]),
    ("centers", [[1, 2, 3], [0, 0, 3]]),
])
def test_missing_or_malformed_evidence(scene, key, bad):
    scene[key] = bad
    with pytest.raises(ValueError):
        handling.check_handling(**scene)


def test_wrong_local_plate_origin(scene):
    scene["plate"] = _box(1, 5, -2, 2, 0, 2)
    with pytest.raises(ValueError, match="centered"):
        handling.check_handling(**scene)
