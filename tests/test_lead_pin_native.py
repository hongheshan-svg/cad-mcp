"""Real SW compilation, with no application, COM connection or document I/O."""
import json
import math
from pathlib import Path

import pytest

from cadmcp.adapters.solidworks import compile as compiler
from cadmcp.detailing import check_drawing, plan_part_drawing
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.lead_pin_native import compile_lead_pin
from cadmcp.rules import summarize


PIN = dict(length_mm=53, diameter_mm=12, shoulder_span_mm=42, groove_mm=1.1, root_diameter_mm=11.5,
           lead_mm=2.1, tip_diameter_mm=10.8, part_no="TEST-LEAD-01", material="Q235A",
           material_density_kg_m3=7850)


def test_lead_pin_executor_profile_and_stable_checked_specs():
    proof = compile_lead_pin(**PIN)
    assert proof["checks"]["passed"] and proof["checks"]["errors"] == 0
    assert not any(proof[k] for k in ("native_executed", "native_parameter_links", "pdf_verified",
                                     "strength_verified", "retention_verified", "production_release"))
    stored = json.loads(json.dumps(proof, sort_keys=True, allow_nan=False))
    spec = PartSpec.model_validate(stored["part"])
    part = resolve_part(spec)
    assert spec.properties["DesignedBy"] == "AI" and spec.properties["CADMCP_REVIEW"] == "hold"
    assert part.shaft_end_tapers == {"start": (2.1, 10.8), "end": (2.1, 10.8)}
    assert stored["groove_intervals_z_mm"] == [[4.4, 5.5], [47.5, 48.6]]
    assert stored["center_z_mm"] == 26.5
    assert stored["profile_z_radius_mm"] == [
        [0., 0.], [0., 5.4], [2.1, 6.], [4.4, 6.], [4.4, 5.75], [5.5, 5.75], [5.5, 6.],
        [47.5, 6.], [47.5, 5.75], [48.6, 5.75], [48.6, 6.], [50.9, 6.], [53., 5.4], [53., 0.]]
    volume = math.pi*(6**2*(42+2*2.3) + 2*5.75**2*1.1 + 2*2.1*(6**2+6*5.4+5.4**2)/3)
    assert proof["volume_mm3"] == pytest.approx(volume)
    assert proof["profile_volume_mm3"] == pytest.approx(volume)
    assert proof["mass_kg"] == pytest.approx(volume*7850e-9)
    ops = compiler.compile_part(spec, part, holes_via="cut")
    assert stored["operations"] == json.loads(json.dumps([op.to_dict() for op in ops]))


@pytest.mark.parametrize("frame", [5., 25.])
def test_actual_drawing_compiler_includes_both_grooves_and_both_leads(frame):
    proof = compile_lead_pin(**PIN)
    part = resolve_part(PartSpec.model_validate(proof["part"]))
    drawing = DrawingSpec.model_validate(proof["drawing"])
    plan = plan_part_drawing(drawing, part, frame_left_mm=frame)
    plan.name = drawing.name
    assert summarize(check_drawing(plan))["passed"] and proof["drawing_preflight"]["checks"]["passed"]
    ops = compiler.compile_model_drawing(plan, Path("LeadPin.SLDPRT"), part, {}, "cut")
    dims = {o.args["ref"]: o.args["text"] for o in ops if o.op == "shaft_dimension"}
    assert len(dims) == 11 and dims == proof["drawing_preflight"]["dimension_text"]
    assert dims["step1_dia"] == dims["step3_dia"] == "Φ11.5"
    assert dims["step1_len"] == dims["step3_len"] == "1.1"
    assert dims["overall_z"] == "53" and dims["step2_len"] == "(42)"
    props, = [o.args["properties"] for o in ops if o.op == "set_custom_properties"]
    assert props["DesignedBy"] == "AI" and props["PartNo"] == PIN["part_no"]
    pdf, = [o.args for o in ops if o.op == "export" and o.args["format"] == "pdf"]
    assert pdf["reopen_saved"] and pdf["required"]
    assert sum("Φ10.8" in line and "2.1 mm" in line for line in pdf["expected_notes"]) == 2
    assert any("禁止加工" in line for line in pdf["expected_notes"])


def test_new_geometry_is_recompiled():
    proof = compile_lead_pin(**(PIN | dict(length_mm=61, shoulder_span_mm=45, diameter_mm=15, groove_mm=1.4,
                                          root_diameter_mm=14.1, lead_mm=1.9, tip_diameter_mm=13.2)))
    assert proof["groove_intervals_z_mm"] == [[6.6, 8.], [53., 54.4]]
    assert proof["drawing_preflight"]["dimension_text"]["step3_dia"] == "Φ14.1"
    assert proof["profile_z_radius_mm"][2] == [1.9, 7.5]


def test_short_span_does_not_advertise_the_wrong_reference_dimension():
    drawing = compile_lead_pin(**(PIN | dict(shoulder_span_mm=5)))["drawing_preflight"]
    assert drawing["dimension_text"]["step2_len"] == "5"
    assert drawing["dimension_text"]["step0_len"] == "(22.9)"
    assert any("内肩距 5，括号内尺寸供参考" in line for line in drawing["notes"])


@pytest.mark.parametrize("change", [
    dict(lead_mm=4.4), dict(length_mm=46), dict(diameter_mm=11.5), dict(root_diameter_mm=12),
    dict(tip_diameter_mm=12), dict(shoulder_span_mm=0), dict(groove_mm=False), dict(part_no=""),
    dict(material_density_kg_m3=float("nan")),
])
def test_reject_missing_land_or_invalid_dimensions(change):
    with pytest.raises(ValueError):
        compile_lead_pin(**(PIN | change))


def test_reject_modified_executed_groove(monkeypatch):
    compile_part = compiler.compile_part

    def altered(*args, **kwargs):
        ops = compile_part(*args, **kwargs)
        sketch, = [op.args for op in ops if op.op == "sketch_shaft_half_profile"]
        sketch["steps"][3] = (1.1, 11.6)
        return ops

    monkeypatch.setattr(compiler, "compile_part", altered)
    with pytest.raises(ValueError, match="groove or taper"):
        compile_lead_pin(**PIN)


def test_reject_missing_drawing_dimension(monkeypatch):
    compile_drawing = compiler.compile_model_drawing

    def altered(*args, **kwargs):
        return [op for op in compile_drawing(*args, **kwargs) if op.args.get("ref") != "step3_dia"]

    monkeypatch.setattr(compiler, "compile_model_drawing", altered)
    with pytest.raises(ValueError, match="incomplete"):
        compile_lead_pin(**PIN)
