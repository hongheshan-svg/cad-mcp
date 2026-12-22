"""Native twin-lug plans must preserve the open channel even when the foot grows."""
from copy import deepcopy
from dataclasses import replace
import inspect
import json
import math

import pytest

from cadmcp.adapters.solidworks.compile import compile_part
from cadmcp.adapters.solidworks.executor import SwExecutor
from cadmcp.clevis_native import (clevis_spec, compile_clevis, corrected_clevis, decorated_clevis_ops,
                                 is_clevis, replay_clevis, resolve_clevis)
from cadmcp.errors import CAPABILITY_UNSUPPORTED, CadError
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part


def _spec(**changes):
    inputs = dict(part_no="TEST-FORK-01", material="Q235", length_mm=96, width_mm=34,
                  base_mm=18, corner_mm=5, web_mm=10, ear_width_mm=28, ear_thickness_mm=11,
                  gap_mm=15, height_mm=42, tip_chamfer_mm=4, axle_z_mm=31, axle_bore_mm=10,
                  pitch_mm=68, clearance_bore_mm=11, head_bore_mm=18, recess_mm=11)
    return clevis_spec(**(inputs | changes))


@pytest.fixture(scope="module")
def compiled():
    pytest.importorskip("OCP")
    return json.loads(json.dumps(compile_clevis(_spec()), allow_nan=False))


def _args(ops, code, **keys):
    match, = [op["args"] for op in ops if op["op"] == code and all(op["args"].get(k) == v for k, v in keys.items())]
    return match


def test_clevis_volume_excludes_air_and_tip_bevels():
    spec = _spec()
    p = resolve_clevis(spec)
    expected = (96*34 - 2*5**2)*18 - 15*34*8 + 2*11*(28*24-16-math.pi*25)
    expected -= math.pi/2*(18**2*11 + 11**2*7)
    assert p.volume_mm3 == pytest.approx(expected)
    assert p.mass_kg == pytest.approx(7850e-9*expected)
    assert p.holes[1].through and p.holes[1].instances[0].xyz == (18.5, 0., 31.)
    spec.parameters["Gap"] = 17.
    revised = resolve_clevis(spec)
    assert revised.holes[1].instances[0].xyz == (19.5, 0., 31.)
    assert revised.volume_mm3 == pytest.approx(expected-2*34*8)
    spec.features[-1].points.pop()
    with pytest.raises(ValueError, match="recipe"):
        resolve_clevis(spec)


def test_native_features_and_drawing_are_compiled_not_executed(compiled):
    q = compiled
    assert not q["native_executed"] and not q["production_release"]
    assert q["difference"]["same_solid"]
    assert q["difference"]["added"]["count"] == q["difference"]["removed"]["count"] == 0
    assert q["bounds_mm"] == [[-48, -17, 0], [48, 17, 42]]
    assert PartSpec.model_validate(q["part"]) == _spec()
    assert {r["rule"] for r in q["checks"]["findings"]} >= {"R002", "R011"}
    ops = q["operations"]
    for op in ops:
        inspect.signature(getattr(SwExecutor, "op_"+op["op"])).bind(None, **op["args"])
    assert len(_args(ops, "dimension_profile")["expected_linked_dimensions"]) == 12
    assert _args(ops, "extrude_boss", feature="EarLeft")["depth_equation"] == '"Height"-"Foot"'
    assert _args(ops, "sketch_on_face", sketch="SK_Axle")["ray_dir"] == [-1, 0, 0]
    assert _args(ops, "extrude_cut", feature="Axle")["end"] == "through_all"
    assert _args(ops, "extrude_cut", feature="Mounts_CB")["depth"] == 11
    target = _args(ops, "sketch_on_face", sketch="SK_Mounts_CB")
    assert target["verify_entry"] and 5.5 < target["ray_from"][0]+34 < 9
    assert _args(ops, "measure_mass")["expect_kg"] == q["mass_kg"]
    drawing = DrawingSpec.model_validate(q["drawing"])
    pre = q["drawing_preflight"]
    assert pre["designer"] == drawing.title_block["designer"] == "AI"
    assert pre["status"] == "compiled" and not pre["native_executed"] and not pre["pdf_verified"]
    assert set(pre["views"]) == {"front", "top", "right", "iso"}
    cut, = pre["section_scope"]["cuts"]
    assert [h["entry_mm"] for h in cut["axial_counterbores"]] == [[-34, 0, 18], [34, 0, 18]]
    assert pre["operations"]["leader_note"] == 6
    assert any("禁止加工" in line for line in pre["notes"])


def test_wider_foot_keeps_ear_width_and_reopens_whole_slot(compiled):
    from cadmcp.learn.step_pair import _volume

    spec = _spec(length_mm=102, width_mm=39, material="Q235A", material_density_kg_m3=7850.)
    q = compile_clevis(spec)
    ops = q["operations"]
    assert q["difference"]["same_solid"] and q["checks"]["passed"]
    assert _args(ops, "sketch_center_rectangle", sketch="SK_EarLeft")["height"] == 28
    assert _args(ops, "sketch_center_rectangle", sketch="SK_Fork")["height"] == 39
    assert _args(ops, "measure_mass")["expect_density_kg_m3"] == 7850.
    assert q["volume_mm3"]-compiled["volume_mm3"] == pytest.approx((102*39-96*34)*18-5*8*15)
    assert _volume(replay_clevis(ops)) == pytest.approx(q["volume_mm3"])
    assert "15×39" in q["drawing_preflight"]["leaders"]["Fork"]
    assert "11×28" in q["drawing_preflight"]["leaders"]["EarLeft"]
    assert [r["rule"] for r in q["checks"]["findings"] if r["severity"] == "warning"] == ["R011"]


def test_independent_replay_observes_same_volume_shift(compiled):
    from cadmcp.learn.step_change import _difference

    ops = deepcopy(compiled["operations"])
    _args(ops, "sketch_circles", sketch="SK_Axle")["points"][0][2] += .5
    delta = _difference(replay_clevis(compiled["operations"]), replay_clevis(ops))
    assert abs(delta["volume_delta_mm3"]) < 1e-5 and not delta["same_solid"]
    assert delta["added"]["count"] == delta["removed"]["count"] == 2


@pytest.mark.parametrize("fault", ["axis", "plane", "edge", "through", "missing"])
def test_misdirected_omitted_or_partial_features_are_rejected(compiled, fault):
    ops = deepcopy(compiled["operations"])
    if fault == "axis":
        _args(ops, "sketch_on_face", sketch="SK_Axle")["ray_dir"][0] = 1
    elif fault == "plane":
        _args(ops, "sketch_circles", sketch="SK_Mounts")["points"][0][2] = 42.
    elif fault == "edge":
        _args(ops, "select_edges_at")["points"].pop()
    elif fault == "through":
        _args(ops, "extrude_cut", feature="Axle")["end"] = "blind"
    else:
        ops = [op for op in ops if op["op"] != "chamfer"]
    with pytest.raises(ValueError):
        replay_clevis(ops)


@pytest.mark.parametrize("change", [dict(ear_width_mm=35), dict(web_mm=18), dict(gap_mm=32),
                                    dict(axle_z_mm=37), dict(recess_mm=18), dict(height_mm=math.nan)])
def test_invalid_stock_rejected_before_compilation(change):
    with pytest.raises(ValueError):
        _spec(**change)


def test_matching_and_correction_do_not_resolve_or_compile_again(monkeypatch):
    from cadmcp.ir import resolve
    from cadmcp.adapters.solidworks import compile as sw

    spec = PartSpec.model_validate_json(_spec().model_dump_json())
    p = resolve_part(spec)
    ops = compile_part(spec, p)
    monkeypatch.setattr(resolve, "resolve_part", lambda *_: pytest.fail("recursive resolution"))
    monkeypatch.setattr(sw, "compile_part", lambda *_: pytest.fail("recursive compilation"))
    assert is_clevis(spec)
    raw = replace(p, volume_mm3=1., mass_kg=0.)
    corrected = corrected_clevis(spec, raw)
    assert corrected == p and corrected.holes is raw.holes and corrected.bbox is raw.bbox
    assert raw.mass_kg == 0. and raw.volume_mm3 == 1.
    assert corrected_clevis(spec, corrected) == corrected
    assert decorated_clevis_ops(spec, ops) == ops
    with pytest.raises(ValueError, match="different parameters"):
        corrected_clevis(_spec(width_mm=39.), p)


@pytest.mark.parametrize("fault", ["name", "extra", "material_flag", "tip", "literal", "hold", "depth", "nonfinite"])
def test_similar_bracket_is_not_a_registered_clevis(fault):
    spec = _spec()
    original = resolve_part(spec)
    ops = compile_part(spec, original)
    if fault == "name":
        spec.name = "OtherMount"
    elif fault == "extra":
        spec.parameters["Extra"] = 0.
    elif fault == "material_flag":
        spec.surface_treatment = "发黑"
    elif fault == "tip":
        spec.features[-1].points.pop()
    elif fault == "literal":
        spec.features[0].profile.height = 28.
    elif fault == "hold":
        del spec.properties["CADMCP_REVIEW"]
    elif fault == "depth":
        spec.features[3].counterbore.depth = "Foot"
    else:
        spec.parameters["Length"] = math.nan
    assert not is_clevis(spec)
    assert corrected_clevis(spec, original) is original and decorated_clevis_ops(spec, ops) is ops


def test_public_and_specialized_plans_match_exactly(compiled):
    spec = PartSpec.model_validate(compiled["part"])
    p = resolve_part(spec)
    assert p.mass_kg == compiled["mass_kg"] and p.volume_mm3 == compiled["volume_mm3"]
    ops = compile_part(spec, p)
    assert json.loads(json.dumps([op.to_dict() for op in ops])) == compiled["operations"]
    # A template is a host choice. It must survive decoration without re-compilation.
    templated = compile_part(spec, p, template="TrialTemplate.prtdot")
    assert templated[0].args["template"] == "TrialTemplate.prtdot" and templated[1:] == ops[1:]
    with pytest.raises(CadError, match="requires cut-based holes") as exc:
        compile_part(spec, p, holes_via="wizard")
    assert exc.value.code == CAPABILITY_UNSUPPORTED


def test_generic_same_name_part_uses_ordinary_mass_and_sketch():
    spec = PartSpec(name="ClevisMount", part_no="TEST-PLATE", title="Plain", material="Q235",
                    base=dict(type="extrude", profile=dict(shape="rect", width=60., height=20.), thickness=4.))
    p = resolve_part(spec)
    ops = compile_part(spec, p)
    assert not is_clevis(spec) and p.volume_mm3 == 4800.
    assert all("verify_depth" not in o.args and "expected_linked_dimensions" not in o.args for o in ops)
    assert decorated_clevis_ops(spec, ops) is ops


def test_replay_checks_precision_of_real_linked_dimensions():
    pytest.importorskip("OCP")
    spec = _spec(length_mm=96.00016, height_mm=42.00016)
    native = compile_part(spec, resolve_part(spec))
    ops = [op.to_dict() for op in native]
    assert _args(ops, "add_global_variable", name="Length")["equation"] == '"Length" = 96.00016'
    replay_clevis(native)
    for key in ("Length", "Height"):
        altered = deepcopy(ops)
        _args(altered, "add_global_variable", name=key)["equation"] = f'"{key}" = {spec.parameters[key]:g}'
        with pytest.raises(ValueError, match="equation"):
            replay_clevis(altered)
