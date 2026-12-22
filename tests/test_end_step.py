import pytest

from cadmcp.adapters.solidworks.compile import compile_part
from cadmcp.ir import PartSpec
from cadmcp.ir.end_step import resolved_step
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.plate_readback import check_saved_plate
from cadmcp.learn.step_plate import draft_plate
from test_plate_readback import _reading
from test_step_shoulders import sample


def test_step_side_wall_and_readback(tmp_path):
    path = tmp_path/"end.step"
    path.write_bytes(sample(side=True, sleeve=True, ledge=True))
    draft = draft_plate(path, name="Ledge", material="Q235")
    assert not draft["production_release"]
    wall, = draft["sleeve_walls"]
    assert wall["envelope_limit"] == "step_floor"
    assert wall["pilot_wall_mm"] == .7 and wall["envelope_wall_mm"] == .3
    spec = PartSpec.model_validate(draft["part"])
    p = resolve_part(spec)
    faces, level = resolved_step(p)
    assert level == 8 and len(faces) == 8
    assert [o.args["depth"] for o in compile_part(spec, p) if o.op == "extrude_cut"][0] == 2
    data = _reading()
    data["volume_mm3"] -= 55*13*2
    data["planes"] = [list(zip(f, f[1:]+f[:1])) for f in faces]
    assert check_saved_plate(p, data)["status"] == "review_only"
    data["planes"][1].pop()
    assert check_saved_plate(p, data)["status"] == "hold"
    spec.parameters["StepDepth"] = 3
    with pytest.raises(ValueError, match="drill intersects"):
        resolved_step(resolve_part(spec))


def test_step_oblique_wall_rejected(tmp_path):
    path = tmp_path/"bad.step"
    raw = sample(side=True, ledge=True)
    bad = raw.replace(b"(35, 8, 2.3)", b"(35, 7, 2.3)")
    assert bad != raw
    path.write_bytes(bad)
    with pytest.raises(ValueError):
        draft_plate(path, name="Bad", material="Q235")
