import math
from itertools import combinations, product

import pytest

from cadmcp.adapters.solidworks.compile import compile_part
from cadmcp.ir import PartSpec
from cadmcp.ir.box_chamfers import box_chamfers
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.plate_readback import check_saved_plate
from cadmcp.learn.step_plate import draft_plate
from test_plate_readback import _reading
from test_step_shoulders import sample


def test_one_edge_only(tmp_path):
    path = tmp_path / "fixture.step"
    path.write_bytes(sample(chamfer=True))
    draft = draft_plate(path, name="Review", material="Q235")
    spec = PartSpec.model_validate(draft["part"])
    part = resolve_part(spec)
    assert part.finishes[0]["edge_points"] == [(35, 4, 10)]
    assert [op.op for op in compile_part(spec, part)].count("chamfer") == 1
    data = _reading()
    data["walls"].pop()
    data["volume_mm3"] = (55*10-.5)*34-math.pi*(25*5.7+2.75**2*4.3)
    assert part.volume_mm3 == pytest.approx(data["volume_mm3"])
    profile = [(-20, 0), (35, 0), (35, 9), (34, 10), (-20, 10)]
    a, b = [[(x, y, z) for x, z in profile] for y in (-13, 21)]
    polys = [a, b] + [[a[i-1], a[i], b[i], b[i-1]] for i in range(5)]
    data["planes"] = [list(zip(p, p[1:]+p[:1])) for p in polys]
    assert check_saved_plate(part, data)["status"] == "review_only"
    data["planes"][4][0] = [(35, -13, 10), (34, -13, 10)]
    assert check_saved_plate(part, data)["status"] == "hold"
    data["planes"].pop(4)
    assert "unexpected_faces" in check_saved_plate(part, data)["issues"]
    path.write_bytes(sample(chamfer=True).replace(b"(34, 21, 4.3)", b"(33, 21, 4.3)"))
    with pytest.raises(ValueError, match="chamfer plane"):
        draft_plate(path, name="Review", material="Q235")


def test_eleven_edges_and_three_way_intersections():
    limits = [(-6, 6), (-25, 25), (0, 6.5)]
    edges = {e for corner in product((0, 1), repeat=3)
             for e in combinations(enumerate(corner), 2)}
    edges.remove(((1, 0), (2, 0)))
    faces, removed = box_chamfers(limits, edges, .5)
    assert len(faces) == 17
    assert (5.75, 24.75, 6.25) in faces[((0, 1), (1, 1))]
    # Independent volume from a fan of tetrahedra based at an interior point.
    vol = 0.
    for poly in faces.values():
        a, *rest = [(x, y, z-3.25) for x, y, z in poly]
        for b, c in zip(rest, rest[1:]):
            vol += abs(sum(a[i]*(b[i-2]*c[i-1]-b[i-1]*c[i-2]) for i in range(3)))/6
    assert vol == pytest.approx(12*50*6.5-removed)
    with pytest.raises(ValueError):
        box_chamfers(limits, edges, 3.25)
