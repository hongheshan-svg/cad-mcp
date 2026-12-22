import math

import pytest

from cadmcp.adapters.solidworks.compile import compile_part
from cadmcp.ir import PartSpec
from cadmcp.ir.arm_plate import arm_geometry
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.plate_readback import check_saved_plate
from cadmcp.learn.step_plate import draft_plate
from test_plate_readback import _reading
from test_step_shoulders import sample


def test_local_arm_bore_and_chamfer(tmp_path):
    path = tmp_path/"arm.step"
    path.write_bytes(sample(arm=True, side=True, sleeve=True))
    draft = draft_plate(path, name="Arm", material="Q235")
    assert draft["status"] == "hold" and not draft["production_release"]
    wall, = draft["sleeve_walls"]
    assert wall["pilot_wall_mm"] == 1.4 and wall["envelope_wall_mm"] == 1
    assert any(f["rule"] == "R002" and "1.40 mm" in f["message"] for f in draft["findings"])
    assert any("孔边距待核" in line for line in draft["drawing"]["notes"])
    assert not {"R009", "R011"}.intersection(f["rule"] for f in draft["findings"])
    spec = PartSpec.model_validate(draft["part"])
    part = resolve_part(spec)
    expected = 55*21*10+(12*8-2)*18-math.pi*(5**2*5.7+2.75**2*4.3+1.6**2*12)
    assert part.volume_mm3 == pytest.approx(expected)
    ops = compile_part(spec, part)
    side, = [o.args for o in ops if o.op == "sketch_circles" and o.args["diameter"] == 3.2]
    assert side["points"] == [(-6., 17., 4.)]
    assert part.holes[-1].depth == 12
    assert sum(o.op == "chamfer" for o in ops) == 1
    planes, _, _ = arm_geometry(part.profile, part.thickness, part.pockets, part.holes, part.finishes)
    data = _reading()
    data.update(volume_mm3=expected, planes=[list(zip(f, f[1:]+f[:1])) for f in planes])
    wall = data["walls"][-1]
    wall["area_mm2"] = math.pi*3.2*12
    for arc, x in zip(wall["arcs"], (6, -6)):
        arc["center_mm"] = [x, 17, 4]
    assert check_saved_plate(part, data)["status"] == "review_only"
    data["planes"][-1].pop()
    assert check_saved_plate(part, data)["status"] == "hold"
    wall["arcs"][0]["center_mm"][0] = 35
    assert check_saved_plate(part, data)["matched"] == 1


def test_skew_arm_rejected(tmp_path):
    raw = sample(arm=True, side=True)
    bad = raw.replace(b"(6, 26, 1.3)", b"(6, 26, 1.2)")
    assert raw != bad
    path = tmp_path/"bad.step"
    path.write_bytes(bad)
    with pytest.raises(ValueError):
        draft_plate(path, name="Arm", material="Q235")
