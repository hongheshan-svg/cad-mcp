"""A stepped parallel finger in its contact frame, using ordinary part and drawing APIs."""
import inspect
import json
import math

import pytest

from cadmcp.adapters.solidworks import compile as sw
from cadmcp.adapters.solidworks.executor import SwExecutor
from cadmcp.gateway.drawing_pool import DrawingJob
from cadmcp.gateway.sw_preflight import preflight
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.jaw_finger import compile_finger, finger_drawing, finger_spec


def _spec(**changes):
    inputs = dict(part_no="TEST-FINGER-01", material="SUS304", reach_mm=110., nose_mm=3., width_mm=9.,
                  tip_mm=3., root_mm=6.5, transition_mm=50., mount_mm=22., bore_mm=3.4, pitch_mm=12.)
    return finger_spec(**(inputs | changes))


def test_contact_frame_stock_and_bores_resolve_without_special_handling():
    spec = _spec()
    part = resolve_part(spec)
    assert part.profile.bbox2d == (-3., 132., -4.5, 4.5)
    step, = part.pockets
    assert step["profile"].bbox2d == (-3., 50., -4.5, 4.5)
    assert step["depth"] == 3.5 and part.thickness == 6.5
    hole, = part.holes
    assert hole.through and hole.face == "top" and hole.drill == 3.4
    assert [i.xyz for i in hole.instances] == [(115., 0., 6.5), (127., 0., 6.5)]
    volume = 9*(53*3.+82*6.5)-2*math.pi*1.7**2*6.5
    assert part.volume_mm3 == pytest.approx(volume)
    assert part.mass_kg == pytest.approx(volume*7930e-9)
    assert spec.properties["CADMCP_REVIEW"] == "hold"


@pytest.fixture(scope="module")
def compiled():
    pytest.importorskip("OCP")
    return json.loads(json.dumps(compile_finger(_spec()), allow_nan=False, sort_keys=True))


def test_real_public_compilation_matches_compiled_finger(compiled, svc):
    job = DrawingJob(part=compiled["part"], drawing=compiled["drawing"])
    ops = sw.compile_part(job.part, resolve_part(job.part))
    for op in ops:
        inspect.signature(getattr(SwExecutor, "op_"+op.op)).bind(None, **op.args)
    assert json.loads(json.dumps([op.to_dict() for op in ops])) == compiled["operations"]
    assert compiled["difference"]["same_solid"] and compiled["checks"]["passed"]
    assert compiled["bounds_mm"] == [[-3., -4.5, 0.], [132., 4.5, 6.5]]
    assert compiled["mounting_centers_mm"] == [[115., 0., 6.5], [127., 0., 6.5]]
    assert not any(compiled[key] for key in ("production_release", "purchase_authorized", "strength_verified",
                                            "native_executed", "gripping_force_verified"))
    review = compiled["drawing_preflight"]
    assert review["status"] == "compiled" and review["designer"] == "AI"
    assert review["x_from_nose_mm"] == [118., 130.] and review["pitch_from_ordinates_mm"] == 12.
    assert review["y_from_edge_mm"] == 4.5 and not review["pdf_verified"]
    assert review["mounting_diameter"]["prefix"] == "2×" and review["mounting_diameter"]["diameter"] == 3.4
    assert review["step_callout"] == "53×9 深3.5"
    assert any("禁止加工" in note for note in review["notes"])
    assert not review["section_scope"]["unselected_internal_groups"]
    for margin in (5., 25.):
        proof = preflight(svc, [job], None, None, margin)
        assert proof["status"] == "compiled" and proof["errors"] == 0 and not proof["native_executed"]
        sheet = proof["documents"][1]
        assert sheet["operations"] == review["operations"]
        cut, = sheet["section_scope"]["cuts"]
        assert cut["selected_features"] == ["Mounts", "Step"]
        assert cut["nominal_floor_segments"][0]["thickness_mm"] == 3.


def test_parameter_changes_preserve_contact_reference_and_update_notes():
    pytest.importorskip("OCP")
    spec = _spec(nose_mm=3.5, tip_mm=3.4, width_mm=10., transition_mm=47., pitch_mm=11.,
                 material="Q235A", material_density_kg_m3=7850.)
    result = compile_finger(spec)
    proof = result["drawing_preflight"]
    assert result["difference"]["same_solid"] and result["mass_kg"] == pytest.approx(result["volume_mm3"]*7850e-9)
    assert proof["x_from_nose_mm"] == [119., 130.]
    assert proof["step_callout"] == "50.5×10 深3.1"
    assert any("中心距 11" in note for note in proof["notes"])
    assert any("台阶距前端 50.5" in note for note in proof["notes"])
    assert result["mounting_centers_mm"] == [[115.5, 0., 6.5], [126.5, 0., 6.5]]


@pytest.mark.parametrize("fault", ["center", "stale", "drop", "signature"])
def test_incomplete_sheet_compilation_is_not_a_review(monkeypatch, fault):
    pytest.importorskip("OCP")
    original = sw.compile_model_drawing

    def corrupt(*args, **kwargs):
        ops = original(*args, **kwargs)
        for op in ops:
            a = op.args
            if fault == "center" and op.op == "through_hole_diameter":
                a["anchor"][1] -= a["diameter"]/2
            if fault == "stale" and op.op == "ordinate_dimensions" and a["orient"] == "h":
                a["targets"][1]["value_mm"] += 1.
            if fault == "signature" and op.op == "set_custom_properties":
                a["properties"]["DesignedBy"] = "Other"
        return [op for op in ops if fault != "drop" or op.op != "section_cut"]

    monkeypatch.setattr(sw, "compile_model_drawing", corrupt)
    with pytest.raises(ValueError):
        compile_finger(_spec())


def test_same_volume_hole_shift_cannot_reuse_original_drawing():
    modified = PartSpec.model_validate_json(_spec().model_dump_json())
    modified.features[-1].positions[0] = (116., 0.)
    assert resolve_part(modified).volume_mm3 == pytest.approx(resolve_part(_spec()).volume_mm3)
    with pytest.raises(ValueError, match="feature recipe"):
        finger_drawing(modified)


@pytest.mark.parametrize("change", [dict(bore_mm=9.), dict(transition_mm=111), dict(nose_mm=0),
                                    dict(tip_mm=6.5), dict(root_mm=2.), dict(mount_mm=15.3),
                                    dict(pitch_mm=3.4), dict(reach_mm=math.nan), dict(part_no="")])
def test_reject_ambiguous_stock_or_partial_bores(change):
    with pytest.raises(ValueError):
        _spec(**change)
