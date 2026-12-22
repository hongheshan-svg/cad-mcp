"""钻尖穿出出口面：剖面、体积、规则和原生刀具的独立名义几何核对。"""

import math

import pytest

from cadmcp.adapters.solidworks.compile import compile_part
from cadmcp.errors import CadError
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.rules import check_part
from cadmcp.section import hole_profile


def _pin(**changes):
    hole = dict(feature="hole", name="Pins", face="top", type="simple", size=4.6,
                depth=12.75, drill_point_angle=118, drill_point_breakthrough=True, positions=[[0, 0]])
    return PartSpec(name="PinTest", part_no="TEST", title="销孔试算", material="AL6061",
                    surface_treatment="无", features=[hole | changes],
                    base=dict(type="extrude", thickness=13.5, profile=dict(shape="rect", width=30, height=30)))


@pytest.mark.parametrize("face, bottom_z, direction", [("top", .75, 1), ("bottom", 12.75, -1)])
@pytest.mark.parametrize("angle", [90, 118, 135])
def test_tip_exit_clips_section_and_volume_but_preserves_native_cutter(face, bottom_z, direction, angle):
    model = _pin(face=face, drill_point_angle=angle)
    part = resolve_part(model)
    hole, = part.holes
    tangent = math.tan(math.radians(angle / 2))
    exit_radius = 2.3 - .75 * tangent
    assert not hole.through and hole.depth == 12.75
    assert hole_profile(hole)[-1] == pytest.approx((13.5, exit_radius))
    assert "钻尖穿出" in hole.callout
    # Full cone minus the small cone beyond the exit plane.
    volume_removed = math.pi * (5.29 * 12.75 + (2.3**3 - exit_radius**3) / (3 * tangent))
    assert part.volume_mm3 == pytest.approx(30 * 30 * 13.5 - volume_removed, abs=1e-8)
    findings = [r for r in check_part(part) if r["rule"] == "R004"]
    assert len(findings) == 1 and findings[0]["severity"] == "warning"
    op, = (o for o in compile_part(model, part) if o.op == "drill_points")
    bottom, = op.args["bottoms"]
    assert bottom == pytest.approx([0, 0, bottom_z])
    assert op.args["normal"] == (0, 0, direction)
    assert op.args["length"] == pytest.approx(2.3 / tangent)


@pytest.mark.parametrize("overrides", [
    {"depth": "through"}, {"drill_point_angle": None}, {"face": "left"},
    {"drill_point_breakthrough": "true"}, {"drill_point_breakthrough": 1},
])
def test_breakthrough_is_an_explicit_boolean_for_axial_drill_points(overrides):
    with pytest.raises(ValueError):
        _pin(**overrides)


@pytest.mark.parametrize("depth", [8, 11.2, 13.5, 14.5])
def test_only_conical_portion_can_cross_exit(depth):
    with pytest.raises(CadError, match="only the drill point"):
        resolve_part(_pin(depth=depth, drill_point_angle=90))


def test_default_preserves_blind_depth_guard():
    with pytest.raises(CadError, match="drill point must stay inside"):
        resolve_part(_pin(drill_point_breakthrough=False))
    part = resolve_part(_pin(depth=11.85, drill_point_breakthrough=False))
    assert any(r["severity"] == "error" and r["rule"] == "R004" for r in check_part(part))
