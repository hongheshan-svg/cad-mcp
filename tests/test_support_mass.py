"""Independent cut-volume checks for stepped supports."""
import math

import pytest

from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part


def _part(*features, size=(86, 54, 16), density=7300):
    x, y, z = size
    return resolve_part(PartSpec(
        name="Support", title="支座", part_no="Review", material="45#", material_density_kg_m3=density,
        base=dict(type="extrude", thickness=z, profile=dict(shape="rect", width=x, height=y)),
        features=list(features)))


def _step(face="top", *, width=17, overrun=0):
    return dict(feature="pocket", name="Seat", face=face, depth=3,
                profile=dict(shape="rect", width=width + overrun, height=54 + 2 * overrun,
                             center=[-43 + (width - overrun) / 2, 0]))


def _bevel(*points, size=4):
    return dict(feature="chamfer", name="Corners", edges="points", points=points, size=size)


def _seats(name, positions, diameter, depth, size="M6", face="bottom"):
    return dict(feature="hole", name=name, type="counterbore", face=face, positions=positions, size=size,
                counterbore=dict(diameter=diameter, depth=depth))


@pytest.mark.parametrize("screw,pilot,head,recess,corner,density", [
    ("M4", 4.5, 8, 4.6, 2.5, 2710), ("M8", 9, 15, 8.6, 4.5, 8500),
])
def test_reverse_seats_in_open_step_and_separate_slots(screw, pilot, head, recess, corner, density):
    part = _part(
        _step(),
        dict(feature="hole", name="Slots", type="slot", size="M6", slot_length=11,
             positions=[(x, y) for x in (-12, 22) for y in (-17, 17)]),
        _seats("Post", [(-34.5, y) for y in (-17, 0, 17)], head, recess, screw),
        _seats("Brace", [(-8, 0), (27, 0)], 11, 6.4),
        _bevel((43, -27, 8), (43, 27, 8), size=corner), density=density)
    # The drilled post seats stop at the 13 mm floor. The brace bores span 16 mm.
    post = 3 * math.pi / 4 * (head**2 * recess + pilot**2 * (13 - recess))
    brace = 2 * math.pi / 4 * (11**2 * 6.4 + 6.6**2 * 9.6)
    slots = 4 * (11 * 6.6 + math.pi * 3.3**2) * 16
    expected = (86 * 54 - corner**2) * 16 - 17 * 54 * 3 - slots - post - brace
    assert part.volume_mm3 == pytest.approx(expected, abs=1e-7)
    assert part.mass_kg == pytest.approx(expected * density / 1e9, abs=1e-10)


def test_reduced_upright_corners_and_taps_starting_at_the_floor():
    part = _part(
        dict(feature="pocket", name="End", depth=4,
             profile=dict(shape="rect", width=52, height=48, center=[110.5, 0])),
        _seats("Seats", [(x, 0) for x in (-104, -62, -20, 22, 64)], 11, 8, face="top"),
        dict(feature="hole", name="FaceTaps", type="tapped", size="M6", face="top", at=14,
             positions=[(x, y) for x in (96, 124) for y in (-14, 14)]),
        dict(feature="hole", name="EndTaps", face="left", type="tapped", size="M6", depth=16,
             thread_depth=12, drill_point_angle=118, positions=[(y, 8) for y in (-14, 0, 14)]),
        _bevel((136.5, -24, 7), (136.5, 24, 7), size=3), size=(273, 48, 18))
    seats = 5 * math.pi * (5.5**2 * 8 + 3.3**2 * 10)
    tip = 2.5 / math.tan(math.radians(59))
    taps = math.pi * 2.5**2 * (4 * 14 + 3 * (16 + tip / 3))
    expected = 221 * 48 * 18 + (52 * 48 - 3**2) * 14 - seats - taps
    assert part.volume_mm3 == pytest.approx(expected, abs=1e-7)


@pytest.mark.parametrize("face,z,opposite", [("top", 6.5, "bottom"), ("bottom", 9.5, "top")])
def test_clip_step_overrun_and_keep_full_and_short_prisms_distinct(face, z, opposite):
    part = _part(_step(face, overrun=2), _seats("SeatHole", [(-34.5, 0)], 13, 6, face=opposite),
                 _bevel((-43, 27, z), (43, 27, 8)))
    expected = 86 * 54 * 16 - 17 * 54 * 3 - math.pi * (6.5**2 * 6 + 3.3**2 * 7) - (13 + 16) * 4**2 / 2
    assert part.volume_mm3 == pytest.approx(expected, abs=1e-7)


def test_transposed_step_with_both_full_and_short_corners():
    step = dict(feature="pocket", name="Step", depth=5,
                profile=dict(shape="rect", width=86, height=11, center=[0, 21.5]))
    expected = 86 * (43 * 16 + 11 * 11) - (11 + 16) * 4**2 / 2
    assert _part(step, _bevel((43, 27, 5.5), (-43, -27, 8))).volume_mm3 == pytest.approx(expected)


@pytest.mark.parametrize("step,point", [
    (_step(), (-43, 27, 8)),             # Pre-step midpoint.
    (_step(width=3), (-43, 27, 6.5)),    # Bevel crosses the step wall.
    (_step(), (43, 0, 0)),               # Horizontal edge.
    (_step(), (43, 27, 0)),              # Vertex, not a midpoint.
])
def test_unknown_prisms_keep_previous_estimate(step, point):
    assert _part(step, _bevel(point)).volume_mm3 == _part(step).volume_mm3


def test_slot_end_can_reach_the_chamfer_even_if_the_slot_center_cannot():
    slot = dict(feature="hole", name="Slot", type="slot", size=6, slot_length=14, slot_angle=90,
                positions=[(39, 16)])
    assert _part(_step(), slot, _bevel((43, 27, 8))).volume_mm3 == _part(_step(), slot).volume_mm3


@pytest.mark.parametrize("center,recess", [(-27, 6), (-34.5, 14)])
def test_partial_shank_and_recess_breakthrough_are_not_treated_as_full_shanks(center, recess):
    seat = _seats("Bore", [(center, 0)], 12, recess)
    assert _part(_step(), seat).volume_mm3 == pytest.approx(_part(seat).volume_mm3 - 17 * 54 * 3)


def test_step_tool_overrun_cannot_make_an_open_bore_a_complete_shank():
    bore = dict(feature="hole", name="Open", type="simple", size=6, face="bottom", positions=[(-41.5, 0)])
    assert _part(_step(overrun=4), bore).volume_mm3 == pytest.approx(_part(bore).volume_mm3 - 17 * 54 * 3)
