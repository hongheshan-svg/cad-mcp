"""No SolidWorks session. Compile editable IR and inspect independent pin solids."""
import base64
import math

import pytest

from cadmcp.adapters.solidworks.compile import compile_model_drawing, compile_part
from cadmcp.detailing import check_drawing, plan_part_drawing
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.trial_pin import _measure, export_trial_pin, pin_use
from cadmcp.rules import check_part
from cadmcp.trial_project import TrialUse, plan_trials
from scripts.win import sw2024_trial_project as trial


def _pin(d=8, length=26):
    return TrialUse.model_validate(pin_use(part_no="PIN-01", source="Bench", diameter_mm=d, length_mm=length,
                                           quantity=2, material="45#"))


@pytest.mark.parametrize("diameter,length", [(8, 26), (8, 8), (10, 30)])
def test_editable_pin_compiles_distinct_dimensions(diameter, length):
    use = _pin()
    use.part.parameters.update(Diameter=float(diameter), Length=float(length))
    batch = plan_trials("Fixtures", [use])
    assert batch["register"][0]["quantity"] == 2
    drawing = batch["jobs"][0]["drawing"]
    assert drawing["title_block"]["designer"] == "AI"
    assert sum("禁止投产" in note for note in drawing["notes"]) == 1
    assert any("热处理" in note and "待核" in note for note in drawing["notes"])
    assert use.part.category == "machined" and not use.part.features
    part = resolve_part(use.part)
    assert not check_part(part) and not part.heat and not part.shaft_chamfer
    ops = {op.op: op.args for op in compile_part(use.part, part)}
    assert ops["driving_shaft_profile"]["steps"] == [(length, diameter)]
    assert ops["revolve"]["angle"] == 360
    assert ops["verify_shaft"]["expected"] == ([(length, diameter)], None)
    plan = plan_part_drawing(use.drawing, part, frame_left_mm=25)
    assert not check_drawing(plan)
    dims = [op.args for op in compile_model_drawing(plan, "Pin.SLDPRT", part, {}, "cut")
            if op.op in ("shaft_dimension", "overall_dimension")]
    assert len(dims) == 2
    by_ref = {d["ref"]: d for d in dims}
    dia, overall = by_ref["step0_dia"], by_ref["overall_z"]
    assert dia["ref"] == "step0_dia" and dia["expected"] == diameter and dia["text"] == f"Φ{diameter}"
    assert overall["ref"] == "overall_z" and overall["value"] == length and overall["shaft_end_rims"]
    assert overall["verify_nominal"] and overall["orient"] == "h" and dia["orient"] == "v"


@pytest.mark.parametrize("bad", [0, -1, float("inf"), float("nan"), True])
def test_trial_pin_rejects_invalid_dimensions(bad):
    with pytest.raises(ValueError, match="diameter and length"):
        _pin(d=bad)
    with pytest.raises(ValueError, match="diameter and length"):
        _pin(length=bad)


@pytest.mark.parametrize("extra", [dict(chamfer=.5), dict(bores=[dict(diameter=3)]),
                                    dict(steps=[dict(length=10, diameter=8), dict(length=16, diameter=10)])])
def test_non_plain_shaft_is_not_compared_as_a_pin(extra):
    spec = _pin().part.model_dump(mode="json")
    spec["base"].update(extra)
    part = resolve_part(PartSpec.model_validate(spec))
    with pytest.raises(trial._UnsupportedStep, match="solid shaft"):
        trial._nominal_step(part)


def test_trial_pin_registered_step_and_equal_volume_counterexample():
    pytest.importorskip("OCP")
    from cadmcp.ir.assembly_resolve import translate
    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.learn.step_access import _cylinder

    part = resolve_part(_pin().part)
    with trial._quiet_transfer():
        _, raw = _roundtrip({"Pin": _cylinder((1, 2, 3), (0, 0, 1), 4, 0, 26)})
        registered = export_trial_pin(part, raw, source_to_part=translate(-1, -2, -3))
        shifted = export_trial_pin(part, raw)
        wrong = export_trial_pin(resolve_part(_pin(4, 104).part))
        substitution = export_trial_pin(part, base64.b64decode(wrong["step_base64"]))
    assert registered["passed"] and registered["source_checked"] and registered["difference"]["same_solid"]
    assert registered["ends_z_mm"] == [0, 26] and registered["volume_mm3"] == pytest.approx(416*math.pi)
    assert not registered["native_verified"] and not registered["production_release"]
    assert not shifted["passed"] and not substitution["passed"]
    assert abs(substitution["difference"]["volume_delta_mm3"]) < 1e-6
    with pytest.raises(ValueError, match="source registration"):
        export_trial_pin(part, source_to_part=translate(1, 0, 0))


def test_split_cylinder_preserves_measured_axis_and_flat_ends():
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    def half(x):
        axis = gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(0, 0, 1), gp_Dir(x, 0, 0))
        return BRepPrimAPI_MakeCylinder(axis, 4, 26, math.pi).Shape()

    split = BRepAlgoAPI_Fuse(half(1), half(-1)).Shape()
    assert _measure(split, 8, 26) == dict(diameter_mm=8, length_mm=26, ends_z_mm=[0, 26])
    with pytest.raises(ValueError, match="diameter"):
        _measure(split, 8.001, 26)
    with pytest.raises(ValueError, match="end position"):
        _measure(split, 8, 26.001)
