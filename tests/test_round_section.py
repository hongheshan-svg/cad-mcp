import hashlib

import pytest

from cadmcp.learn.round_section import RoundSection, sample
from cadmcp.stock_conflict import StockCheck


def cylinder(offset=0, solid=False):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from cadmcp.learn.step_pair import _write_step

    shape = BRepPrimAPI_MakeCylinder(12, 80).Shape()
    if not solid:
        axis = gp_Ax2(gp_Pnt(offset, 0, -2), gp_Dir(0, 0, 1))
        bore = BRepPrimAPI_MakeCylinder(axis, 9, 84).Shape()
        shape = BRepAlgoAPI_Cut(shape, bore).Shape()
    data = _write_step(shape)
    choice = RoundSection(step=dict(file="section.step", sha256=hashlib.sha256(data).hexdigest()),
                          solid_index=0, face_index=0)
    return data, choice


def request(outer=24, inner=18):
    return StockCheck(title="圆管", requirements="圆棒钻孔", outer_mm=outer, inner_mm=inner, basis="cut A")


@pytest.mark.parametrize("offset,solid,inner,matches", [(0, False, 18, True), (1, False, 18, False),
                                                        (0, False, 17, False), (0, False, 0, False),
                                                        (0, True, 0, True), (0, True, 18, False)])
def test_round_samples(offset, solid, inner, matches):
    data, choice = cylinder(offset, solid)
    result = sample(data, choice, request(inner=inner))
    assert len(result["samples"]) == 3
    assert result["all_sampled_match"] is matches
    assert not (result["whole_length_verified"] or result["stock_verified"] or result["production_release"])
    if offset:
        assert all(row["core_mm3"] > 0 for row in result["samples"])


def test_invalid_round_probes():
    data, choice = cylinder()
    for change in [dict(face_index=1), dict(solid_index=3), dict(thickness_mm=40)]:
        with pytest.raises(ValueError):
            sample(data, choice.model_copy(update=change), request())
    with pytest.raises(ValueError, match="content"):
        sample(data + b" ", choice, request())
    with pytest.raises(ValueError, match="diameter"):
        sample(data, choice, request(outer=28))
    with pytest.raises(ValueError, match="both"):
        sample(data, choice, request(inner=None))
