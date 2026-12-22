"""A V-bottom slot leaves a ridge between two half-cones."""
import math

import pytest

from cadmcp.adapters.solidworks.compile import compile_drawing, compile_part
from cadmcp.adapters.solidworks.hole_note_print import _HOLE_START
from cadmcp.detailing import plan_part_drawing
from cadmcp.errors import CadError
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.rules import check_part


def _part(**changes):
    slot = dict(feature="hole", name="Slot", type="slot", size=5, depth=9, face="bottom",
                positions=[[0, 14]], slot_length=2, slot_angle=90, drill_point_angle=118)
    return PartSpec.model_validate(dict(
        name="Test", part_no="Test", title="定位块", material="AL6061", surface_treatment="无",
        base=dict(type="extrude", profile=dict(shape="rect", width=80, height=46), thickness=20),
        features=[{**slot, **changes}]))


@pytest.mark.parametrize("face,z", [("bottom", 9), ("top", 11)])
def test_pointed_slot_depth_volume_and_native_caps(face, z):
    spec = _part(face=face, positions=[[-18, 12], [18, -12]])
    p = resolve_part(spec)
    tip = 2.5 / math.tan(math.radians(59))
    removed = (10 + 6.25 * math.pi) * 9 + tip * (5 + 6.25 * math.pi / 3)
    assert p.volume_mm3 == pytest.approx(80 * 46 * 20 - 2 * removed, abs=1e-7)
    hole, = p.holes
    assert hole.drill_point_depth == pytest.approx(tip)
    assert hole.callout == "2×腰型孔 宽5 中心距2 V底118° ↧9"
    assert _HOLE_START.match(hole.callout)
    op, = (o for o in compile_part(spec, p) if o.op == "slot_points")
    assert op.args["pairs"] == [[[-18, 11, z], [-18, 13, z]], [[18, -13, z], [18, -11, z]]]
    assert op.args["length"] == pytest.approx(tip)
    with pytest.raises(CadError, match="cut-based"):
        compile_part(spec, p, holes_via="wizard")


def test_flat_floor_unchanged_and_diagonal_tip_not_silently_flattened():
    spec = _part(drill_point_angle=None, slot_angle=30)
    p = resolve_part(spec)
    assert not any(o.op == "slot_points" for o in compile_part(spec, p))
    assert p.volume_mm3 == pytest.approx(80 * 46 * 20 - (10 + 6.25 * math.pi) * 9, abs=1e-7)
    spec = _part(slot_angle=30)
    with pytest.raises(CadError, match="axis-aligned"):
        compile_part(spec, resolve_part(spec))


def test_slot_tip_must_stay_inside_stock():
    with pytest.raises(ValueError, match="blind slot"):
        _part(depth="through")
    with pytest.raises(ValueError, match="breakthrough"):
        _part(drill_point_breakthrough=True)
    with pytest.raises(CadError, match="stay inside"):
        resolve_part(_part(depth=19))
    assert any(f["rule"] == "R004" for f in check_part(resolve_part(_part(depth=18.2))))


def test_longitudinal_slot_section_and_ordinate_use_different_slot_references():
    part = resolve_part(_part())
    drawing = DrawingSpec.model_validate(dict(
        model="Test", sheet="A2", scale=2,
        views=[{"type": name} for name in ("front", "top", "bottom", "left", "iso")],
        sections=[{"kind": "full", "view": "left", "through": ["Slot"]}]))
    plan = plan_part_drawing(drawing, part, frame_left_mm=25.)
    cut, = plan.sections
    assert cut.pointed_slot_cut and cut.center
    wall, = cut.geometry["edges"]
    assert [q[1] for q in wall] == [10.5, 10.5, 13, 15, 17.5, 17.5]
    assert [q[2] for q in wall] == pytest.approx([0, 9, 10.50215155, 10.50215155, 9, 0])
    ops = compile_drawing(plan, "Test.SLDPRT")
    width, = (o.args for o in ops if o.op == "overall_dimension" and o.args["ref"] == "overall_x")
    front = next(v for v in plan.views if v.type == "front")
    assert width["pos"][1] == pytest.approx(front.origin_on_sheet[1] - front.size_mm[1] / 2 - 16)
    target, = (t for op in ops if op.op == "ordinate_dimensions"
               for t in op.args["targets"] if t.get("slot_rim"))
    assert target["value_mm"] == 37 and target["arc"]
    assert math.dist(target["slot_center"], target["point"]) == pytest.approx(7)
    note, = (op.args for op in ops if op.op == "leader_note" and op.args["ref"] == "Slot")
    view = next(v for v in plan.views if v.type == "bottom")
    assert note["text_pos"][1] > view.origin_on_sheet[1] + view.size_mm[1] / 2 + 6


@pytest.mark.parametrize("ridge", [True, False])
def test_pdf_requires_full_ridge_between_the_two_slopes(tmp_path, ridge):
    import pypdfium2 as pdfium
    import pypdfium2.raw as raw
    from cadmcp.pdf_delivery import MM_PER_POINT, inspect_side_hole_section_print

    part = resolve_part(_part())
    drawing = DrawingSpec.model_validate(dict(
        model="Test", sheet="A2", scale=2,
        views=[{"type": name} for name in ("front", "top", "bottom", "left", "iso")],
        sections=[{"kind": "full", "view": "left", "through": ["Slot"]}]))
    cut, = plan_part_drawing(drawing, part, frame_left_mm=25.).sections
    path = tmp_path / "section.pdf"
    cx, cy = cut.center
    pts = [(cx + x, cy + y) for x, y in [
        (-21, -20), (-21, -2), (-26, 1.0043031), (-30, 1.0043031), (-35, -2), (-35, -20)]]
    with pdfium.PdfDocument.new() as doc:
        page = doc.new_page(width=594 / MM_PER_POINT, height=420 / MM_PER_POINT)
        for i, ((x, y), (u, v)) in enumerate(zip(pts, pts[1:])):
            if i == 2 and not ridge:
                continue
            line = raw.FPDFPageObj_CreateNewPath(x / MM_PER_POINT, y / MM_PER_POINT)
            assert raw.FPDFPath_LineTo(line, u / MM_PER_POINT, v / MM_PER_POINT)
            assert raw.FPDFPath_SetDrawMode(line, raw.FPDF_FILLMODE_NONE, True)
            raw.FPDFPage_InsertObject(page.raw, line)
        page.gen_content()
        doc.save(path)
    if ridge:
        check, = inspect_side_hole_section_print(path, cut, 2)
        assert check["segments"] == 5
    else:
        with pytest.raises(ValueError, match="missing printed segment"):
            inspect_side_hole_section_print(path, cut, 2)
