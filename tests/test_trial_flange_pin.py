"""Tail flange direction, dimensional closure and nominal STEP comparison."""
import base64
import math

import pytest

from cadmcp.adapters.solidworks.compile import compile_model_drawing, compile_part
from cadmcp.detailing import check_drawing, plan_part_drawing
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.trial_flange_pin import _measure, export_flange_pin, flange_pin_use
from cadmcp.rules import check_part
from cadmcp.trial_project import TrialUse, plan_trials
from scripts.win import sw2024_trial_project as trial


def _pin(**kwargs):
    values = dict(part_no="PIN-01", diameter_mm=8, length_mm=30, flange_diameter_mm=11, flange_thickness_mm=3,
                  material="45#", source="Fixture", quantity=2)
    return TrialUse.model_validate(flange_pin_use(**{**values, **kwargs}))


@pytest.mark.parametrize("length,thickness", [(30, 3), (32, 4)])
def test_two_editable_steps_and_one_reference_length(length, thickness):
    use = _pin()
    use.part.parameters.update(Length=float(length), FlangeThickness=float(thickness))
    batch = plan_trials("Trial", [use])
    assert batch["register"][0]["quantity"] == 2 and use.part.category == "machined"
    assert batch["jobs"][0]["drawing"]["title_block"]["designer"] == "AI"
    part = resolve_part(use.part)
    assert not check_part(part) and not part.heat and not part.shaft_chamfer and not part.shoulder_fillets
    ops = {op.op: op.args for op in compile_part(use.part, part)}
    steps = [(length-thickness, 8), (thickness, 11)]
    assert ops["driving_shaft_profile"]["steps"] == steps
    assert ops["revolve"]["angle"] == 360 and ops["verify_shaft"]["expected"] == (steps, None)
    plan = plan_part_drawing(use.drawing, part, frame_left_mm=25)
    assert not check_drawing(plan)
    dims = [op.args for op in compile_model_drawing(plan, "Pin.SLDPRT", part, {}, "cut")
            if op.op == "shaft_dimension"]
    assert len(dims) == 5 and all(d["view"] == "front" and len(d["pts"]) == 2 for d in dims)
    assert {d["ref"]: d["text"] for d in dims} == {
        "step0_dia": "Φ8", "step1_dia": "Φ11", "step0_len": f"({length-thickness})",
        "step1_len": str(thickness), "overall_z": str(length)}
    assert all(d["orient"] == ("v" if d["kind"] == "diameter" else "h") for d in dims)


@pytest.mark.parametrize("bad", [dict(flange_thickness_mm=0), dict(flange_thickness_mm=30),
                                  dict(flange_diameter_mm=8), dict(flange_diameter_mm=math.inf),
                                  dict(flange_diameter_mm=7), dict(flange_thickness_mm=True)])
def test_requires_a_tail_flange_and_positive_shank(bad):
    with pytest.raises(ValueError, match="tail flange"):
        _pin(**bad)


def test_flanged_pin_rejects_reversal_and_wrong_shoulder():
    pytest.importorskip("OCP")
    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.learn.step_pair import _mounted, _read

    part = resolve_part(_pin().part)
    pose = [[1, 0, 0, 0], [0, -1, 0, 0], [0, 0, -1, 30], [0, 0, 0, 1]]
    with trial._quiet_transfer():
        rep = trial._nominal_step(part)
        saved = _read(base64.b64decode(rep["step_base64"]))
        _, flipped = _roundtrip({"Reversed": _mounted(saved, pose[:3])})
        wrong = export_flange_pin(part, flipped)
        right = export_flange_pin(part, flipped, source_to_part=pose)
    assert rep["scope"] == "trial_flange_pin" and rep["passed"] and not rep["source_checked"]
    assert rep["volume_mm3"] == pytest.approx(math.pi*(8**2*27+11**2*3)/4)
    assert rep["ends_z_mm"] == [0, 30] and rep["shoulder_z_mm"] == rep["shank_length_mm"] == 27
    assert not rep["native_verified"] and not rep["strength_verified"] and not rep["production_release"]
    assert not wrong["passed"] and abs(wrong["difference"]["volume_delta_mm3"]) < 1e-6
    assert right["passed"] and right["source_checked"] and right["difference"]["same_solid"]
    with pytest.raises(ValueError, match="axial span"):
        _measure(saved, 8, 30, 11, 2.99)
    with pytest.raises(ValueError, match="diameter"):
        _measure(saved, 8, 30, 11.01, 3)
    part.shaft_chamfer = .2
    with pytest.raises(ValueError, match="flat-ended"):
        trial._nominal_step(part)
