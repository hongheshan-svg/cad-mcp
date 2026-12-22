import base64

import pytest

from cadmcp.errors import CadError
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.ir.sheet_metal_mass import slotted_angle
from cadmcp.rules import angle_edge_review, check_part


def _spec(edge="front", direction="up", *, material="SPCC"):
    return PartSpec(name="Angle", part_no="Test-Angle", title="Slotted bracket", material=material,
                    base=dict(type="sheet_metal", thickness=2, profile=dict(shape="rect", width=62, height=54,
                              center=[4, 2]), bend_radius=1.5,
                              flanges=[dict(edge=edge, length=32, direction=direction)]),
                    features=[dict(feature="hole", name="Base", type="slot", face="top", size=4,
                                   positions=[[6, 3]], slot_length=12, slot_angle=30),
                              dict(feature="hole", name="Mount", type="slot", face=edge, size=5,
                                   positions=[[8, 17 if direction == "up" else -15]], slot_length=10, slot_angle=90),
                              dict(feature="fillet", name="Round", edges="sheet_metal_free_corners", size=2)])


@pytest.mark.parametrize("edge", ["left", "right", "front", "back"])
@pytest.mark.parametrize("direction", ["up", "down"])
def test_formed_and_reopened_independent_of_placement(edge, direction):
    pytest.importorskip("OCP")
    from cadmcp.learn.folded_angle import check_openings
    from cadmcp.learn.step_pair import _read
    from scripts.win.sw2024_trial_project import _nominal_step

    p = resolve_part(_spec(edge, direction))
    result = _nominal_step(p)
    assert result["scope"] == "slotted_angle"
    assert result["passed"] and not result["flat_verified"] and not result["native_verified"]
    assert [r["length_mm"] for r in result["slots"]] == pytest.approx([16, 15])
    assert result["volume_mm3"] == pytest.approx(p.volume_mm3, abs=1e-6)
    shape = _read(base64.b64decode(result["step_base64"]))
    expected = result["slot_plan"]
    with pytest.raises(ValueError, match="count"):
        check_openings(shape, expected[:1])
    expected[1]["plane_mm"] += 1.
    with pytest.raises(ValueError, match="ambiguous"):
        check_openings(shape, expected)


def test_extension_at_fixed_holes_and_no_assumed_material():
    spec = _spec(material="不锈钢")
    with pytest.raises(CadError, match="explicit"):
        resolve_part(spec)
    spec.material_density_kg_m3 = 7900
    spec.features[0].positions = [(6., 20.)]
    spec.features[0].slot_angle = 90
    spec.features[1].positions = [(8., 23.)]
    p = resolve_part(spec)
    assert any(f["rule"] == "R001" and f["severity"] == "error" for f in check_part(p))
    review = angle_edge_review(p)
    assert review["extension_mm"] == {"base": 1., "flange": 1.}
    assert review["added_volume_mm3"] == 248 and not review["fixed_edge_holds"]
    assert not review["production_release"]
    spec.features[0].positions = [(32., 20.)]
    assert "side_edge" in angle_edge_review(resolve_part(spec))["fixed_edge_holds"]
    spec.features[0].positions = [(6., -16.)]
    assert slotted_angle(resolve_part(spec)) is None


def test_bend_allowance_is_not_formed_material():
    spec = _spec()
    original = resolve_part(spec)
    spec.base.k_factor = .33
    revised = resolve_part(spec)
    assert revised.volume_mm3 == pytest.approx(original.volume_mm3)
    assert revised.flat_box != original.flat_box
    assert revised.holes[1].flat_uv != original.holes[1].flat_uv
