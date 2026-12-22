"""Printed geometry and saved CAD identities must agree before suggesting a move."""
from copy import deepcopy

import pytest

from cadmcp.balloon_layout import generated_balloon_moves, propose_balloon_moves, verify_balloon_moves


def mark(item, y, end):
    return {"sheet": "Sheet1", "view": "Left", "name": f"Note{item}", "item": item,
            "printed_item": {"status": "verified", "text": item}, "status": "clear",
            "circle_bounds_mm": [8, y - 2, 12, y + 2], "position_mm": [10, y + 2],
            "native_tip_mm": end, "radial_stroke_mm": [[12, y], end.copy()]}


def crossing():
    a, b, c = mark("4", 10, [45, 35]), mark("1", 20, [45, 15]), mark("6", 30, [45, 25])
    return {"page": 1, "frame_bounds_mm": [2, 2, 100, 60], "balloons": [a, b, c],
            "leader_conflicts": [{"kind": "crossing", "members": [a, b]},
                                 {"kind": "crossing", "members": [a, c]}]}


def test_same_row_crossing_and_circle_intrusion_can_shorten_one_leader():
    a, b = mark("1", 20, [87, 273]), mark("2", 20, [53, 269])
    for row, x in ((a, 114), (b, 124)):
        row.update(position_mm=[x, 285], circle_bounds_mm=[x-1.85, 279.86, x+3.33, 285.04])
        row["radial_stroke_mm"][0] = [x-1.7, 281.6]
    page = dict(page=1, frame_bounds_mm=[25, 5, 415, 292], balloons=[a, b],
                leader_conflicts=[dict(kind="crossing", members=[a, b]), dict(kind="enters_circle", members=[b, a])])
    assert propose_balloon_moves(page) is None
    trial = generated_balloon_moves(page)
    assert trial["layout"] == "shorten_on_rail" and trial["items"] == ["2"]
    edit, = trial["proposed_edits"]
    assert edit["position_mm"] == pytest.approx([62.26, 285]) and edit["mode"] == "move"
    retry = generated_balloon_moves(page, title_checks=[dict(page=1, bounds_mm=[25, 280, 85, 292])])
    assert retry["proposed_edits"][0]["position_mm"][0] > 90
    assert generated_balloon_moves(page, [dict(page=1, status="clear", bounds_mm=[50, 275, 115, 288])]) is None
    b["radial_stroke_mm"][1][0] += .5
    assert generated_balloon_moves(page) is None


def test_choose_minimal_moves_without_changing_input_or_reassigning_items():
    page = crossing()
    page["balloons"][1]["radial_stroke_mm"][1][0] += .04
    snapshot = deepcopy(page)
    result = propose_balloon_moves(page, [{"page": 2, "status": "unmeasured"}])
    assert page == snapshot
    assert result["status"] == "simulation_only"
    assert result["max_tip_error_mm"] == .04
    assert result["items"] == ["4", "1", "6"]
    assert result["proposed_edits"] == [
        {"op": "rebuild_bom_balloon", "mode": "move", "sheet": "Sheet1", "view": "Left",
         "name": f"Note{item}", "position_mm": [10, target]}
        for item, target in (("4", 32), ("1", 12), ("6", 22))]


@pytest.mark.parametrize("change", [
    {"native_tip_mm": None}, {"radial_stroke_mm": None}, {"native_tip_mm": [45, 36]},
    {"view": "Right"}, {"name": "Note1"}, {"status": "outside_frame"}, {"position_mm": [16, 12]},
    {"printed_item": {"status": "unmeasured"}},
])
def test_no_proposal_without_reliable_matching_evidence(change):
    page = crossing()
    page["balloons"][0].update(change)
    assert propose_balloon_moves(page) is None


def test_recheck_other_circles_and_tables_even_when_only_two_lines_cross():
    page = crossing()
    for table in ({"status": "unmeasured"}, {"status": "clear", "bounds_mm": [20, 5, 38, 40]}):
        assert propose_balloon_moves(page, [dict(table, page=1)]) is None
    blocker = mark("9", 12, [27, 4])
    blocker.update(circle_bounds_mm=[22, 10, 26, 14], position_mm=[24, 14])
    page["balloons"].append(blocker)
    assert propose_balloon_moves(page) is None


def test_adjacent_sides_require_explicit_review_and_two_confirmed_crossing_leaders():
    a = mark("8", 10, [24, 46])
    a.update(position_mm=[44, 12], circle_bounds_mm=[42, 8, 46, 12],
             radial_stroke_mm=[[43, 11.7], [24, 46]])
    b = mark("9", 31, [34, 41])
    page = dict(page=1, frame_bounds_mm=[0, 0, 100, 80], balloons=[a, b],
                leader_conflicts=[dict(kind="crossing", members=[a, b])])
    assert propose_balloon_moves(page) is None
    trial = propose_balloon_moves(page, review_corner=True)
    assert trial["layout"] == "adjacent_sides"
    assert generated_balloon_moves(page) is None
    assert [e["position_mm"] for e in trial["proposed_edits"]] == [[10, 33], [44, 12]]
    page["leader_conflicts"][0]["kind"] = "circle"
    assert propose_balloon_moves(page, review_corner=True) is None
    page["leader_conflicts"][0]["kind"] = "crossing"
    b["radial_stroke_mm"][1] = b["native_tip_mm"] = [20, 32]
    assert propose_balloon_moves(page, review_corner=True) is None


def test_two_crossings_at_a_corner_move_the_two_aligned_marks_only():
    a = mark("1", 45, [26, 22])
    b = mark("2", 45, [23, 32])
    c = mark("6", 22, [29, 30])
    for row, x in [(a, 34), (b, 44)]:
        row.update(position_mm=[x, 47], circle_bounds_mm=[x-2, 43, x+2, 47],
                   radial_stroke_mm=[[x, 43], row["native_tip_mm"].copy()])
    page = dict(page=1, frame_bounds_mm=[0, 0, 100, 80], balloons=[a, b, c],
                leader_conflicts=[dict(kind="crossing", members=[a, b]),
                                  dict(kind="crossing", members=[a, c])])
    assert propose_balloon_moves(page) is None
    trial = propose_balloon_moves(page, review_corner=True)
    assert trial["items"] == ["1", "2"]
    assert generated_balloon_moves(page) == trial
    assert [e["position_mm"] for e in trial["proposed_edits"]] == [[44, 47], [34, 47]]
    page["leader_conflicts"][1]["members"] = [b, c]
    assert propose_balloon_moves(page, review_corner=True) is None


def second_print(page):
    printed = deepcopy(page)
    del printed["leader_conflicts"]
    for row, y in zip(printed["balloons"], (30, 10, 20), strict=True):
        row.update(mark(row["item"], y, row["native_tip_mm"]))
    return printed


@pytest.mark.parametrize("change", [
    {"native_tip_mm": [45, 34]}, {"position_mm": [10, 31]}, {"item": "99"},
    {"radial_stroke_mm": None}, {"name": "Other"}, {"printed_item": {"status": "unmeasured"}},
])
def test_reject_changed_or_unconfirmed_reprint(change):
    page = crossing()
    final = second_print(page)
    edits = propose_balloon_moves(page)["proposed_edits"]
    verify_balloon_moves(page, final, edits)
    final["balloons"][0].update(change)
    with pytest.raises(ValueError):
        verify_balloon_moves(page, final, edits)


def test_generated_bom_adjusts_once_and_checks_saved_sheet(monkeypatch, tmp_path):
    from unittest.mock import Mock

    from cadmcp.adapters.solidworks import bom_balloon_repair as repair
    from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor

    page = crossing()
    final = second_print(page)
    initial = {"balloon_frame_print": page, "sha256": "first"}
    last = {"balloon_frame_print": final, "sha256": "second"}
    path = tmp_path / "new.SLDDRW"
    ex = SwExecutor.__new__(SwExecutor)
    ex.sw = Mock()
    ex.saved_path = path
    ex.readback = {}
    ex.op_close_document = Mock()
    ex.op_open_document = Mock()
    ex.export_copy = Mock(return_value=initial)
    ex.op_save_document = Mock()
    ex.sw.GetOpenDocumentByName.return_value = None
    plan = {"balloon_items": ["1", "4", "6"]}

    def build():
        return SwExecutor.op_export(ex, "pdf", reopen_saved=True, print_plan=plan, required=True)

    # No changes when exporting a document that wasn't created by this build.
    assert build()["inspection"] is initial
    ex.op_save_document.assert_not_called()
    ex._generated_balloon_sheet = path
    ex.op_open_document.reset_mock()
    ex.export_copy.side_effect = [initial, last]
    monkeypatch.setattr(repair, "preview", Mock(return_value=[
        dict(row, mode="move", tip_mm=row["native_tip_mm"]) for row in page["balloons"]]))
    monkeypatch.setattr(repair, "apply", Mock(return_value=("measured", "protected")))
    monkeypatch.setattr(repair, "verify", Mock())
    assert build()["inspection"]["sha256"] == "second"
    assert [call.kwargs["readonly"] for call in ex.op_open_document.call_args_list] == [True, False, True]
    ex.op_save_document.assert_called_once()
    repair.verify.assert_called_once_with(ex, "measured", "protected")
    assert last["verified_leader_moves"]["initial_conflicts"] == 2
    assert last["verified_leader_moves"]["items"] == ["4", "1", "6"]
    ex.export_copy.side_effect = [initial, initial]
    with pytest.raises(OpFailed, match="still conflict"):
        build()
    ex.export_copy.side_effect = [initial]
    page["balloons"][0].pop("native_tip_mm")
    ex.op_save_document.reset_mock()
    assert build()["inspection"] is initial
    ex.op_save_document.assert_not_called()
