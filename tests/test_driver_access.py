from types import SimpleNamespace

import pytest

from cadmcp.learn.driver_access import DriverAccess, review_driver


def sample(**kw):
    params = dict(basis="test envelope", head_height_min_mm=5.7, head_height_max_mm=6,
                  depth_error_mm=.1, cover_required_mm=.5, bit_diameter_mm=7,
                  holder_diameter_mm=16, exposed_above_head_mm=4, extra_radial_mm=.05)
    return DriverAccess(**(params | kw))


@pytest.mark.parametrize("kwargs", [dict(head_height_max_mm=4), dict(holder_diameter_mm=5),
                                     dict(depth_error_mm=-1), dict(bit_diameter_mm=float("nan"))])
def test_invalid(kwargs):
    with pytest.raises(ValueError):
        sample(**kwargs)


def check(neighbor=False, gap=0., **kw):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    block = BRepPrimAPI_MakeBox(24, 24, 18).Shape()
    axis = gp_Ax2(gp_Pnt(12, 12, 9.4), gp_Dir(0, 0, 1))
    bore = BRepPrimAPI_MakeCylinder(axis, 5.5, 12).Shape()
    mounted = dict(base=dict(low=[0]*3, high=[24, 24, 18], solid=BRepAlgoAPI_Cut(block, bore).Shape()))
    if neighbor:
        cap = BRepPrimAPI_MakeBox(gp_Pnt(19, 10, 31), 10, 4, 5).Shape()
        mounted["cap"] = dict(low=[19, 10, 31], high=[29, 14, 36], solid=cap)
    bolt = dict(center_mm=[12, 12, 0], entry_mm=[12, 12, 18], seat_depth_mm=8.6)
    fit = SimpleNamespace(head_position_error_mm=.1, seat_diameter_loss_mm=.02)
    return review_driver(bolt, mounted, fit, sample(**kw), .005, gap)


def test_worst_depth_and_cover_use_opposite_limits():
    r = check()
    assert r["reasons"] == [] and not r["production_release"]
    assert r["cover_min_mm"] == pytest.approx(2.5)
    assert r["holder_above_mouth_min_mm"] == pytest.approx(1)
    assert r["bit"]["radius_mm"] == pytest.approx(3.665)
    assert check(cover_required_mm=2.5)["reasons"] == ["head_cover_limit"]
    with pytest.raises(ValueError, match="depth"):
        check(depth_error_mm=9)


@pytest.mark.parametrize("length,status", [(2, "blocked"), (3, "contact")])
def test_holder_reach(length, status):
    r = check(exposed_above_head_mm=length)
    assert r["reasons"] == ["holder_path_review"]
    assert r["holder"]["obstacles"][0]["status"] == status


def test_bit_restriction_and_overhanging_neighbor():
    assert check(bit_diameter_mm=10.7)["reasons"] == ["bit_path_review"]
    hit = check(neighbor=True)
    assert hit["reasons"] == ["holder_path_review"]
    row, = hit["holder"]["obstacles"]
    assert row["carrier"] == "cap" and row["first_overlap_mm"] == pytest.approx(12)


def test_gap_expands_radially_and_downwards():
    assert check(gap=.5)["reasons"] == []
    assert check(gap=1)["reasons"] == ["holder_path_review"]
    assert check(gap=.5, bit_diameter_mm=10)["reasons"] == ["bit_path_review"]
