import copy

import pytest

from cadmcp.balloon_clearance import Dimension, dimension_lines, plan_clearance
from cadmcp.errors import CadError
from cadmcp.gateway.balloon_clearance import _verify


def strokes(rounded=False):
    lines = [((30, 20), (30, 90)), ((28, 20), (45, 20)), ((28, 90), (45, 90)), ((40, 20), (40, 90))]
    for y, sign in [(20, 1), (90, -1)]:
        a, b = (30.5, y+4*sign), (29.5, y+4*sign)
        lines.extend([((30, y), a), ((30, y), b)])
        mid = (30, y+3.8*sign)
        lines.extend([(a, mid), (mid, b)] if rounded else [(a, b)])
    return lines


@pytest.mark.parametrize("rounded", [False, True])
def test_paired_arrows_need_closed_heads_and_matching_extensions(rounded):
    lines = strokes(rounded)
    assert dimension_lines(lines) == [Dimension(0, 30, 20, 90, 1, 40)]
    assert dimension_lines([(a[::-1], b[::-1]) for a, b in lines]) == [Dimension(1, 30, 20, 90, 1, 40)]
    assert not dimension_lines(lines[:-1])
    assert not dimension_lines(lines[:2]+lines[3:])
    lines[1] = ((18, 20), (32, 20))
    assert not dimension_lines(lines)


def sheet():
    mark = dict(item="1", sheet="Sheet1", view="V", name="N1", status="clear",
                printed_item={"status": "verified", "text": "1"}, circle_bounds_mm=[22, 48, 26, 52],
                position_mm=[24, 52], native_tip_mm=[52, 60], radial_stroke_mm=[[25.9, 50.68], [52, 60]])
    return dict(page=1, frame_bounds_mm=[0, 0, 110, 110], balloons=[mark])


def plan(page, lines=None, blank=True, tables=(), clearance=1.5):
    return plan_clearance(page, dimension_lines(strokes() if lines is None else lines), tables,
                          clearance, lambda pt, margin: blank)


def test_move_preserves_native_offset_and_does_not_touch_the_drawing():
    page = sheet()
    result = plan(page)
    assert result["status"] == "simulation_only" and page == sheet()
    assert result["issues"][0]["leader_intersects"]
    assert result["proposed_edits"] == [dict(op="rebuild_bom_balloon", sheet="Sheet1", view="V",
                                             name="N1", mode="move", position_mm=[35, 62])]
    assert not result["production_release"] and not result["automatic_edit"]
    assert plan(page, [])["reason"] == "no_supported_dimension"
    assert plan(page, blank=False)["reason"] == "no_clear_row"
    assert plan(page, tables=[[32, 0, 39, 110]])["reason"] == "no_clear_row"
    assert plan(page, clearance=3)["reason"] == "no_clear_row"


def test_narrow_plate_end_precedes_long_parallel_stroke():
    page = sheet()
    mark, = page["balloons"]
    mark.update(native_tip_mm=[40, 60], radial_stroke_mm=[[25.7, 51.06], [40, 60]])
    dims = [Dimension(0, 30, 20, 61, 1, 65)]
    # The gap ends at the attachment, not the far parallel stroke.
    result = plan_clearance(page, dims, [], 1., lambda pt, margin: pt[0] > 35)
    move, = result["proposed_edits"]
    x, y = move["position_mm"]
    assert 35 < x < 37 and 20 < y-2 < 61 and result["status"] == "simulation_only"
    assert plan_clearance(page, dims, [], 1., lambda *args: False)["reason"] == "no_clear_row"
    assert plan_clearance(page, dims, [], 4., lambda *args: True)["reason"] == "no_clear_row"
    assert plan_clearance(page, dims, [[33, 0, 40, 90]], 1., lambda *args: True)["reason"] == "no_clear_row"


def test_balloon_rebuild_ignores_only_floating_point_noise():
    from cadmcp.adapters.solidworks.plate_drawing import _balloon_dimension_state

    def state(span, y, associative=True):
        fields = dict(value_mm=span, associative=associative, kind="linear")
        return _balloon_dimension_state(fields, [0., y, 0.])

    original = state(41.73205080756888, .26457)
    assert original == state(41.73205080756875, .26457000000000013)
    assert original != state(41.7320508, .26457)
    assert original != state(41.73205080756888, .26457000001)
    assert original != state(41.73205080756888, .26457, False)
    assert _balloon_dimension_state(None, None) == (None, None)


def test_strip_move_keeps_arrow_clear_of_the_number():
    import math

    page = sheet()
    page["balloons"][0].update(circle_bounds_mm=[33, 48, 37, 52], position_mm=[35, 52],
                              native_tip_mm=[40, 50], radial_stroke_mm=[[37, 50], [40, 50]])
    result = plan(page)
    assert not result["issues"] and result["short_leaders"][0]["length_mm"] == 3
    assert result["status"] == "simulation_only" and not result["automatic_edit"]
    edit, = result["proposed_edits"]
    x, y = edit["position_mm"]
    assert math.dist((x, y-2), (40, 50))-2 > 5
    assert plan(page, blank=False)["reason"] == "no_clear_row"


def test_generated_sheet_moves_only_a_single_measured_dimension_crossing(monkeypatch):
    from cadmcp.adapters.solidworks import bom_balloon_repair as repair

    page = sheet()
    first = dict(balloon_frame_print=page, bom_print_checks=[dict(bounds_mm=[0, 0, 10, 10])])
    result = plan(page)
    monkeypatch.setattr(repair, "_scan_dimensions", lambda *_: copy.deepcopy(result))
    assert repair._single_crossing(None, first)["items"] == ["1"]
    page["leader_conflicts"] = [{"members": page["balloons"]}]
    assert repair._single_crossing(None, first) is None
    del page["leader_conflicts"]
    result["issues"][0]["leader_intersects"] = False
    assert repair._single_crossing(None, first) is None
    result["issues"][0]["leader_intersects"] = True
    result["issues"] *= 2
    assert repair._single_crossing(None, first) is None


@pytest.mark.parametrize("change", [dict(printed_item={"status": "verified", "text": "2"}),
                                    dict(native_tip_mm=[51, 60]), dict(radial_stroke_mm=None),
                                    dict(position_mm=[float("nan"), 1])])
def test_reject_incomplete_or_wrong_identity(change):
    page = sheet()
    page["balloons"][0].update(change)
    with pytest.raises(ValueError):
        plan(page)


def test_multiple_views_or_invalid_input():
    page = sheet()
    page["balloons"].append(dict(page["balloons"][0], view="V2"))
    assert plan(page)["reason"] == "split_by_view_or_review_manually"
    page["balloons"][1]["view"] = "V"
    with pytest.raises(ValueError):
        plan(page)
    with pytest.raises(ValueError):
        plan(sheet(), clearance=float("nan"))


def evidence():
    page = sheet()
    result = plan(page)
    edits = result["proposed_edits"]
    final = copy.deepcopy(page)
    final["balloons"][0].update(position_mm=[35, 62], circle_bounds_mm=[33, 58, 37, 62],
                                radial_stroke_mm=[[37, 60], [52, 60]])
    clean = plan(final)
    assert clean["status"] == "no_detected_conflict"
    native = dict(native_sha256={"A.SLDPRT": "hash"}, native_bom=dict(
        balloons=[dict(view="V", item="1", occurrences=["A-1"])]))
    record = dict(native=native, pdf=dict(loaded_native_references={}))
    bom = [dict(item=1, file="A.SLDPRT")]
    row = dict(edits[0], configuration="default", item="1", reference="A.SLDPRT",
               saved_tip_mm=[52, 60], instance="A-1")
    saved = dict(sha256="end", bom_balloon_repairs=[row], reference_sha256={"A.SLDPRT": "hash"})
    edit = dict(file="A.SLDDRW", edits=edits, saved_edit_verification=saved)
    before = (dict(result, drawing="A.SLDDRW", drawing_sha256="start"), record, page, dict(change_id="a"), bom)
    after = (dict(clean, drawing="A.SLDDRW", drawing_sha256="end"), record, final, dict(change_id="a", edits=[edit]), bom)
    return before, copy.deepcopy(after)


def test_replay_measures_reprint_and_rejects_wrong_attachment_or_changed_bom():
    before, after = evidence()
    result = _verify(before, after)
    assert result["status"] == "moves_verified" and result["measured"] == [dict(item="1", clearance_mm=3)]
    after[3]["edits"][0]["saved_edit_verification"]["bom_balloon_repairs"][0]["instance"] = "A-2"
    with pytest.raises(CadError):
        _verify(before, after)
    before, after = evidence()
    after[4][0]["item"] = 2
    with pytest.raises(CadError):
        _verify(before, after)
    before, after = evidence()
    after[2]["balloons"][0]["circle_bounds_mm"][2] = 39
    with pytest.raises(CadError):
        _verify(before, after)


@pytest.mark.parametrize("field", ["technical_note_print_checks", "title_metadata_print_checks"])
def test_moving_balloons_cannot_change_instructions_or_title(field):
    before, after = evidence()
    before[1]["pdf"][field] = [dict(status="verified", text="item 11")]
    after[1]["pdf"][field] = [dict(status="verified", text="item 1")]
    with pytest.raises(CadError):
        _verify(before, after)
