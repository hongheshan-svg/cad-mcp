"""Two good endpoint seats alone never prove a continuously supported advance."""
import json

import pytest

from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.feed_advance import inspect_slide
from cadmcp.learn.feed_bearing import inspect_bearing
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_change import _cut_shape
from cadmcp.learn.step_pair import _mounted

pytest.importorskip("OCP")
from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse
from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt


@pytest.fixture
def seat():
    return _box(-2, 0, -4, 4, -1, 11)


def _advance(plate, travel=8.):
    return inspect_slide(_box(0, 2, -2, 2, 0, 2), plate, travel, (1., 0., 1.), (.2, .1))


def test_strip_clips_overhang_and_center_moves_with_the_part():
    result = inspect_slide(_box(0, 2, -2, 2, 2, 8), _box(-2, 0, -4, 4, 0, 10),
                           3., (1., 0., 5.), (.2, .25))
    assert result["supported"] and result["status"] == "supported"
    assert result["start"]["area_mm2"] == pytest.approx(24.)
    assert result["end"]["center_yz_mm"] == [0., 8.]
    assert result["area_mm2"] == pytest.approx(20.)
    assert result["margin_mm"] == pytest.approx(1.75)
    assert result["common_support"]["patches"][0]["bounds_mm"][1][2] == pytest.approx(7.)
    assert result["sweep"]["relative_mm"] == [0., 0., -3.]
    assert not result["motion_authorized"] and not result["production_release"]
    json.dumps(result, allow_nan=False)


def test_cross_groove_cannot_be_bridged_by_endpoint_intersection(seat):
    plate = _cut_shape(seat, _box(-1, 1, -5, 5, 3, 7))
    report = _advance(plate)
    assert report["start"]["supported"] and report["end"]["supported"]
    assert report["sweep"]["status"] == "no_nominal_overlap"
    assert not report["supported"] and report["reason"] == "no_continuous_support_strip"
    at_mid = _mounted(_box(0, 2, -2, 2, 0, 2), translate(0., 0., 4.)[:3])
    assert not inspect_bearing(at_mid, plate, (1., 0., 5.), (.2, .1))["supported"]


def test_raised_obstruction_is_detected_between_two_good_seats(seat):
    raised = BRepAlgoAPI_Fuse(seat, _box(-1, .5, -1, 1, 4, 6)).Shape()
    result = _advance(raised)
    assert result["start"]["supported"] and result["end"]["supported"]
    assert result["status"] == "blocked" and result["reason"] == "penetration"
    assert result["sweep"]["at"] == "sweep" and not result["supported"]


def test_inner_wire_reduces_credit_to_two_continuous_rails(seat):
    axis = gp_Ax2(gp_Pnt(-3, 0, 5), gp_Dir(1, 0, 0))
    bore = BRepPrimAPI_MakeCylinder(axis, 1.5, 4).Shape()
    report = _advance(_cut_shape(seat, bore))
    assert report["supported"] and report["area_mm2"] == pytest.approx(2.)
    assert report["margin_mm"] == pytest.approx(.9)
    assert len(report["common_support"]["patches"]) == 2
    assert report["start"]["area_mm2"] == report["end"]["area_mm2"] == pytest.approx(8.)


def test_continuous_rail_on_only_one_side_does_not_cover_the_center(seat):
    plate = _cut_shape(seat, _box(-1., 1., -1., 3., 3., 7.))
    report = _advance(plate)
    assert report["start"]["supported"] and report["end"]["supported"]
    assert report["status"] == "unresolved" and report["reason"] == "insufficient_common_hull"
    assert report["margin_mm"] < 0 and report["area_mm2"] > 0


@pytest.mark.parametrize("bad", [0., -1., True, float("nan")])
def test_advance_only_accepts_positive_finite_travel(seat, bad):
    with pytest.raises(ValueError):
        _advance(seat, bad)
