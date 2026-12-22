"""A top blind slot opens at +Y. Its two coincident arcs are not interchangeable."""
from contextlib import closing
from copy import deepcopy
from types import SimpleNamespace as NS

import pypdfium2 as pdfium
import pytest

from cadmcp import pdf_delivery
from cadmcp.adapters.solidworks import hole_note_print as reader
from cadmcp.adapters.solidworks.compile import compile_model_drawing, compile_part
from cadmcp.adapters.solidworks.executor import OpFailed
from cadmcp.adapters.solidworks.plate import control_datum
from cadmcp.detailing import plan_part_drawing
from cadmcp.errors import CadError
from cadmcp.gateway.service import CadService
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part


def plate(*, holes=True, depth=2, x=0, y=18.75, angle=90):
    features = [dict(feature="pocket", name="Relief", face="top", depth=depth,
                     profile=dict(shape="slot", length=22.5, width=12, center=[x, y], angle=angle))]
    if holes:
        features.append(dict(feature="hole", name="Mount", type="simple", size=4.5,
                             positions=[[-16, -8], [16, -8]]))
    spec = PartSpec.model_validate(dict(
        name="Plate", title="平板", part_no="TEST-01", material="Q235", features=features,
        base=dict(type="extrude", profile=dict(shape="rect", width=64, height=46), thickness=15)))
    part = resolve_part(spec)
    plan = plan_part_drawing(DrawingSpec(model="Plate", sheet="A3").for_ai(), part)
    return spec, part, plan


def compile_plate(part, plan):
    return compile_model_drawing(plan, "Plate.SLDPRT", part, {}, "cut")


@pytest.mark.parametrize("holes,x,angle", [(True, 0, 90), (False, 3, -90)])
def test_finished_not_tool_dimensions(holes, x, angle):
    spec, part, plan = plate(holes=holes, x=x, angle=angle)
    sketch, = (o.args for o in compile_part(spec, part, "", "cut") if o.op == "sketch_slot")
    assert sketch["center"] == (x, 18.75) and sketch["length"] == 22.5
    assert control_datum(part, "cut") is None
    ops = compile_plate(part, plan)
    export = ops[-1].args
    assert export["reopen_saved"] and export["required"]
    note, = export["reverse_counterbores"]
    assert note["text"] == "开口槽 宽12 圆心距开口9.5 深2"
    assert note["rim"] == dict(center_mm=[x, 13.5, 15], diameter_mm=12, axis=[0, 0, 1])
    assert note["open_slot_depth_mm"] == 2
    leader, = (o.args for o in ops if o.op == "leader_note" and o.args["ref"] == "Relief")
    assert leader["exit_rim"] == note["rim"] and leader["required"] and leader["at_model"] == (x, 7.5)
    recipe = export["expected_hole_dimensions"]
    identity, = (o.args["expected"] for o in ops if o.op == "verify_plate_identity")
    assert identity == recipe["identity"] and identity["require_title"] and identity["part_no"] == spec.part_no
    if holes:
        assert recipe["through"]["Mount"]["centers"] == [[-16, -8], [16, -8]]
        assert [g["origin_mm"] for g in recipe["groups"]] == [-32, -23]
    assert CadService._slot_targets(plan, {"Plate": NS(resolved=part)}) == [note]


@pytest.mark.parametrize("changes", [dict(depth="through"), dict(y=0), dict(y=0, angle=0)])
def test_other_pockets_unchanged(changes):
    _, part, plan = plate(holes=False, **changes)
    assert not CadService._slot_targets(plan, {"Plate": NS(resolved=part)})
    assert not compile_plate(part, plan)[-1].args.get("reverse_counterbores")


@pytest.mark.parametrize("fault", ["missing", "wrong_length", "wrong_end"])
def test_reject_changed_plan(fault):
    _, part, plan = plate()
    dim = next(d for d in plan.dims if d.ref == "Relief")
    if fault == "missing":
        plan.dims.remove(dim)
    elif fault == "wrong_length":
        dim.text = dim.text.replace("9.5", "10.5")
    else:
        dim.at = (0, 24)
    with pytest.raises(CadError):
        compile_plate(part, plan)


def _read(monkeypatch, text, leader_z=15, floor=13):
    def edge(z):
        curve = NS(IsCircle=lambda: True, CircleParams=[0, .0135, z / 1000, 0, 0, -1, .006])
        return NS(GetCurve=lambda: curve)

    body = NS(GetEdges=lambda: [edge(15), edge(floor)])
    annotation = NS(GetName=lambda: "N", Layer="", GetLeaderCount=lambda: 1)
    note = NS(GetText=lambda: text, GetAnnotation=lambda: annotation)
    view = NS(Name="View", GetName2=lambda: "Sheet1", Angle=0., GetOrientationName=lambda: "*Front",
              ReferencedDocument=NS(GetBodies2=lambda *_: [body]))
    drawing = NS(GetViews=lambda: [[view]], GetSheetNames=lambda: ["Sheet1"])
    ex = NS(_qi=lambda x, _: x, _k=lambda _, v: v, _native_annotation_visible=lambda _: True,
            _annotation_entity_types=lambda _: [1], _native_annotation_targets=lambda _: [edge(leader_z)],
            pythoncom=NS())
    monkeypatch.setattr(reader, "view_notes", lambda *_: [note])
    monkeypatch.setattr(reader, "note_line_geometry", lambda *_: dict(
        fragments=[dict(text=text, x_mm=20)], bounds_mm=[20, 60, 90, 65], height_mm=3.5))
    row, = reader.read(ex, drawing)
    return row


@pytest.mark.parametrize("fault", [None, "bottom", "depth", "width", "pdf", "display", "hidden", "copy", "stale"])
def test_native_and_reprint(monkeypatch, tmp_path, fault):
    _, part, plan = plate()
    targets = CadService._slot_targets(plan, {"Plate": NS(resolved=part)})
    text = targets[0]["text"]
    if fault == "width":
        text = text.replace("宽12", "宽11")
    if fault == "stale":
        text = text.replace("9.5", "10.5")
    row = _read(monkeypatch, text, 13 if fault == "bottom" else 15, 12 if fault == "depth" else 13)
    if fault == "display":
        row["fragments"][0]["text"] += "0"
    path = tmp_path / "sheet.pdf"
    with closing(pdfium.PdfDocument.new()) as doc:
        doc.new_page(300, 300).close()
        doc.save(path)
    # Emulate CJK extraction at the saved note only. A correct note elsewhere is irrelevant.
    printed = text.replace("深2", "深3") if fault == "pdf" else text
    runs = [((20, 60, 80, 64), printed), ((20, 80, 80, 84), text)]
    monkeypatch.setattr(pdf_delivery, "_contained_print_text",
                        lambda _, b: [r for r in runs if b[1] <= r[0][1] <= b[3]])
    monkeypatch.setattr(pdf_delivery, "_printed_sheet_frame", lambda *_: (5, 5, 100, 100))
    rows = pdf_delivery.verify_hole_note_print(path, [row], review_content=True)
    if fault == "hidden":
        rows.clear()
    if fault == "copy":
        rows.append(dict(deepcopy(rows[0]), name="N2"))
    proof = dict(hole_note_print_checks=rows)
    bindings = [dict(ref="Relief", role="top", view="View", name="N")]
    if fault:
        with pytest.raises(OpFailed):
            reader.verify_reverse_counterbores(targets, bindings, rows)
        with pytest.raises(CadError):
            CadService._verify_slot_print("plate", targets, proof)
    else:
        reader.verify_reverse_counterbores(targets, bindings, rows)
        rows[0].update(name="Renamed", view="Other")
        CadService._verify_slot_print("plate", targets, proof)
        assert proof["saved_slot_notes"] == targets and rows[0]["open_slot_depth_mm"] == pytest.approx(2)


@pytest.mark.parametrize("staged", [True, False])
def test_project_reprint_preserves_previous_pdf_on_missing_leader(tmp_path, monkeypatch, staged):
    _, part, plan = plate()
    session = NS(id="trial")
    service = CadService(None)
    models = {"Plate": NS(resolved=part)}
    service.models[session.id] = {} if staged else models
    drawing = NS(name="Trial", file=tmp_path / "Trial.SLDDRW", resolved=plan)
    pdf = tmp_path / "Trial.pdf"
    pdf.write_bytes(b"verified previous print")

    def export(source, staged_pdf, preload, references):
        staged_pdf.write_bytes(b"%PDF-1.4\n")
        return staged_pdf, {}

    monkeypatch.setattr(service, "_verify_working_native_inputs", lambda *a, **kw: None)
    monkeypatch.setattr(service, "_inspect_pdf", lambda *a, **kw: {})
    monkeypatch.setattr(service, "_inspect_drawing_print_details", lambda *a, **kw: {})
    adapter = NS(cad="solidworks", export_working_pdf=export)
    with pytest.raises(CadError, match="cannot verify slot notes"):
        service._verify_project_drawing_pdf(session, adapter, drawing, NS(references={}), set(),
                                            models=models if staged else None, review_content=True)
    assert pdf.read_bytes() == b"verified previous print"
