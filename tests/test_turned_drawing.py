import inspect
from types import SimpleNamespace

import pytest

from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from cadmcp.adapters.solidworks.turned_drawing import compile_turned_review
from cadmcp.turned_layout import section_layout


def layout():
    rows = [("外圆", "X", 0, 0, 17, 16, 16), ("B1", "X", 0, 0, 6, 9.06, 9.06),
            ("B1", "X", 0, 6, 17, 10.3, 10.3)]
    loops = [[(0, s*4.53), (5.75, s*4.53), (6, s*5.15), (16.75, s*5.15)] for s in (1, -1)]
    ev = SimpleNamespace(bore_tolerances=[SimpleNamespace(bore="B1", diameter_mm=9.06, plus_minus_mm=.04)])
    return section_layout(rows, 11, loops, ev)


def test_witness_positions_and_handlers():
    section = layout()
    assert section["dimensions"][1]["pts"][0][0] == 102.5
    assert section["dimensions"][1]["plus_minus_mm"] == .04
    assert section["transverse"][0][0] == 135
    props = dict(CADMCP_SPEC_SHA256="a", CADMCP_SOURCE_SHA256="b")
    plan = dict(status="offline_replayed", operations=[{}, {}, dict(args=dict(properties=props)),
                dict(op="save_as", args=dict(name="demo", ext=".SLDPRT"))])
    sheet = dict(status="review_only", section_layout=section, spec_sha256="a", source_sha256="b")
    info = SimpleNamespace(title="test", part_no="A")
    result = compile_turned_review(plan, sheet, info, None)
    assert result["model"] == "demo.SLDPRT" and not result["executed"]
    ops = result["operations"]
    for op in ops:
        inspect.signature(getattr(SwExecutor, "op_"+op["op"])).bind(None, **op["args"])
        if op["op"] in ("section_cut", "overall_dimension", "export"):
            assert op["args"]["required"]
    lines = next(op["args"]["text"] for op in ops if op["op"] == "note").splitlines()
    assert lines[0] == "技术要求" and "禁止投产" in lines[1]
    assert ops[-3]["args"]["expected_notes"] == ops[-1]["args"]["expected_notes"] == lines
    assert ops[-1]["args"]["reopen_saved"]
    assert ops[0]["args"]["review_weight"] and ops[1]["args"]["properties"]["Weight"] == "待核"
    assert ops[-5]["op"] == "fit_gb_signatures"
    assert ops[-4]["op"] == "record_title_metadata"
    assert ops[-4]["args"]["expected"] == {"DrawnBy": "AI", "DesignedBy": "AI"}
    assert [op["op"] for op in ops[-3:]] == ["verify_turned_dimensions", "save_as", "export"]
    assert ops[1]["args"]["properties"]["DesignedBy"] == "AI"
    for change in [dict(status="withheld"), dict(spec_sha256="x"), dict(source_sha256="c")]:
        assert not compile_turned_review(plan, sheet | change, info, None)["operations"]


def test_no_witness_no_plan():
    with pytest.raises(ValueError, match="witness"):
        section_layout([("外圆", "X", 0, 0, 17, 16, 16), ("B1", "X", 0, 0, 6, 9.06, 9.06)],
                       5, [], None)


@pytest.mark.parametrize("change", [dict(associative=False), dict(nominal=False),
    dict(plus_minus_mm=.05), dict(value_mm=9.07), dict(projected_diameter=False)])
def test_required_readback_failure_stops_before_save(tmp_path, change):
    from cadmcp.adapters.native import NativeOp

    ex = object.__new__(SwExecutor)
    ex.log = []
    ex.views = {"front": object()}
    target = layout()["dimensions"][1]
    row = dict(associative=True, nominal=True, plus_minus_mm=.04, kind="diameter",
               value_mm=9.06, projected_diameter=True)
    ex._native_view_dimensions = lambda view: [row]
    assert ex.op_verify_turned_dimensions([target]) == {"verified": 1}
    row.update(change)
    saved = []
    ex.op_save_as = lambda **kwargs: saved.append(kwargs)
    result = ex.run([NativeOp("verify_turned_dimensions", dict(targets=[target])),
                     NativeOp("save_as", dict(name="probe", ext=".SLDDRW"))], tmp_path, "probe")
    assert result["status"] == "errors" and not saved
    assert "turned dimension" in ex.log[-1]["error"]


def test_reference_and_outline_guard(tmp_path):
    ex = object.__new__(SwExecutor)
    ex.saved_path = tmp_path/"part.SLDPRT"
    ex.out_dir = tmp_path
    ex.saved_path.touch()
    with pytest.raises(OpFailed, match="just-saved"):
        ex.op_model_view("top", "*Front", "other.SLDPRT", [10, 10], 1, 0, "", from_saved_part=True)
    ex.op_rebuild_drawing_views = lambda: None
    view = SimpleNamespace(ScaleDecimal=5, GetOutline=lambda: (.090, .074, .160, .134),
                           ReferencedDocument=SimpleNamespace(GetPathName=lambda: str(ex.saved_path)))
    ex.views = {"top": view}
    assert ex.op_verify_turned_views("part.SLDPRT", dict(top=[125, 104]), 5)
    with pytest.raises(OpFailed, match="outline"):
        ex.op_verify_turned_views("part.SLDPRT", dict(top=[124, 104]), 5)
    view.ReferencedDocument.GetPathName = lambda: "wrong.SLDPRT"
    with pytest.raises(OpFailed, match="reference"):
        ex.op_verify_turned_views("part.SLDPRT", dict(top=[125, 104]), 5)


@pytest.mark.parametrize("actual", ["", "技术要求\n允许投产", "技术要求\r\n禁止投产"])
def test_review_note_must_survive_rebuild_before_save(tmp_path, actual):
    from cadmcp.adapters.native import NativeOp

    ex = object.__new__(SwExecutor)
    ex.log, ex.readback, ex.views = [], {}, {"front": object()}
    ex.drawing_technical_notes = lambda: [dict(page=1, text=actual)] if actual else []
    ex._native_view_dimensions = lambda view: []
    saved = []
    ex.op_save_as = lambda **args: saved.append(args)
    result = ex.run([NativeOp("verify_turned_dimensions", dict(targets=[], expected_notes=["技术要求", "禁止投产"])),
                     NativeOp("save_as", dict(name="review", ext=".SLDDRW"))], tmp_path, "review")
    assert bool(saved) == ("禁止投产" in actual)
    assert (result["status"] == "errors") == (not saved)


def spacer_geometry():
    from cadmcp.turned_sheet import feature_rows

    outer = [(-2.75, 14.5), (-2.25, 15), (2.25, 15), (2.75, 14.5)]
    bore = [(-2.75, 13.05), (-2.25, 12.55), (2.25, 12.55), (2.75, 13.05)]
    rows = list(feature_rows(dict(outer=outer, flats=[], bores=[(0, 0, bore)])))
    loops = [[(x, sign*r) for x, r in outer+bore[::-1]] for sign in (1, -1)]
    return rows, loops


def test_short_spacer_has_two_independent_diameter_picks():
    from cadmcp.turned_sheet import chamfered_spacer

    rows, loops = spacer_geometry()
    spacer = chamfered_spacer(rows)
    assert spacer["end_land_width_mm"] == 1.45
    assert spacer["chamfer_mm"] == .5
    layout = section_layout(rows, 0, loops, None)
    assert layout["scale"] == 2.5
    length, bore, outer = layout["dimensions"]
    assert [t["value"] for t in (length, bore, outer)] == [5.5, 25.1, 30]
    assert outer["pts"] == [[125, 178.5], [125, 253.5]]
    assert bore["pos"][0] < 125 < outer["pos"][0]
    assert outer["prefix"] == bore["prefix"] == "<MOD-DIAM>"


@pytest.mark.parametrize("row,col,value", [(0, 5, 29.2), (5, 6, 26), (4, 2, .1), (3, 3, -2.7), (2, 3, 2)])
def test_spacer_must_have_matching_coaxial_chamfers(row, col, value):
    from cadmcp.turned_sheet import chamfered_spacer

    rows, loops = spacer_geometry()
    rows[row] = (*rows[row][:col], value, *rows[row][col+1:])
    assert chamfered_spacer(rows) is None
    with pytest.raises(ValueError, match="review_view_scale"):
        section_layout(rows, 0, loops, None)


def locator_geometry(reverse=False):
    from cadmcp.turned_sheet import feature_rows

    outer = [(-2, 34.5), (-1.5, 35), (1.5, 35), (2, 34.5), (2, 23.5), (4.5, 23.5), (5, 23)]
    bore = [(-2, 15.5), (-1.5, 15), (4.5, 15), (5, 15.5)]
    if reverse:
        outer, bore = [[(-x, r) for x, r in reversed(points)] for points in (outer, bore)]
    rows = list(feature_rows(dict(outer=outer, flats=[], bores=[(0, 0, bore)])))
    loops = [[(x, sign*r) for x, r in outer+bore[::-1]] for sign in (1, -1)]
    return rows, loops


@pytest.mark.parametrize("reverse", [False, True])
def test_short_flanged_locator_both_directions(reverse):
    from cadmcp.turned_sheet import flanged_locator

    rows, loops = locator_geometry(reverse)
    ring = flanged_locator(rows)
    assert ring["flange_side"] == ("high_x" if reverse else "low_x")
    assert ring["shoulder_width_mm"] == 11 and ring["neck_end_width_mm"] == 7.5
    assert ring["chamfer_mm"] == .5 and "5 ×" in ring["note"]
    plan = section_layout(rows, 0, loops, None)
    assert plan["scale"] == 1
    dims = plan["dimensions"]
    assert [t["value"] for t in dims] == [7, 30, 70, 47, 4]
    assert len({t["pos"][0] for t in dims if t.get("prefix")}) == 3
    assert dims[0]["pos"][1] == plan["front"][1]+35+8
    assert dims[0]["pos"][0] > 128.5 and dims[-1]["pos"][0] < 121.5
    a, b = dims[-1]["pts"]
    assert abs(a[0]-b[0]) == 4
    assert b[0] == (124.5 if reverse else 125.5)


@pytest.mark.parametrize("index,col,value", [(0, 5, 68), (2, 3, 1.6), (3, 3, 2.1),
                                               (4, 6, 46.1), (5, 2, .1), (7, 6, 32)])
def test_locator_cannot_merge_unequal_edges(index, col, value):
    from cadmcp.turned_sheet import flanged_locator

    rows, loops = locator_geometry()
    rows[index] = (*rows[index][:col], value, *rows[index][col+1:])
    assert flanged_locator(rows) is None
    with pytest.raises(ValueError, match="review_view_scale"):
        section_layout(rows, 0, loops, None)


def test_missing_real_shoulder_withholds_locator_dimensions():
    rows, loops = locator_geometry()
    loops[1].pop(3)
    with pytest.raises(ValueError, match="missing_locator_shoulder"):
        section_layout(rows, 0, loops, None)
