"""Headed stop pins, measured on each depth layer and at both axial limits."""
import math

import pytest

from cadmcp.learn.backed_pins import pin_layout
from cadmcp.learn.bench_export import _roundtrip
from cadmcp.learn.captive_pins import captive_layout
from cadmcp.learn.channel_export import _solid
from cadmcp.learn.step_change import _difference
from cadmcp.learn.step_pair import _bounds, _volume

pytest.importorskip("OCP")
from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt


def _box(x, y, z, height):
    return BRepPrimAPI_MakeBox(gp_Pnt(-x, -y, z), 2*x, 2*y, height).Shape()


def _void(body, at, radius, depth, direction=(0, 0, 1)):
    axis = gp_Ax2(gp_Pnt(*at), gp_Dir(*direction))
    tool = BRepPrimAPI_MakeCylinder(axis, radius, depth).Shape()
    return _solid(BRepAlgoAPI_Cut(body, tool).Shape())


def _layout(*, plate=None, upper=None, backing=None, offsets=(0.,), gap=0.):
    if upper is None:
        upper = _box(20, 15, -15, 15)
    if plate is None:
        plate = _box(40, 35, 0, 20)
    if backing is None:
        backing = _box(45, 40, 20, 8)
    sites = [dict(side="+X", offset_mm=y, gap_mm=gap) for y in offsets]
    tapped, _, proof = pin_layout(upper, plate, sites, 8, 10, 16, 2.5, 3, backing=backing)
    return upper, tapped, backing, proof


def _trial(inputs, depth=3.2, bore=11.4):
    return captive_layout(*inputs, 8, 11, 3, depth, 30, 2.5, head_bore_mm=bore, side_margin_mm=3)


@pytest.mark.parametrize("gap", [0., .03])
def test_both_limits_and_sweeps_on_reopened_solids(gap):
    inputs = _layout(offsets=(-8., 8.), gap=gap)
    body, pins, proof = _trial(inputs)
    assert proof["inverse_same_solid"] and proof["backing_verified"] and proof["backing_removal_required"]
    assert proof["insertion_path_checked"] and proof["extraction_path_checked"]
    assert proof["new_manufacture_only"] and not proof["fit_verified"] and not proof["production_release"]
    assert proof["removed_mm3"] == pytest.approx(2*math.pi*(5.7**2-4**2)*3.2)
    assert proof["guide_length_mm"] == pytest.approx(16.8)
    assert proof["projection_range_mm"] == pytest.approx((10., 10.2))
    assert proof["axial_float_mm"] == pytest.approx(.2)
    assert proof["insertion_travel_mm"] == pytest.approx(30.2)
    for site, pin, offset in zip(proof["sites"], pins, (-8., 8.), strict=True):
        assert site["axis_mm"] == pytest.approx((24+gap, offset))
        assert (site["side"], site["offset_mm"], site["gap_mm"]) == ("+X", offset, gap)
        assert site["pin_z_mm"] == pytest.approx((-10., 20.))
        assert tuple(p[2] for p in _bounds(pin)) == pytest.approx(site["pin_z_mm"])
        assert _volume(pin) == pytest.approx(math.pi*(4**2*27+5.5**2*3))
        assert site["forward_pin_z_mm"] == pytest.approx((-10.2, 19.8))
        assert site["shaft_sweep_z_mm"] == pytest.approx((-10.2, 47.))
        assert site["head_sweep_z_mm"] == pytest.approx((16.8, 50.))
        assert site["shoulder_area_mm2"] == pytest.approx(math.pi*(5.5**2-4**2))
        assert site["backing_area_mm2"] == pytest.approx(math.pi*5.5**2)
    models = dict(plate=body, left=pins[0], right=pins[1])
    reopened, _ = _roundtrip(models)
    assert all(_difference(model, reopened[name])["same_solid"] for name, model in models.items())


def test_only_the_recess_layer_needs_full_flange_bore_web():
    # Radius 7.1 mm from axis clears the 6.5 mm shaft envelope but not the
    # 8.2 mm head envelope. The obstruction is harmless on the shaft layer.
    for z in (5., 18.):
        part = _void(_box(40, 35, 0, 20), (31.4, 0, z), .3, 1.)
        inputs = _layout(plate=part)
        if z == 5.:
            assert _trial(inputs)[2]["passed"]
        else:
            with pytest.raises(ValueError, match="counterbore web"):
                _trial(inputs)


def test_flange_overhang_requires_backing_beyond_the_straight_pin():
    backing = _void(_box(45, 40, 20, 8), (29., 0, 19), .2, 2.)
    inputs = _layout(backing=backing)
    with pytest.raises(ValueError, match="solid flange backing"):
        _trial(inputs)


def test_recheck_straight_side_in_last_point_two_mm_of_travel():
    upper = _void(_box(20, 15, -15, 15), (18., 0, -10.1), .06, 4., (1, 0, 0))
    inputs = _layout(upper=upper)
    assert _trial(inputs, depth=3.)[2]["axial_float_mm"] == 0
    with pytest.raises(ValueError, match="maximum pin projection"):
        _trial(inputs)


def test_shaft_web_does_not_prove_shared_head_web():
    inputs = _layout(offsets=(-6.5, 6.5))
    with pytest.raises(ValueError, match="inter-counterbore web"):
        _trial(inputs)


def test_stale_registration_and_impossible_dimensions():
    inputs = _layout()
    for depth, diameter in [(2.99, 11.4), (20., 11.4), (3.2, 10.9), (3.2, float("nan"))]:
        with pytest.raises(ValueError):
            _trial(inputs, depth, diameter)
    inputs[3]["sites"][0]["gap_mm"] = .1
    with pytest.raises(ValueError, match="registered side"):
        _trial(inputs)
    with pytest.raises(ValueError, match="straight pin layout"):
        _trial((*inputs[:3], dict(inputs[3], sites=inputs[3]["sites"]*2)))
