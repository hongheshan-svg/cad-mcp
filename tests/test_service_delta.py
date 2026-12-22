"""Reopened service states must identify every remaining occurrence by placed geometry."""
import hashlib
import json

import pytest

from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
from cadmcp.learn.channel_export import _solid
from cadmcp.learn.service_delta import verify_service_state
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_change import _cut_shape
from cadmcp.learn.step_pair import _bounds, _mounted, _volume, _write_step

pytest.importorskip("OCP")
from OCP.BRep import BRep_Builder
from OCP.TopoDS import TopoDS_Compound
from cadmcp.learn.step_access import _cylinder


def _step(*bodies):
    group, builder = TopoDS_Compound(), BRep_Builder()
    builder.MakeCompound(group)
    for body in bodies:
        builder.Add(group, body)
    return _write_step(group)


def _drilled(x):
    stock = _box(-12, 12, -10, 10, 0, 3)
    return _solid(_cut_shape(stock, _cylinder((x, 0, 0), (0, 0, 1), 2., -1., 4.)))


@pytest.fixture(scope="module")
def before():
    placement = matmul(translate(20., 30., 40.), rotate_xyz(0., 0., 90.))
    return {"Slide": _mounted(_drilled(5.), placement[:3], copy=False),
            "Stay": _drilled(-5.), "Fixed/Left": _box(-16, -13, -2, 2, -5, -1),
            "Fixed/Right": _box(13, 16, -2, 2, -5, -1), "Cap": _box(-1, 1, -1, 1, 3, 6)}


def test_world_delta_after_rotated_placement_and_reordered_repeated_parts(before):
    shifted = _mounted(_drilled(5.), matmul(translate(22., 27., 45.), rotate_xyz(0., 0., 90.))[:3])
    data = _step(before["Fixed/Right"], shifted, before["Fixed/Left"], before["Stay"])
    result = verify_service_state(before, data, removed=["Cap"], moved={"Slide": (2., -3., 5.)})
    json.dumps(result, allow_nan=False)
    assert result["readback"] and result["solid_count"] == 4
    assert result["sha256"] == hashlib.sha256(data).hexdigest()
    assert result["removed"] == ["Cap"] and result["moved"] == {"Slide": [2., -3., 5.]}
    assert result["unchanged"] == ["Stay", "Fixed/Left", "Fixed/Right"]
    assert result["bounds_mm"]["Slide"][0] == pytest.approx(_bounds(shifted)[0])
    assert {m["step_index"] for m in result["matches"].values()} == {1, 2, 3, 4}
    assert all(m["same_solid"] for m in result["matches"].values())
    assert not result["motion_authorized"] and not result["production_release"]
    assert _bounds(before["Slide"])[0] == pytest.approx([10, 18, 40])


def test_standalone_survivor_and_unchanged_snapshot(before):
    keep = "Stay"
    result = verify_service_state(before, _write_step(before[keep]), moved={},
                                  removed=[name for name in before if name != keep])
    assert result["solid_count"] == 1 and result["unchanged"] == [keep]
    data = _step(*reversed(before.values()))
    assert verify_service_state(before, data, removed=[], moved={})["unchanged"] == list(before)


@pytest.mark.parametrize("defect", ["duplicate", "missing", "extra", "same_mass_wrong_hole", "drift", "stale"])
def test_bad_reopen_rejected_even_if_count_mass_or_extents_match(before, defect):
    ordered = [before["Stay"], before["Fixed/Left"], before["Fixed/Right"]]
    if defect == "duplicate":
        ordered[2] = _box(-16, -13, -2, 2, -5, -1)
    elif defect == "missing":
        ordered.pop()
    elif defect == "extra":
        ordered.append(before["Cap"])
    elif defect == "same_mass_wrong_hole":
        ordered[0] = _drilled(5.)
        assert _bounds(ordered[0]) == _bounds(before["Stay"])
        assert _volume(ordered[0]) == pytest.approx(_volume(before["Stay"]))
    elif defect == "drift":
        ordered[1] = _mounted(ordered[1], translate(0., 0., .0005)[:3])
    elif defect == "stale":
        ordered[2] = before["Cap"]
    with pytest.raises(ValueError):
        verify_service_state(before, _step(*ordered), removed=["Slide", "Cap"], moved={})


@pytest.mark.parametrize("removed,moved", [
    (["Cap", "Cap"], {}), (["Unknown"], {}), (["Cap"], {"Cap": (0, 0, 3)}),
    ([], {"slide": (0, 0, 3)}), ([], {"Slide": (0., 0., 0.)}),
    ([], {"Slide": (0., float("nan"), 1.)}), ([], {"Slide": (0., True, 1.)}),
    ([], {"Slide": (1., 2.)}), ([], {"Slide": (0., 1.e20, 0.)}),
])
def test_invalid_registration(before, removed, moved):
    with pytest.raises(ValueError):
        verify_service_state(before, _step(*before.values()), removed=removed, moved=moved)


def test_coincident_original_cannot_be_hidden_by_removing_one_copy(before):
    original = {"a": before["Stay"], "b": _drilled(-5.)}
    with pytest.raises(ValueError, match="coincident original"):
        verify_service_state(original, _write_step(original["a"]), removed=["b"], moved={})


def test_moving_distinct_copies_to_one_position_is_ambiguous(before):
    original = {"left": before["Fixed/Left"], "right": before["Fixed/Right"]}
    data = _step(*(_box(-1.5, 1.5, -2, 2, -5, -1) for _ in range(2)))
    with pytest.raises(ValueError, match="coincident copies"):
        verify_service_state(original, data, removed=[], moved={"left": [14.5, 0, 0], "right": [-14.5, 0, 0]})


def test_bad_removed_body_and_empty_result_rejected(before):
    data = _write_step(before["Stay"])
    with pytest.raises(ValueError):
        verify_service_state({"Keep": before["Stay"], "Removed": None}, data, removed=["Removed"], moved={})
    with pytest.raises(ValueError):
        verify_service_state(before, data, removed=list(before), moved={})
