"""Synthetic circular slots; no project drawings or customer files required."""
import json
import math

import pytest

pytest.importorskip("OCP")

from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakeWire
from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
from OCP.GC import GC_MakeArcOfCircle
from OCP.gp import gp_Pnt, gp_Vec

from cadmcp.learn.arc_slot import inspect_arc_slots
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.channel_export import _solid
from cadmcp.learn.slot_bridge import _box
from cadmcp.learn.step_access import _cylinder
from cadmcp.learn.step_pair import _mounted


def plate():
    return _box(-22, 22, -22, 22, 0, 9)


def tool(start=165., end=215., bottom=-1., top=10., split=False, bad_cap=False):
    def pt(theta, radius=12, tangent=0.):
        c, s = math.cos(theta), math.sin(theta)
        return gp_Pnt(2+radius*c-tangent*s, -1+radius*s+tangent*c, bottom)

    wire = BRepBuilderAPI_MakeWire()

    def add(a, mid, b):
        wire.Add(BRepBuilderAPI_MakeEdge(GC_MakeArcOfCircle(a, mid, b).Value()).Edge())

    a, b = map(math.radians, (start, end))
    mid = (a+b)/2
    if split:
        add(pt(a, 13.5), pt((a+mid)/2, 13.5), pt(mid, 13.5))
        add(pt(mid, 13.5), pt((b+mid)/2, 13.5), pt(b, 13.5))
    else:
        add(pt(a, 13.5), pt(mid, 13.5), pt(b, 13.5))
    add(pt(b, 13.5), pt(b, 12, 1 if bad_cap else 1.5), pt(b, 10.5))
    add(pt(b, 10.5), pt(mid, 10.5), pt(a, 10.5))
    add(pt(a, 10.5), pt(a, 12, -1.5), pt(a, 13.5))
    face = BRepBuilderAPI_MakeFace(wire.Wire()).Face()
    return BRepPrimAPI_MakePrism(face, gp_Vec(0, 0, top-bottom)).Shape()


def cut(stock, cutter):
    return _solid(BRepAlgoAPI_Cut(stock, cutter).Shape())


def test_split_arcs_and_angle_wrap_on_reopened_step():
    body = cut(plate(), tool(split=True))
    _, raw = _roundtrip({"body": body})
    result = inspect_arc_slots(raw)
    assert result["axis"] == "Z" and result["plane_axes"] == "XY"
    assert result["extra_shells"] == 0 and result["unresolved"] == []
    slot, = result["slots"]
    assert slot["center_mm"] == pytest.approx([2, -1])
    assert slot["span_mm"] == pytest.approx([0, 9])
    assert slot["depth_mm"] == pytest.approx(9) and slot["through"]
    assert slot["radius_mm"] == pytest.approx(12)
    assert slot["width_mm"] == pytest.approx(3)
    assert slot["inner_radius_mm"] == pytest.approx(10.5)
    assert slot["outer_radius_mm"] == pytest.approx(13.5)
    assert slot["end_radius_mm"] == pytest.approx(1.5)
    assert slot["start_deg"] == pytest.approx(165)
    assert slot["end_deg"] == pytest.approx(215)
    assert slot["sweep_deg"] == pytest.approx(50)
    for angle, p in zip((165, 215), slot["end_centers_mm"], strict=True):
        a = math.radians(angle)
        assert p == pytest.approx([2+12*math.cos(a), -1+12*math.sin(a)])
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("axis,axes,order", [("X", "YZ", (2, 0, 1)), ("Y", "ZX", (1, 2, 0))])
def test_right_handed_axis_projection(axis, axes, order):
    body = cut(plate(), tool(-60, -10))
    rotation = [[float(i == j) for i in range(3)]+[0.] for j in order]
    body = _mounted(body, rotation)
    assert not inspect_arc_slots(body)["slots"]
    result = inspect_arc_slots(body, axis)
    slot, = result["slots"]
    assert result["plane_axes"] == axes
    assert slot["start_deg"] == pytest.approx(-60) and slot["end_deg"] == pytest.approx(-10)


def test_boss_blind_and_two_sided_blind_do_not_make_a_through_slot():
    boss = BRepAlgoAPI_Fuse(plate(), tool(bottom=8, top=15)).Shape()
    blind = cut(plate(), tool(bottom=5))
    opposed = cut(blind, tool(top=4.9))
    for body in (boss, blind, opposed):
        result = inspect_arc_slots(body)
        assert not result["slots"] and result["unresolved"]


def test_equal_pitched_round_holes_and_wrong_end_radius_excluded():
    body = cut(plate(), tool(bad_cap=True))
    for angle in (-40, -20, 0, 20, 40):
        a = math.radians(angle)
        body = cut(body, _cylinder((2+12*math.cos(a), -1+12*math.sin(a), 0), (0, 0, 1), 1.5, -1, 10))
    assert inspect_arc_slots(body)["slots"] == []


def test_cross_drill_breaks_wall_despite_identical_mouths():
    body = cut(plate(), tool(-25, 25))
    interrupted = cut(body, _cylinder((0, -1, 4), (1, 0, 0), .5, 0, 24))
    result = inspect_arc_slots(interrupted)
    assert not result["slots"] and result["unresolved"]


def test_solid_bridge_past_the_second_mouth_obstructs_full_axial_passage():
    stock = BRepAlgoAPI_Fuse(plate(), _box(20, 22, -8, 8, 8, 16)).Shape()
    stock = BRepAlgoAPI_Fuse(stock, _box(10, 22, -8, 8, 14, 16)).Shape()
    result = inspect_arc_slots(cut(stock, tool(-25, 25)))
    assert not result["slots"] and result["unresolved"]


def test_compound_reports_detached_reference_shells_and_rejects_a_second_solid():
    from OCP.BRep import BRep_Builder
    from OCP.TopAbs import TopAbs_SHELL
    from OCP.TopoDS import TopoDS_Compound
    from cadmcp.learn.locator_walls import _items

    assembly, builder = TopoDS_Compound(), BRep_Builder()
    builder.MakeCompound(assembly)
    builder.Add(assembly, cut(plate(), tool()))
    builder.Add(assembly, next(_items(plate(), TopAbs_SHELL, "Shell")))
    result = inspect_arc_slots(assembly)
    assert result["extra_shells"] == 1 and len(result["slots"]) == 1
    builder.Add(assembly, plate())
    with pytest.raises(ValueError, match="single solid"):
        inspect_arc_slots(assembly)
