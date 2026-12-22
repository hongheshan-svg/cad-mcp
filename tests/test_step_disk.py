import math

import pytest

from cadmcp.adapters.solidworks.compile import compile_part
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.plate_readback import check_saved_plate
from cadmcp.learn.step_plate import draft_plate
from test_plate_readback import _reading
from test_step_shoulders import sample


def _disk(tmp_path, data):
    path = tmp_path / "disk.stp"
    path.write_bytes(data)
    return draft_plate(path, name="Disk", material="Q235")


def test_coaxial_disk_and_saved_faces(tmp_path):
    draft = _disk(tmp_path, sample(disk=True))
    spec = PartSpec.model_validate(draft["part"])
    part = resolve_part(spec)
    assert not draft["production_release"]
    assert part.holes[0].face == "bottom"
    assert part.finishes[0]["edge_points"] == [(10, 0, 10)]
    ops = compile_part(spec, part)
    assert any(op.op == "select_edges_at" and op.args["arc_count"] == 1 for op in ops)
    data = _reading()
    data["planes"] = []
    data["walls"].pop()
    data["volume_mm3"] = math.pi*(900+(100+90+81)/3-25*5.7-2.75**2*4.3)
    assert draft["volume_mm3"] == pytest.approx(data["volume_mm3"])
    data["walls"].append(dict(diameter_mm=20, reversed=False, closed=True, lines=[],
                              arcs=[dict(diameter_mm=20, center_mm=[0, 0, z]) for z in (0, 9)],
                              area_mm2=180*math.pi))
    for z, n, d, outer in [(0, -1, 10, 20), (10, 1, 5.5, 18)]:
        data["annuli"].append(dict(center_mm=[0, 0, z], normal=[0, 0, n], inner_diameter_mm=d,
                                   outer_diameter_mm=outer, area_mm2=math.pi*(outer**2-d**2)/4))
    rims = [dict(center_mm=[0, 0, z], radius_mm=r, axis=[0, 0, 1]) for z, r in [(10, 9), (9, 10)]]
    assert check_saved_plate(part, data)["status"] == "hold"
    data["outer_cones"] = [dict(area_mm2=math.pi*19*math.sqrt(2), circular_rims=rims)]
    assert check_saved_plate(part, data)["status"] == "review_only"
    rims[0]["radius_mm"] = 9.1
    assert "disk_chamfer_mismatch" in check_saved_plate(part, data)["issues"]
    data["walls"][-1]["reversed"] = True
    assert "disk_wall_mismatch" in check_saved_plate(part, data)["issues"]
    data["annuli"][-1]["normal"][-1] = -1
    assert "disk_end_mismatch" in check_saved_plate(part, data)["issues"]


@pytest.mark.parametrize("old,new", [
    (b"0.7853981633974483", b"45."),
    (b".RADIAN.", b".STERADIAN."),
    (b",9,0.785", b",8,0.785"),
    (b"(0.,0.,-1.)", b"(0.,0.,1.)"),
])
def test_inconsistent_cone_is_rejected(tmp_path, old, new):
    raw = sample(disk=True)
    assert old in raw
    with pytest.raises(ValueError):
        _disk(tmp_path, raw.replace(old, new))
