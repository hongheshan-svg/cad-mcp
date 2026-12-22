"""Validate integral and end-wire evidence independently of solid differences."""
import json
import math

import pytest

pytest.importorskip("OCP")

from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
from OCP.BRepPrimAPI import BRepPrimAPI_MakeRevol
from OCP.gp import gp_Ax1, gp_Dir, gp_Pnt

from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.sector_check import check_sector
from cadmcp.learn.step_pair import _mounted


def revolve(points, radius=10., angle=60., direction=-1):
    wire = BRepBuilderAPI_MakePolygon()
    for x, y in points:
        wire.Add(gp_Pnt(x, y, 0.))
    wire.Close()
    face = BRepBuilderAPI_MakeFace(wire.Wire()).Face()
    axis = gp_Ax1(gp_Pnt(0., -radius, 0.), gp_Dir(direction, 0., 0.))
    return BRepPrimAPI_MakeRevol(face, axis, math.radians(angle)).Shape()


RECT = [(2, -2), (6, -2), (6, 2), (2, 2)]


def test_quarter_annulus_matches_closed_form_with_collinear_split():
    result = check_sector(revolve(RECT, angle=90), [*RECT[:1], (4, -2), *RECT[1:]], 10, 90)
    assert result["passed"] and not result["issues"] and not result["production_release"]
    assert all(face["matched"] for face in result["ends"].values())
    distance = 4*(12**3-8**3)/(3*math.pi*(12**2-8**2))
    for name in ("expected", "measured"):
        stats = result[name]
        assert stats["volume_mm3"] == pytest.approx(80*math.pi)
        assert stats["surface_mm2"] == pytest.approx(32+80*math.pi)
        assert stats["centroid_mm"] == pytest.approx([4, distance-10, -distance])
        assert stats["first_moment_mm4"][0] == pytest.approx(320*math.pi)
        assert stats["bounds_mm"][0] == pytest.approx([2, -10, -12])
        assert stats["bounds_mm"][1] == pytest.approx([6, 2, 0])
    json.dumps(result, allow_nan=False)


def test_concave_asymmetric_section_survives_step_and_reversed_point_order():
    points = [(-90, -18), (-90, 18), (-76, 18), (-76, 15),
              (-85, 15), (-85, 13), (-87, 13), (-87, -12),
              (-85, -12), (-85, -15), (-76, -15), (-76, -18)]
    body = revolve(points, 260)
    saved, _ = _roundtrip({"rail": body})
    reordered = list(reversed(points[3:]+points[:3]))
    result = check_sector(saved["rail"], reordered, 260, 60)
    assert result["passed"] and result["ends"]["end"]["area_mm2"] == pytest.approx(184)
    assert result["measured"]["volume_mm3"] == pytest.approx(50071.75091047)


def test_equal_volume_opposite_rotation_and_translation_fail():
    for body in (revolve(RECT, direction=1), _mounted(revolve(RECT), translate(.05, 0., 0.)[:3])):
        result = check_sector(body, RECT, 10, 60)
        assert not result["passed"] and "volume_mm3" not in result["issues"]
        assert {"centroid_mm", "first_moment_mm4", "bounds_mm", "end_profile"} <= set(result["issues"])


def test_two_notches_move_inward_with_same_volume_first_moment_area_and_bounds():
    def notches(x):
        return [(-6, -2), (6, -2), (6, 2), (x+1, 2), (x+1, 1), (x, 1),
                (x, 2), (-x, 2), (-x, 1), (-x-1, 1), (-x-1, 2), (-6, 2)]

    result = check_sector(revolve(notches(2)), notches(3), 10, 60)
    assert not result["passed"]
    assert result["issues"] == ["start_profile", "end_profile"]


def test_oblique_edges_and_nonzero_angle_less_than_one_degree():
    points = [(0., -4.), (5., -3.), (3., 1.), (-1., 3.)]
    result = check_sector(revolve(points, angle=.5), points, 10, .5)
    assert result["passed"]


@pytest.mark.parametrize("outline,radius,angle", [
    (RECT, 10, 0), (RECT, 10, 91), (RECT, 2, 12), (RECT, 1, 12), (RECT, 10, float("nan")),
    (RECT+RECT[:1], 10, 30), ([(0, 0), (2, 2), (2, 0), (0, 2)], 10, 30),
    ([(0, 0), (1, 0), (2, 0)], 10, 30),
])
def test_rejects_invalid_sector(outline, radius, angle):
    report = check_sector(revolve(RECT), outline, radius, angle)
    assert not report["passed"] and report["issues"] == ["invalid_profile"]
