"""Registered solids only. The upper counterbored block is synthetic."""
import math

import pytest

from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.backed_joint import measure_stack
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.channel_export import _solid
from cadmcp.learn.step_pair import _mounted

pytest.importorskip("OCP")
from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

AXES = [(12, 2), (-12, -2)]


def _block(z, thickness):
    return BRepPrimAPI_MakeBox(gp_Pnt(-30, -15, z), 60, 30, thickness).Shape()


def _cut(body, start, r, length, direction=(0, 0, 1)):
    tool = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(*start), gp_Dir(*direction)), r, length).Shape()
    return _solid(BRepAlgoAPI_Cut(body, tool).Shape())


def _parts(reverse=False, pilot=5, clearance=6.6):
    upper, tapped, backing = _block(-20, 12), _block(-8, 8), _block(0, 7)
    for x, y in AXES:
        upper = _cut(upper, (x, y, -21), clearance/2, 14)
        upper = _cut(upper, (x, y, -12 if reverse else -21), 5.5, 5)
        tapped = _cut(tapped, (x, y, -9), pilot/2, 10)
    return upper, tapped, backing


@pytest.fixture(scope="module")
def stack():
    parts = _parts()
    return tuple(_roundtrip({"Body": p})[0]["Body"] for p in parts)


def test_mating_planes_and_real_cylinders_define_stack_at_each_registered_axis(stack):
    rows = measure_stack(*stack, AXES, 5, 6)
    assert [row["axis_mm"] for row in rows] == AXES
    for row in rows:
        assert row["seat_z_mm"] == -16 and row["recess_mm"] == 4
        assert row["grip_mm"] == 8 and row["tapped_thickness_mm"] == 8 and row["backing_thickness_mm"] == 7
        assert row["head_bore_mm"] == 11 and row["clearance_bore_mm"] == 6.6
        assert row["seat_area_mm2"] == pytest.approx(math.pi*(5.5**2-3.3**2))
        assert row["contact_area_mm2"] == pytest.approx(row["seat_area_mm2"])
        assert row["backing_contact_mm2"] == pytest.approx(math.pi*(3**2-2.5**2))
        assert not row["thread_verified"]


@pytest.mark.parametrize("position,length", [(-1, 9), (5, 3), (3, .2), (-1, 1.1)])
def test_offset_hole_breaking_only_the_edge_of_the_major_diameter_is_not_solid(stack, position, length):
    upper, tapped, backing = stack
    # The axis and the entire pilot diameter are still solid.
    nearby = _cut(backing, (15.2, 2, position), .3, length)
    with pytest.raises(ValueError, match="backing not solid"):
        measure_stack(upper, tapped, nearby, AXES, 5, 6)


def test_transverse_void_inside_backing_and_nearby_but_clear_hole(stack):
    upper, tapped, backing = stack
    broken = _cut(backing, (14.8, -16, 3), .3, 32, (0, 1, 0))
    with pytest.raises(ValueError, match="backing not solid"):
        measure_stack(upper, tapped, broken, AXES, 5, 6)
    clear = _cut(backing, (15.5, 2, -1), .3, 9)
    assert len(measure_stack(upper, tapped, clear, AXES, 5, 6)) == 2


def test_contact_elsewhere_does_not_cover_a_missing_pilot_land_or_seat(stack):
    upper, tapped, backing = stack
    missing = _cut(tapped, (14.75, 2, -9), .125, 10)
    with pytest.raises(ValueError, match="pilot land"):
        measure_stack(upper, missing, backing, AXES, 5, 6)
    broken = _cut(upper, (16.5, 2, -21), .3, 14)
    with pytest.raises(ValueError, match="shoulder"):
        measure_stack(broken, tapped, backing, AXES, 5, 6)


@pytest.mark.parametrize("bad", [dict(reverse=True), dict(pilot=4.8), dict(clearance=6.)])
def test_wrong_counterbore_direction_thread_pilot_or_clearance(bad):
    with pytest.raises(ValueError, match="counterbore"):
        measure_stack(*_parts(**bad), AXES, 5, 6)


def test_interrupted_pilot_and_noncoaxial_receiver_are_rejected(stack):
    upper, tapped, backing = stack
    for bad in (_cut(tapped, (12, -16, -4), .5, 32, (0, 1, 0)),
                _mounted(tapped, translate(.02, 0, 0)[:3])):
        with pytest.raises(ValueError, match="pilot"):
            measure_stack(upper, bad, backing, AXES, 5, 6)


@pytest.mark.parametrize("gap", [-.01, .01])
def test_interference_and_separation_both_fail(stack, gap):
    upper, tapped, backing = stack
    with pytest.raises(ValueError, match="contact"):
        measure_stack(upper, tapped, _mounted(backing, translate(0, 0, gap)[:3]), AXES, 5, 6)


@pytest.mark.parametrize("axes", [[], [AXES[0]]*2, [(float("nan"), 2)], [(1, 2, 3)]])
def test_ambiguous_or_invalid_axis_lists_are_rejected_before_geometry(axes):
    with pytest.raises(ValueError):
        measure_stack(None, None, None, axes, 5, 6)
