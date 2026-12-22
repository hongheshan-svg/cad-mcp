"""Generated print checks independent of the placeholder COM backend."""
from pathlib import Path
from types import SimpleNamespace

import pytest
from fake_pdf import draw_bom_pdf, drawing_pdf_views
from test_core import plate

from cadmcp.adapters.solidworks import executor
from cadmcp.adapters.solidworks.compile import compile_model_drawing
from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from cadmcp.detailing import check_drawing, plan_part_drawing
from cadmcp.ir import DrawingSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.pdf_delivery import design_signature_evidence, verify_title_metadata_print


def plain():
    part = resolve_part(plate())
    spec = DrawingSpec(model="P", sheet="A3", views=[{"type": "front"}, {"type": "top"}]).for_ai()
    plan = plan_part_drawing(spec, part)
    plan.name = "P_DRW"
    return plan, compile_model_drawing(plan, Path("P.SLDPRT"), part, {}, "cut")


def test_plain_drawing_reopens_and_inspects_every_view(tmp_path):
    plan, ops = plain()
    assert [op.op for op in ops[-2:]] == ["save_as", "export"]
    export = ops[-1].args
    assert export["required"] is export["reopen_saved"] is True and export["format"] == "pdf"
    proof = export["print_plan"]
    assert proof["designer"] == "AI" and not proof["expects_bom"]
    assert [v["type"] for v in proof["views"]] == [v.type for v in plan.views]
    pdf = tmp_path / "P_DRW.pdf"
    ex = SimpleNamespace(readback={})
    pdf.write_bytes(drawing_pdf_views(plan.sheet_size, proof["views"]))
    report = SwExecutor._inspect_print_output(ex, pdf, pdf, proof)
    assert len(report["printed_views"]) == 2
    pdf.write_bytes(drawing_pdf_views(plan.sheet_size, proof["views"], omit="top"))
    with pytest.raises(OpFailed, match="top"):
        SwExecutor._inspect_print_output(ex, pdf, pdf, proof)


def test_changed_during_print_inspection(tmp_path, monkeypatch):
    plan, ops = plain()
    proof = ops[-1].args["print_plan"]
    pdf = tmp_path / "sheet.pdf"
    pdf.write_bytes(drawing_pdf_views(plan.sheet_size, proof["views"]))
    inspect = executor.inspect_drawing_pdf

    def exchange(path, *args, **kwargs):
        inspection = inspect(path, *args, **kwargs)
        path.write_bytes(b"%PDF-1.4\nchanged")
        return inspection

    monkeypatch.setattr(executor, "inspect_drawing_pdf", exchange)
    with pytest.raises(OpFailed, match="changed during drawing"):
        SwExecutor._inspect_print_output(SimpleNamespace(readback={}), pdf, pdf, proof)


@pytest.mark.parametrize("caption,ok", [("Design", True), ("Drawn", False), ("Check", False), ("", False)])
def test_generated_print_needs_design_role(tmp_path, caption, ok):
    plan, _ = plain()
    path = tmp_path / "sample.pdf"
    box = [230, 10, 250, 17]
    draw_bom_pdf(path, table_cells=(((210, 10, 230, 17), caption), (box, "AI")))
    cell = dict(sheet="Sheet", page=1, name="N", property="DrawnBy",
                link='$PRP:"DrawnBy"', bounds_mm=box, native_value="AI", text="AI")
    checks = verify_title_metadata_print(path, [cell], require_ai=True)
    signature = design_signature_evidence(path, checks)
    assert (signature["status"] == "verified") == ok
    problems = check_drawing(plan, dict(design_signature=signature))
    assert any(i["rule"] == "D031" and i["severity"] == "error" for i in problems) != ok
    assert design_signature_evidence(path, [])["status"] == "missing"
    assert design_signature_evidence(path, [dict(checks[0], link="AI")])["status"] == "mismatch"
    assert design_signature_evidence(path, checks * 2)["status"] != "verified"


def test_stock_check_only_for_relevant_drawings():
    plan, _ = plain()
    plan.notes = ["用不锈钢圆棒拼焊成形"]
    assert not [r for r in check_drawing(plan) if r["rule"] == "D030"]
    plan.title_block["material"] = "304圆形管材"
    conflict, = [r for r in check_drawing(plan) if r["rule"] == "D030"]
    assert conflict["code"] == "stock_form_conflict"
    assert [r["field"] for r in conflict["evidence"]] == ["title", "requirements"]
    plan.notes = ["下料用圆棒，中心钻穿"]
    review, = [r for r in check_drawing(plan) if r["rule"] == "D030"]
    assert review["code"] == "stock_process_review"
