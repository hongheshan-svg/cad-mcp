import pytest

from cadmcp.learn.member_depth import _DEPTH, _depth_symbol, _site
from cadmcp.learn.step_pair import _bounds


def symbol():
    return [[(1, 3), (3, 3)], [(2, 1), (2, 3)], [(1.25, 2.21), (2, 1)], [(2.75, 2.21), (2, 1)]]


@pytest.mark.parametrize("variant", ["valid", "left_missing", "duplicate", "skew", "shifted", "both_right"])
def test_depth_arrow_requires_crossbar_and_two_wings(variant):
    lines = symbol()
    if variant == "left_missing":
        lines.pop(2)
    elif variant == "duplicate":
        lines *= 2
    elif variant == "skew":
        lines[1][0] = (1.7, 1)
    elif variant == "shifted":
        lines[0] = [(1.5, 3), (3.5, 3)]
    elif variant == "both_right":
        lines[2] = lines[3]
    assert _depth_symbol(lines, 0, 4, 1, 3) == (variant == "valid")


def test_depth_text_not_through_text():
    assert _DEPTH.fullmatch("12 x M10 - 6H 15\r\n 8.5 19.5")
    assert not _DEPTH.fullmatch("4 x M10 - 6H 贯穿 8.5 贯穿")


@pytest.mark.parametrize("variant", ["void", "solid", "negative", "offset", "duplicate"])
def test_probe_uses_outer_rim_not_member_wall(variant):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from cadmcp.learn.locator_walls import _items
    from OCP.TopAbs import TopAbs_SOLID

    sign = -1 if variant == "negative" else 1

    def plate(z, thickness, offset=0):
        start = 30+sign*z
        base = BRepPrimAPI_MakeBox(gp_Pnt(-10, -10, min(start, start+sign*thickness)), 20, 20, thickness)
        drill = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(offset, 0, 0), gp_Dir(0, 0, 1)), 4.25, 60)
        solid, = _items(BRepAlgoAPI_Cut(base.Shape(), drill.Shape()).Shape(), TopAbs_SOLID, "Solid")
        return solid

    solids = [plate(-6 if variant == "solid" else -4, 6 if variant == "solid" else 4),
              plate(0, 10, .5 if variant == "offset" else 0)]
    if variant == "duplicate":
        solids.append(solids[-1])
    args = solids, list(map(_bounds, solids)), (0, 0, 30), 2, sign, 8.5, 10, 15, 1
    if variant in ("offset", "duplicate"):
        with pytest.raises(ValueError, match="coaxial"):
            _site(*args)
    else:
        result = _site(*args)
        assert result["entry_body"] == 2
        assert result["origin_mm"] == pytest.approx([0, 0, 30+sign*10])
        assert [r["equivalent_mm"] for r in result["contributions"]] == pytest.approx(
            [5 if variant == "solid" else 4, 10])
        assert result["status"] == ("review_required" if variant == "solid" else "empty_tail")
