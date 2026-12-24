"""A top projection alone cannot tell a channel floor from a coaxial shoulder."""
from contextlib import closing
from copy import deepcopy
from types import SimpleNamespace as NS

import pypdfium2 as pdfium
import pytest
from test_saved_hole_dimensions import fixture

from cadmcp import pdf_delivery
from cadmcp.adapters.solidworks import hole_note_print as reader, plate_identity
from cadmcp.adapters.solidworks.compile import compile_model_drawing, compile_part
from cadmcp.adapters.solidworks.executor import OpFailed
from cadmcp.detailing import plan_part_drawing
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part


def ops(floor=True):
    spec = PartSpec.model_validate(dict(
        name="Seat", title="Seat", part_no="SEAT-01", material="AL6061", surface_treatment="none",
        parameters=dict(Thick=12.3, Depth=2.5),
        base=dict(type="extrude", profile=dict(shape="rect", width=56, height=42), thickness="Thick"),
        features=[
            dict(feature="pocket", name="Channel", face="top", depth="Depth",
                 profile=dict(shape="rect", width=56, height=24.8), width_tolerance=dict(lower=-.05, upper=.05)),
            dict(feature="hole", name="Mount", type="counterbore", size=4.5, at="Thick-Depth" if floor else None,
                 counterbore=dict(diameter=8, depth=4.5),
                 positions=[[x, 0 if floor else 17] for x in (-16, 16)]),
        ]))
    part = resolve_part(spec)
    drawing = DrawingSpec(model="Seat", sheet="A3", sections=[
        dict(kind="full", view="front", through=["Channel"]), dict(kind="full", view="left", at=[16])])
    plan = plan_part_drawing(drawing, part, frame_left_mm=25)
    return compile_part(spec, part) + compile_model_drawing(plan, "Seat.SLDPRT", part, {}, "cut")


@pytest.mark.parametrize("floor", [False, True])
def test_floor_entry_and_annular_pick_are_specific_to_channel(floor):
    steps = ops(floor)
    pilot, seat = [op.args for op in steps if op.op == "sketch_on_face" and op.args["sketch"].startswith("SK_Mount")]
    note, = [op.args for op in steps if op.op == "leader_note" and op.args["ref"] == "Mount"]
    assert [op.args["view"] for op in steps if op.op == "section_cut" and op.args["required"]] == ["front", "left"]
    export = steps[-1].args
    if not floor:
        assert pilot["plane_coord"] == seat["plane_coord"] == 12.3
        assert "exit_rim" not in note and "floor_seat" not in export["expected_hole_dimensions"]
        assert "reverse_counterbores" not in export
        return
    assert pilot["verify_entry"] and seat["verify_entry"]
    assert pilot["plane_coord"] == seat["plane_coord"] == 9.8
    assert seat["ray_from"] == pytest.approx((-12.875, 0, 10.3))
    assert note["required"] and note["exit_rim"]["center_mm"] == [16, 0, 9.8]
    assert export["reverse_counterbores"][0]["text"] == "2×Φ4.5 通 ⌴Φ8↧4.5"
    assert export["reopen_saved"] and export["required"]


def edge(x, z, diameter):
    curve = NS(IsCircle=lambda: True, CircleParams=[x / 1000, 0., z / 1000, 0, 0, -1, diameter / 2000])
    return NS(GetCurve=lambda: curve)


@pytest.mark.parametrize("fault", [None, "other_hole", "top", "inner", "extra", "exit"])
def test_reopened_plate_requires_both_shoulders_before_print(tmp_path, fault):
    export = ops()[-1].args
    setup = deepcopy(export)
    for group in setup["expected_hole_dimensions"]["groups"]:
        group.pop("axis")
    ex, dims, events = fixture(setup, tmp_path / "Seat.SLDDRW")
    expected = setup["expected_hole_dimensions"]["identity"]
    _, top, *rest = ex.model.GetViews()[0]
    top.ReferencedConfiguration = "Default"
    top.ModelToViewTransform = (.1808, .1513)
    ex.math = NS(CreatePoint=lambda p: NS(MultiplyTransform=lambda t: NS(ArrayData=[p[0]+t[0], p[1]+t[1], 0])))
    ex.views = {"top": top, **{v.Name: v for v in rest}}
    ex.out_dir, ex.has_sheet_format = tmp_path, False
    for role in expected["section_parents"]:
        view = ex.views[role]
        view.Type, view.GetBaseView = 2, lambda: top
        view.ReferencedConfiguration = ""
        view.ReferencedDocument = None
        view.GetOrientationName = top.GetOrientationName
        view.Angle = top.Angle
        label, raw = (("A", (.1468, .1513, 0, .2148, .1513, 0)) if role == "front"
                      else ("B", (.1968, .1243, 0, .1968, .1783, 0)))
        section = NS(GetView=lambda: top, GetSectionView=lambda v=view: v, GetLabel=lambda l=label: l,
                     GetPartialSection=lambda: False, GetDisplayOnlySurfaceCut=lambda: False,
                     GetReversedCutDirection=lambda l=label: l == "A", GetLineInfo=lambda r=raw: r)
        view.GetSection = lambda s=section: s
    plate_identity.record(ex, expected)
    dims.pop("Taps.pitch")
    for ref, x in (("x=12", -16), ("x=44", 16), ("y=21", -16)):
        dims["ord:top." + ref].GetAnnotation().GetAttachedEntities3 = lambda x=x: [edge(x, 9.8, 8)]
    for ref, y in (("x=0", -21), ("y=0", -21), ("y=8.6", -12.4)):
        ann = dims["ord:top." + ref].GetAnnotation()
        ann.GetAttachedEntityTypes = lambda: [3]
        ann.GetAttachedEntities3 = lambda y=y: [NS(GetPoint=lambda: (-.028, y / 1000, .0098))]
    edges = [edge(x, z, d) for x in (-16, 16) for z, d in ((9.8, 8), (5.3, 8), (5.3, 4.5), (0, 4.5))]
    if fault == "other_hole":
        edges[1:3] = [edge(-16, 3.3, d) for d in (8, 4.5)]
    if fault == "top":
        edges[4] = edge(16, 12.3, 8)
    if fault == "inner":
        edges[6] = edge(16, 5.3, 5)
    if fault == "extra":
        edges.append(edges[4])
    if fault == "exit":
        edges.pop()
    ex.model.GetViews()[0][1].ReferencedDocument.GetBodies2 = lambda *_: [NS(GetEdges=lambda: edges)]
    if fault:
        with pytest.raises(OpFailed, match="floor counterbore"):
            ex.op_export(**export)
        assert events == ["close", ("reopen", True)]
    else:
        saved = ex.op_export(**export)["inspection"]["saved_hole_dimensions"]
        assert [len(group) for group in saved["floor_seat"]] == [4, 4]
        assert len(saved["coordinates"]) == 6
        assert set(saved["section_lines"]) == {"front", "left"}


@pytest.mark.parametrize("fault", [None, "rim", "depth", "printed", "symbol", "count"])
def test_read_native_and_printed_callout(monkeypatch, tmp_path, fault):
    plans = ops()[-1].args["reverse_counterbores"]
    bindings = [dict(ref="Mount", role="top", name="N", view="View")]
    text = "2×Φ4.5 通 ⌴Φ8↧4.5"
    if fault == "depth":
        text = text.replace("↧4.5", "↧6.5")
    if fault == "count":
        text = text.replace("2×", "4×")
    ann = NS(GetName=lambda: "N", Layer="", GetLeaderCount=lambda: 1)
    note = NS(GetText=lambda: text.replace("⌴", "<HOLE-SPOT>").replace("↧", "<HOLE-DEPTH>"), GetAnnotation=lambda: ann)
    view = NS(Name="View", GetName2=lambda: "Sheet1", Angle=0., GetOrientationName=lambda: "*Front")
    drawing = NS(GetViews=lambda: [[view]], GetSheetNames=lambda: ["Sheet1"])
    ex = NS(_qi=lambda x, _: x, _k=lambda _, v: v, _native_annotation_visible=lambda _: True,
            _annotation_entity_types=lambda _: [1], readback=dict(reverse_counterbore_bindings=bindings),
            _native_annotation_targets=lambda _: [edge(16, 5.3 if fault == "rim" else 9.8, 8)], pythoncom=NS())
    monkeypatch.setattr(reader, "view_notes", lambda *_: [note])
    monkeypatch.setattr(reader, "note_line_geometry", lambda *_: dict(
        fragments=[dict(text=text, x_mm=20)], bounds_mm=[20, 60, 90, 65], height_mm=3.5))
    row, = reader.read(ex, drawing)
    path = tmp_path / "sheet.pdf"
    with closing(pdfium.PdfDocument.new()) as doc:
        doc.new_page(300, 300).close()
        doc.save(path)
    printed = text.replace("↧4.5", "↧6.5") if fault == "printed" else text
    if fault == "symbol":
        printed = printed.replace("⌴", "")
    monkeypatch.setattr(pdf_delivery, "_contained_print_text", lambda *_: [((20, 60, 80, 64), printed)])
    monkeypatch.setattr(pdf_delivery, "_printed_sheet_frame", lambda *_: (5, 5, 100, 100))
    rows = pdf_delivery.verify_hole_note_print(path, [row], review_content=True)
    if fault:
        with pytest.raises(OpFailed):
            reader.verify_reverse_counterbores(plans, bindings, rows)
    else:
        reader.verify_reverse_counterbores(plans, bindings, rows)
        assert rows[0]["planned_ref"] == "Mount"
