"""Independent cuts in single solids, with local stock heights and opposed drills."""
import math

import pytest

from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.channel_export import _solid
from cadmcp.learn.plate_bore_map import plate_bore_map

pytest.importorskip("OCP")
from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt


def _box(x=0, y=0, z=0, a=60, b=20, c=12):
    return BRepPrimAPI_MakeBox(gp_Pnt(x, y, z), a, b, c).Shape()


def _tool(x, z, end, r=2, tip=None, *, y=10):
    axis = gp_Ax2(gp_Pnt(x, y, z), gp_Dir(0, 0, 1 if end > z else -1))
    if tip is not None:
        return BRepPrimAPI_MakeCone(axis, r, tip, abs(end-z)).Shape()
    return BRepPrimAPI_MakeCylinder(axis, r, abs(end-z)).Shape()


def _cut(*tools):
    solid = _box()
    for tool in tools:
        solid = _solid(BRepAlgoAPI_Cut(solid, tool).Shape())
    return solid


def test_local_thickness_and_open_edge_on_reopened_step():
    # A shallow step shortens the first bore. The fourth cut rounds an open edge.
    solid = _cut(_box(-1, -1, 9, 22, 22, 5), _tool(8, -1, 14), _tool(32, -1, 14), _tool(60, -1, 14))
    report = plate_bore_map(_roundtrip({"Local": solid})[1])
    assert report["passed"] and not report["thread_verified"] and not report["production_release"]
    assert not report["slots"]
    assert [(r["center_mm"], r["span_mm"], r["through"]) for r in report["bores"]] == [
        ((8, 10), (0, 9), True), ((32, 10), (0, 12), True)]


def test_flat_bottom_drill_point_and_single_counterbore():
    tip = 2/math.tan(math.radians(59))
    solid = _cut(_tool(8, 13, 4), _tool(8, 4, 4-tip, 2, 0), _tool(8, 13, 10, 4),
                 _tool(22, -1, 6), _tool(36, -1, 13), _tool(36, -1, 3, 3.5),
                 _tool(51, -1, 5), _tool(51, 5, 5+tip, 2, 0))
    report = plate_bore_map(_roundtrip({"Plate": solid})[1])
    assert report["passed"], report["unresolved"]
    top, flat, through, lower = report["bores"]
    assert top["kind"] == "counterbore" and top["counterbore_mm"] == (8, 2)
    assert not top["through"] and top["diameter_mm"] == 4 and top["depth_mm"] == 8
    assert top["span_mm"] == pytest.approx((4-tip, 12))
    assert top["drill_point_angle_deg"] == pytest.approx(118)
    assert top["drill_point_depth_mm"] == pytest.approx(tip)
    assert not flat["through"] and flat["face"] == "bottom" and flat["depth_mm"] == 6
    assert flat["drill_point_angle_deg"] is None and flat["drill_point_depth_mm"] == 0
    assert through["through"] and through["face"] == "bottom" and through["counterbore_mm"] == (7, 3)
    assert lower["face"] == "bottom" and lower["depth_mm"] == 5
    assert lower["span_mm"] == pytest.approx((0, 5+tip))
    assert lower["drill_point_angle_deg"] == pytest.approx(118)


def test_opposed_blind_holes_are_two_sites_not_a_through_bore():
    result = plate_bore_map(_cut(_tool(20, -1, 5), _tool(20, 13, 5.5)))
    assert result["passed"]
    assert [(r["face"], r["through"], r["span_mm"]) for r in result["bores"]] == [
        ("bottom", False, (0, 5)), ("top", False, (5.5, 12))]


def test_local_entrance_height_and_two_unsupported_bottoms_stay_separate():
    # A clipped cone ends in a flat of nonzero diameter. A stepped opening
    # with two shoulders must not be reinterpreted as a single counterbore.
    solid = _cut(_box(-1, -1, 9, 22, 22, 5), _tool(8, 13, 3),
                 _tool(30, 13, 5), _tool(30, 5, 4, 2, 1),
                 _tool(46, -1, 13), _tool(46, 13, 8, 3), _tool(46, 13, 10, 4))
    result = plate_bore_map(solid)
    assert not result["passed"]
    row, = result["bores"]
    assert not row["through"] and row["span_mm"] == (3, 9) and row["depth_mm"] == 6
    assert {r["center_mm"] for r in result["unresolved"]} == {(30, 10), (46, 10)}


def test_two_opposing_slot_wires_measure_center_distance_and_total_length():
    solid = _cut(_tool(10, -1, 13, y=6), _tool(10, -1, 13, y=14), _box(8, 6, -1, 4, 8, 14))
    result = plate_bore_map(solid)
    assert result["passed"] and not result["bores"]
    row, = result["slots"]
    assert row["center_mm"] == pytest.approx((10, 10)) and row["span_mm"] == pytest.approx((0, 12))
    assert (row["angle_deg"], row["width_mm"], row["center_distance_mm"], row["length_mm"]) == (90, 4, 8, 12)


def test_countersink_incomplete_wall_and_blind_slot_cannot_become_simple_bores():
    side = gp_Ax2(gp_Pnt(30, -1, 6), gp_Dir(0, 1, 0))
    solid = _cut(_tool(10, -1, 13), _tool(10, 10, 13, 2, 5), _tool(30, -1, 13),
                 BRepPrimAPI_MakeCylinder(side, 1, 22).Shape(),
                 _tool(44, 4, 13), _tool(53, 4, 13), _box(44, 8, 4, 9, 4, 9))
    report = plate_bore_map(solid)
    assert not report["passed"] and not report["bores"] and not report["slots"]
    issues = {r["reason"] for r in report["unresolved"]}
    assert {"unmatched_round_opening", "unsupported_bore_ends", "unverified_slot"} <= issues
