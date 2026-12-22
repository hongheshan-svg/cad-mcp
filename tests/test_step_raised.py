import math

import pytest

from cadmcp.adapters.solidworks.compile import compile_part
from cadmcp.ir import PartSpec
from cadmcp.ir.raised_plate import raised_geometry
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.plate_readback import check_saved_plate
from cadmcp.learn.step_plate import draft_plate
from test_plate_readback import _reading
from test_step_shoulders import sample


def _draft(tmp_path, raw):
    path = tmp_path/"raised.step"
    path.write_bytes(raw)
    return draft_plate(path, name="Raised", material="Q235")


def test_raised_plate_rebuild_and_resize(tmp_path):
    draft = _draft(tmp_path, sample(raised=True))
    assert not draft["production_release"]
    spec = PartSpec.model_validate(draft["part"])
    for height in (6, 10):
        spec.parameters["PadHeight"] = height
        part = resolve_part(spec)
        assert part.bbox.zmax == 10+height
        assert part.holes[0].depth == 10
        assert part.finishes[0]["edge_points"][1] == (0, 30, 10+height)
        volume = (55*23+12*20)*10+12*14*height-3*12/2-math.pi*(25*5.7+2.75**2*4.3)
        assert part.volume_mm3 == pytest.approx(volume)
        ops = compile_part(spec, part)
        assert [o.args["depth"] for o in ops if o.op == "extrude_boss"] == [10, height]
        assert [o.args["depth"] for o in ops if o.op == "extrude_cut"] == [10, 5.7]
        assert sum(o.op == "chamfer" for o in ops) == 1
    assert draft["registration"]["sites"][0]["planned_web_mm"] == pytest.approx(4.3)


def test_readback_checks_pad_edges_and_local_exit(tmp_path):
    draft = _draft(tmp_path, sample(raised=True))
    p = resolve_part(PartSpec.model_validate(draft["part"]))
    faces, removed = raised_geometry(p.profile, p.thickness, p.bosses, p.holes, p.finishes)
    assert len(faces) == 15 and removed == 18
    data = _reading()
    data["walls"].pop()
    data.update(volume_mm3=p.volume_mm3, planes=[list(zip(f, f[1:]+f[:1])) for f in faces])
    assert check_saved_plate(p, data)["status"] == "review_only"
    data["walls"][1]["arcs"][0]["center_mm"][2] = 16
    assert check_saved_plate(p, data)["matched"] == 0
    data["walls"][1]["arcs"][0]["center_mm"][2] = 10
    data["planes"][0][0] = [(0, 0, 0), (1, 1, 1)]
    assert check_saved_plate(p, data)["status"] == "hold"


def test_twisted_pad_chamfer_rejected(tmp_path):
    raw = sample(raised=True)
    changed = raw.replace(b"(6, 30, 9.3)", b"(6, 30, 9.1)")
    assert raw != changed
    with pytest.raises(ValueError, match="end pad"):
        _draft(tmp_path, changed)
