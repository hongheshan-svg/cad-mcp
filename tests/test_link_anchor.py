"""Offline +Z installation through the anchor, without assuming solid stock."""
import json
import math

import pytest

from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.backed_joint import _gauge
from cadmcp.learn.channel_export import _solid
from cadmcp.learn.link_anchor import inspect_anchor
from cadmcp.learn.step_pair import _mounted

pytest.importorskip("OCP")
from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
from OCP.gp import gp_Pnt


def _box(z, h):
    return BRepPrimAPI_MakeBox(gp_Pnt(-24, -10, z), 48, 20, h).Shape()


def _hole(body, axis, diameter, lo, hi):
    return _solid(BRepAlgoAPI_Cut(body, _gauge(axis, diameter, lo, hi)).Shape())


def _seat(x=12, start=-1):
    body = _box(0, 10)
    for site in (-12, x):
        body = _hole(body, (site, 0), 5, start, 11)
    return body


def _anchor(reverse=False):
    body = _box(-12, 12)
    for site in (-12, 12):
        body = _hole(body, (site, 0), 6.6, -13, 1)
        recess = (-7, 1) if reverse else (-13, -5)
        body = _hole(body, (site, 0), 11, *recess)
    return body


@pytest.fixture(scope="module")
def pair():
    return _seat(), _anchor()


def _inspect(seat, anchor, **changes):
    params = dict(row_y_mm=0, pilot_mm=5, clearance_bore_mm=6.6, shank_mm=6,
                  head_diameter_mm=10, head_height_mm=6, tool_diameter_mm=8)
    return inspect_anchor(seat, anchor, **(params | changes))


def test_two_separate_states_and_net_area(pair):
    seat, anchor = pair
    original = _mounted(anchor, translate(1, -3, -4)[:3])
    first = _inspect(seat, original, align=False)
    assert not first["passed"] and first["contact_area_mm2"] == 0
    assert {"axis_mismatch", "no_contact"} <= set(first["issues"])
    assert first["plane_gap_mm"] == 4
    assert first["rows"][0]["centre_offset_mm"] == pytest.approx(math.sqrt(10))
    result = _inspect(seat, original)
    json.dumps(result, allow_nan=False)
    assert result["passed"] and not result["production_release"] and not result["thread_verified"]
    assert not result["strength_verified"] and not result["surroundings_checked"]
    assert result["shift_mm"] == [-1, 3, 4]
    assert result["contact_area_mm2"] == pytest.approx(48*20-2*math.pi*3.3**2)
    assert len(result["rows"]) == 2
    for row in result["rows"]:
        assert row["interface_ring_mm2"] == pytest.approx(math.pi*(5**2-3.3**2))
        assert row["shank_gap_mm"] == pytest.approx(.3)
        assert row["head_recess_mm"] == 1 and row["grip_mm"] == 5
        assert row["tool_gap_mm"] == pytest.approx(1.5)
        assert row["pilot_depth_mm"] == 10


def test_total_area_does_not_prove_local_ring(pair):
    seat, anchor = pair
    # A nearby port leaves the tapped bore intact and clips only one head projection.
    revised = _hole(seat, (16.6, 0), .4, -1, 11)
    r = _inspect(revised, anchor)
    assert not r["passed"] and r["issues"] == ["incomplete_interface_ring"]
    assert r["contact_area_mm2"] > 800 and not r["rows"][0]["issues"]
    row = r["rows"][1]
    assert row["ring_area_mm2"]-row["interface_ring_mm2"] == pytest.approx(math.pi*.2**2)


def test_hidden_missing_material_inside_nominal_thread_envelope(pair):
    seat, anchor = pair
    # The Ø5 pilot and entire Ø10 projected ring remain intact.
    port = _hole(seat, (14.8, 0), .2, 2, 11)
    r = _inspect(port, anchor)
    assert not r["passed"] and r["issues"] == ["incomplete_pilot_land"]
    assert not r["rows"][0]["issues"]


@pytest.mark.parametrize("override,expected", [
    ({"head_diameter_mm": 11.1}, "head_blocked"),
    ({"shank_mm": 6.6}, "shank_blocked"),
    ({"head_height_mm": 7.1}, "head_protrudes"),
    ({"head_diameter_mm": 6.5}, "no_head_bearing"),
    ({"tool_diameter_mm": 11.2}, "tool_blocked"),
])
def test_axial_and_radial_limits(pair, override, expected):
    result = _inspect(*pair, **override)
    assert not result["passed"] and expected in result["issues"]


def test_access_can_be_obstructed_below_the_counterbore(pair):
    seat, anchor = pair
    leg = BRepPrimAPI_MakeBox(gp_Pnt(20, -2, -21), 2, 4, 10).Shape()
    lip = BRepPrimAPI_MakeBox(gp_Pnt(15, -2, -21), 6, 4, 2).Shape()
    blocked = _solid(BRepAlgoAPI_Fuse(anchor, BRepAlgoAPI_Fuse(leg, lip).Shape()).Shape())
    r = _inspect(seat, blocked)
    assert not r["passed"] and not r["rows"][0]["issues"]
    row = r["rows"][1]
    assert row["tool_overlap_mm3"] > 0 and row["head_overlap_mm3"] > 0
    assert {"tool_blocked", "head_blocked"} <= set(row["issues"])


def test_unregistered_geometry_is_rejected(pair):
    seat, anchor = pair
    for bad in [_seat(x=13), _seat(start=1), _hole(seat, (0, 0), 5, -1, 11)]:
        with pytest.raises(ValueError):
            _inspect(bad, anchor)
    with pytest.raises(ValueError):
        _inspect(seat, _anchor(reverse=True))
    with pytest.raises(ValueError):
        _inspect(seat, _mounted(anchor, translate(0, 0, 1)[:3]), align=False)
    for bad in ({"tool_diameter_mm": math.nan}, {"head_height_mm": -1}, {"align": 1}):
        with pytest.raises(ValueError):
            _inspect(*pair, **bad)
