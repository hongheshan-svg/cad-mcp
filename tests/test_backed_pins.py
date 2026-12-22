"""Clearance and nominal contact along the complete projected pin length."""
import math

import pytest

from cadmcp.learn.backed_pins import pin_layout
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.channel_export import _solid
from cadmcp.learn.step_change import _difference
from cadmcp.learn.step_pair import _bounds

pytest.importorskip("OCP")
from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt


def _box(x, y, z, width, length, thickness):
    return BRepPrimAPI_MakeBox(gp_Pnt(x, y, z), width, length, thickness).Shape()


def _drill(shape, origin, radius, depth, direction=(0, 0, 1)):
    axis = gp_Ax2(gp_Pnt(*origin), gp_Dir(*direction))
    return _solid(BRepAlgoAPI_Cut(shape, BRepPrimAPI_MakeCylinder(axis, radius, depth).Shape()).Shape())


@pytest.fixture(scope="module")
def plates():
    return (_box(-20, -15, -15, 40, 30, 15), _box(-40, -35, 0, 80, 70, 12),
            _box(-45, -40, 12, 90, 80, 8))


def _site(side="+X", offset=0, gap=0):
    return dict(side=side, offset_mm=offset, gap_mm=gap)


def test_tangency_and_gap_from_all_sides_and_nominal_sweep(plates):
    upper, plate, backing = plates
    sites = [_site("+X", -9), _site("-X", 9, .2), _site("+Y", -12), _site("-Y", 12, .3)]
    changed, pins, result = pin_layout(upper, plate, sites, 6., 8., 9., 2., 3., backing=backing)
    assert result["passed"] and result["insertion_path_checked"] and result["inverse_same_solid"]
    assert result["backing_verified"] and not result["fit_verified"] and not result["production_release"]
    assert result["removed_mm3"] == pytest.approx(4*math.pi*3**2*12)
    assert result["end_gap_mm"] == 3
    rows = result["sites"]
    assert [r["axis_mm"] for r in rows] == [(23, -9), (-23.2, 9), (-12, 18), (12, -18.3)]
    assert [r["contact_length_mm"] for r in rows] == [8, 0, 8, 0]
    assert [r["side_margin_mm"] for r in rows] == [3, 3, 5, 5]
    for pin, r in zip(pins, rows, strict=True):
        assert tuple(v[2] for v in _bounds(pin)) == pytest.approx((-8, 9))
        assert r["sweep_z_mm"] == (-32, 9) and r["insertion_travel_mm"] == 24
    bodies = {str(i): body for i, body in enumerate([changed, *pins])}
    reopened, _ = _roundtrip(bodies)
    assert all(_difference(body, reopened[k])["same_solid"] for k, body in bodies.items())


def test_broken_side_cannot_be_credited_by_testing_only_top_and_bottom(plates):
    upper, plate, _ = plates
    interrupted = _drill(upper, (15, 0, -4), .5, 7, (1, 0, 0))
    for offset in (0, 4):
        with pytest.raises(ValueError, match="straight side"):
            pin_layout(interrupted, plate, [_site(offset=offset)], 6., 8., 9., 2., 1.)
    # The same side bore outside the working height does not interrupt the contact generator.
    above = _drill(upper, (15, 0, -11), .5, 7, (1, 0, 0))
    _, _, report = pin_layout(above, plate, [_site()], 6., 8., 9., 2., 1.)
    assert not report["backing_verified"] and report["end_gap_mm"] == 3


def test_interior_obstruction_to_radial_web_does_not_reach_the_pin_bore(plates):
    upper, plate, _ = plates
    # Radius 4.7 lies outside the drilled radius but inside the required solid envelope.
    blocked = _drill(plate, (27.7, 0, 10), .2, 1)
    with pytest.raises(ValueError, match="pin web"):
        pin_layout(upper, blocked, [_site()], 6., 8., 9., 2., 1.)
    assert pin_layout(upper, blocked, [_site()], 6., 8., 9., 1.4, 1.)[2]["passed"]


def test_backing_must_obstruct_the_full_pin_diameter(plates):
    upper, plate, backing = plates
    blind = _drill(backing, (25.9, 0, 11), .3, 2)
    with pytest.raises(ValueError, match="solid backing"):
        pin_layout(upper, plate, [_site()], 6., 8., 9., 2., 1., backing=blind)
    with pytest.raises(ValueError, match="does not meet"):
        pin_layout(upper, plate, [_site()], 6., 8., 9., 2., 1., backing=_box(-45, -40, 12.1, 90, 80, 8))


def test_two_pins_share_only_one_web(plates):
    upper, plate, _ = plates
    for pitch in (0., 7.9):
        with pytest.raises(ValueError, match="between pin holes"):
            pin_layout(upper, plate, [_site(), _site(offset=pitch)], 6., 8., 9., 2., 1.)
    assert pin_layout(upper, plate, [_site(), _site(offset=8.)], 6., 8., 9., 2., 1.)[2]["passed"]


@pytest.mark.parametrize("site,projection,insertion", [
    (_site(gap=-.1), 8., 9.), (_site(side="Z"), 8., 9.), (_site(offset=11.1), 8., 9.),
    (_site(), 15.01, 9.), (_site(), 8., 12.), (_site(), 0., 9.), (_site(), 8., float("nan")),
])
def test_impossible_placement_is_rejected(plates, site, projection, insertion):
    with pytest.raises(ValueError):
        pin_layout(*plates[:2], [site], 6., projection, insertion, 2., 1.)
