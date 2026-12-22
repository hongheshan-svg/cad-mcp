"""Geometric Z-layer checks on independent stepped capsules and round openings."""
import math

import pytest

from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.channel_export import _solid
from cadmcp.learn.recessed_slots import _rectangle, recessed_slots
from cadmcp.learn.step_pair import _mounted, _read

pytest.importorskip("OCP")
from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCP.BRepBuilderAPI import BRepBuilderAPI_MakePolygon
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

from cadmcp.learn.stepped_plate import _slot


def _cut(body, tool):
    return _solid(BRepAlgoAPI_Cut(body, tool).Shape())


def _make(*, top=True, angle=0, second=None, skip_first=False, shift=0., change_pitch=0.):
    body = BRepPrimAPI_MakeBox(80, 65, 12).Shape()
    axis = gp_Ax2(gp_Pnt(64, 15, -1), gp_Dir(0, 0, 1))
    body = _cut(body, BRepPrimAPI_MakeCylinder(axis, 2, 15).Shape())
    body = _cut(body, BRepPrimAPI_MakeCylinder(axis, 4, 3).Shape())
    c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    for i, (x, y) in enumerate(((20, 18), (56, 42))):
        body = _cut(body, _slot((x-5*c, y-5*s), (x+5*c, y+5*s), 2, 12))
        if not i and skip_first:
            continue
        positive, depth = second if i == 1 and second else (top, 5)
        half = (10+change_pitch)/2
        x += shift
        head = _slot((x-half*c, y-half*s), (x+half*c, y+half*s), 4, depth-1)
        if positive:
            head = _mounted(head, translate(0, 0, 13-depth)[:3])
        body = _cut(body, head)
    return body


@pytest.mark.parametrize("top,angle", [(True, 0), (False, 90)])
def test_stepped_through_slots_at_signed_heights_with_round_counterbore(top, angle):
    body = _mounted(_make(top=top, angle=angle), translate(-40, -30, -8)[:3])
    _, raw = _roundtrip({"Plate": body})
    rows = recessed_slots(_read(raw))
    assert rows == [dict(center_mm=xy, angle_deg=angle, pitch_mm=10, slot_width_mm=4, head_width_mm=8,
                         slot_z_mm=[-8, -1] if top else [-3, 4], head_z_mm=[-1, 4] if top else [-8, -3])
                    for xy in [[-20, -12], [16, 12]]]


@pytest.mark.parametrize("change", [dict(shift=.1), dict(change_pitch=.2), dict(angle=45),
                                    dict(second=(False, 5)), dict(second=(True, 4.95)), dict(skip_first=True)])
def test_inconsistent_layers_or_an_undeclared_straight_slot_are_rejected(change):
    with pytest.raises(ValueError):
        recessed_slots(_make(**change))


@pytest.mark.parametrize("z", [4., 10.])
def test_transverse_bore_breaks_slot_wall_but_leaves_both_rims_and_shoulder(z):
    axis = gp_Ax2(gp_Pnt(20, -1, z), gp_Dir(0, 1, 0))
    body = _cut(_make(), BRepPrimAPI_MakeCylinder(axis, .5, 20).Shape())
    with pytest.raises(ValueError, match="incomplete recessed slot wall"):
        recessed_slots(body)


def test_missing_layers_and_nonuniform_stock_are_rejected():
    with pytest.raises(ValueError):
        recessed_slots(BRepPrimAPI_MakeBox(80, 65, 12).Shape())
    step = BRepPrimAPI_MakeBox(gp_Pnt(0, 60, 10), 80, 6, 3).Shape()
    with pytest.raises(ValueError):
        recessed_slots(_cut(_make(), step))
    notch = BRepPrimAPI_MakeBox(gp_Pnt(0, 42, -1), 8, 25, 14).Shape()
    with pytest.raises(ValueError, match="rectangular"):
        recessed_slots(_cut(_make(), notch))


def test_corner_matching_survives_reversed_submicron_x_order_between_faces():
    def outline(z, dx):
        wire = BRepBuilderAPI_MakePolygon()
        for x, y in [(dx, 5), (5, 0), (75, 0), (80, 5), (80, 60), (75, 65), (5, 65), (-dx, 60)]:
            wire.Add(gp_Pnt(x, y, z))
        wire.Close()
        return _rectangle(wire.Wire(), ((0, 0, 0), (80, 65, 12)))

    a, b = outline(0, -1e-11), outline(12, 1e-11)
    assert len(a) == len(b) == 4
    assert all(math.dist(a[key], b[key]) < 1e-9 for key in a)
