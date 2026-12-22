import json
import math

import pytest

from cadmcp.errors import CadError
from cadmcp.gateway.checked_build import CheckedBuild, build_checked
from cadmcp.sleeve_native import prepare_sleeve


def sleeve(**update):
    return prepare_sleeve(**(dict(name="Sleeve", number="TEST-SL", title="直套筒", material="AL6061",
                                  outer_mm=30, inner_mm=26, length_mm=260) | update))


@pytest.mark.parametrize("od,bore,length,scale", [(30, 26, 260, .5), (25, 14, 30, 2), (32, 17, 4, 2)])
def test_sleeve_checked_queue_and_compiled_readback(svc, od, bore, length, scale):
    notes = ("两径极限待审。", "装配方向待核。")
    data = sleeve(outer_mm=od, inner_mm=bore, length_mm=length, material="Q235A",
                  material_density_kg_m3=7850, review_notes=notes)
    data = json.loads(json.dumps(data, allow_nan=False))
    assert data["drawing"]["notes"][:2] == list(notes)
    assert not data["drawing"]["general_tolerance"] and not data["drawing"]["general_geometric_tolerance"]
    assert data["drawing"]["surface_finish"] is None
    assert data["volume_mm3"] == pytest.approx(math.pi*(od**2-bore**2)*length/4)
    assert data["geometry"]["through"] and data["geometry"]["z_mm"] == [0., length]
    proof = data["drawing_preflight"]
    assert proof["scale"] == scale and proof["axial_section_depth_mm"] == od/2
    assert proof["dimensions_mm"] == dict(step0_dia=od, bore0_dia=bore, overall_z=length)
    assert proof["reopen_saved"] and proof["pdf_required"] and proof["designer"] == "AI"
    assert data["operations"]["signature_bindings"] > 0 and data["operations"]["drawing"]["shaft_dimension"] == 3
    assert data["checks"]["passed"] and "D008" in {f["rule"] for f in data["warnings"]}
    assert not data["native_executed"] and not data["pdf_verified"] and not data["production_release"]
    request = CheckedBuild(change_id=svc.change_begin("Probe")["change_id"], dry_run=True, steps=data["steps"])
    planned = build_checked(svc, request)
    assert planned["ok"] and planned["check_level"] == "specification"
    assert planned["steps"][0]["estimate"]["volume_mm3"] == pytest.approx(data["volume_mm3"])
    assert planned["steps"][1]["depends_on"] == ["Sleeve"]


@pytest.mark.parametrize("args", [dict(outer_mm=True), dict(length_mm=math.inf), dict(inner_mm=math.nan),
                                  dict(inner_mm=0), dict(inner_mm=29), dict(outer_mm=20), dict(length_mm=50000),
                                  dict(review_notes=("a\nb",)), dict(review_notes=("[[=Outer]]",))])
def test_sleeve_refuses_unsuitable_geometry_or_nonliteral_notes(args):
    with pytest.raises(ValueError):
        sleeve(**args)


def test_archived_grade_is_not_inferred():
    with pytest.raises(CadError, match="material_density_kg_m3"):
        sleeve(material="Q235A")


def test_missing_reopen_is_not_evidence(monkeypatch):
    from cadmcp.adapters.solidworks import compile as compiler

    original = compiler.compile_model_drawing

    def modified(*args, **kwargs):
        ops = original(*args, **kwargs)
        next(op.args for op in ops if op.op == "export").pop("reopen_saved")
        return ops

    monkeypatch.setattr(compiler, "compile_model_drawing", modified)
    with pytest.raises(ValueError, match="export"):
        sleeve()
