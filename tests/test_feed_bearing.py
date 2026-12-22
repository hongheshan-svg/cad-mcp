"""A zero distance at a feeding nest is not necessarily a bearing surface."""
import json
import math

import pytest

from cadmcp.learn.feed_bearing import inspect_bearing
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_change import _cut_shape

pytest.importorskip("OCP")
from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder, BRepPrimAPI_MakePrism, BRepPrimAPI_MakeSphere
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt, gp_Vec


@pytest.fixture
def plate():
    return _box(1, 3, -10, 10, -10, 10)


def test_contact_is_intersection_of_opposing_faces_and_uses_both_uncertainties(plate):
    report = inspect_bearing(plate, _box(0, 1, -2, 4, 1, 12), (2, 0, 4), (.5, 2))
    assert report["supported"] and report["status"] == "supported"
    assert report["area_mm2"] == pytest.approx(54)
    assert report["margin_mm"] == pytest.approx(1.)
    assert len(report["patches"]) == 1
    assert set(report["hull_yz_mm"]) == {(-2., 1.), (4., 1.), (-2., 10.), (4., 10.)}
    assert not report["production_release"] and not report["motion_authorized"]
    json.dumps(report, allow_nan=False)


def test_disconnected_feet_span_the_gap_without_counting_air_as_area(plate):
    fork = _cut_shape(_box(-1, 1, -4, 4, -3, 3), _box(0, 2, -3, 3, -4, 4))
    r = inspect_bearing(plate, fork, (2, 0, 0), (.5, .25))
    assert r["supported"] and len(r["patches"]) == 2
    assert r["area_mm2"] == pytest.approx(12.)
    assert r["margin_mm"] == pytest.approx(2.75)


@pytest.mark.parametrize("error, status", [((.25, .25), "supported"), ((.5, .5), "unresolved"),
                                           ((.5, .51), "blocked")])
def test_diagonal_edge_uses_worst_rectangle_corner_not_bounding_box(plate, error, status):
    wire = BRepBuilderAPI_MakePolygon()
    for y, z in [(0, 0), (6, 0), (0, 6)]:
        wire.Add(gp_Pnt(0, y, z))
    wire.Close()
    face = BRepBuilderAPI_MakeFace(wire.Wire()).Face()
    triangle = BRepPrimAPI_MakePrism(face, gp_Vec(1, 0, 0)).Shape()
    r = inspect_bearing(plate, triangle, (2, 2.5, 2.5), error)
    assert r["status"] == status and r["supported"] == (status == "supported")
    assert r["margin_mm"] == pytest.approx((1-sum(error))/math.sqrt(2))


def test_annular_face_counts_true_area_and_uses_inscribed_chords(plate):
    outer = gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(1, 0, 0))
    inner = gp_Ax2(gp_Pnt(-1, 0, 0), gp_Dir(1, 0, 0))
    ring = _cut_shape(BRepPrimAPI_MakeCylinder(outer, 4, 1).Shape(),
                      BRepPrimAPI_MakeCylinder(inner, 2, 3).Shape())
    r = inspect_bearing(plate, ring, (2, 0, 0), (0, 0))
    assert r["supported"] and r["area_mm2"] == pytest.approx(12*math.pi)
    assert 0 < 4-r["margin_mm"] <= r["chord_error_mm"]+1e-10
    assert not inspect_bearing(plate, ring, (2, 3, 3), (0, 0))["supported"]
    assert not inspect_bearing(plate, ring, (2, 4, 0), (0, 0))["supported"]


@pytest.mark.parametrize("kind", ["edge", "point", "sphere", "side", "gap", "interference"])
def test_zero_area_gap_and_penetration_do_not_prove_bearing(plate, kind):
    supports = {
        "edge": _box(0, 1, 10, 11, -2, 2),
        "point": _box(0, 1, 10, 11, 10, 11),
        "sphere": BRepPrimAPI_MakeSphere(gp_Pnt(0, 0, 0), 1).Shape(),
        "side": _box(1, 3, 10, 11, -4, 4),
        "gap": _box(0, .99999995, -4, 4, -4, 4),
        "interference": _box(0, 1.01, -4, 4, -4, 4),
    }
    r = inspect_bearing(plate, supports[kind], (2, 0, 0), (0, 0))
    assert not r["supported"] and not r["area_mm2"] and r["margin_mm"] is None
    if kind == "interference":
        assert r["reason"] == "penetration" and r["overlap_mm3"] > 0


@pytest.mark.parametrize("error", [(-.1, .1), (0, float("nan")), (1, 2, 3)])
def test_invalid_error_bounds_rejected(plate, error):
    with pytest.raises(ValueError):
        inspect_bearing(plate, _box(0, 1, -2, 2, -2, 2), (2, 0, 0), error)
