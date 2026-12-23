"""Planar adjusting link. No desktop CAD, drawing originals or shared state."""
from hashlib import sha256
import math
from types import SimpleNamespace

import pytest

from cadmcp.errors import CadError
from cadmcp.pitch_link import engaged, pose, reach
from cadmcp.policy import Policy


def test_reversal_and_slope_in_both_frames():
    pin, anchor = (-55, 90), (16, 90)
    curve = reach((0, 0), pin, anchor, (-45, 45), (20, 115), (11, 35), 1, 16)
    lo, hi = curve["span_range_mm"]
    assert lo == pytest.approx(math.hypot(*pin)-math.hypot(*anchor))
    assert hi == pytest.approx(135.30411207)
    assert curve["extra_rod_band_mm"] == pytest.approx(hi-86)
    assert curve["engagement_from_zero_deg"] == pytest.approx([-45, 9.68194329])
    assert not curve["covers_engagement"]
    t, = curve["dead_centres_deg"]
    assert -42 < t < -41
    assert pose((0, 0), pin, anchor, t)["dspan_mm_per_rad"] == pytest.approx(0)
    assert pose((0, 0), pin, anchor, 0)["dspan_mm_per_rad"] == pytest.approx(90)
    assert engaged(71, curve) == 22 and engaged(hi, curve) == 0


def test_both_ends_inside_does_not_bridge_interior_loss():
    # The shortest span occurs inside the negative branch.
    theta = math.radians(-30)
    fixed = (11*math.cos(theta), 11*math.sin(theta))
    report = reach((0, 0), (10, 0), fixed, (-60, 60), (5, 50), (1, 4), .1, 1)
    assert report["dead_centres_deg"] == pytest.approx([-30.])
    assert report["short_span_deficit_mm"] == pytest.approx(1.2)
    assert -30 < report["engagement_from_zero_deg"][0] < 0
    assert report["engagement_from_zero_deg"][1] == 60
    for end in (-60, 0, 60):
        assert engaged(pose((0, 0), (10, 0), fixed, end)["span_mm"], report) >= 1


def test_opposite_collinear_extremum_and_missing_zero():
    result = reach((0, 0), (5, 0), (-10, 0), (-45, 45), (2, 17), (1, 6), .5, 2)
    assert result["dead_centres_deg"] == [0.]
    assert result["engagement_from_zero_deg"] is None
    assert result["span_range_mm"][1] == 15


@pytest.mark.parametrize("pin,anchor", [((0, 0), (1, 0)), ((1, 0), (0, 0)), ((1, 0), (1, 0))])
def test_degenerate_axes(pin, anchor):
    with pytest.raises(ValueError):
        reach((0, 0), pin, anchor, (-60, 60), (1, 40), (1, 8), .5, 2)


def test_moving_pin_must_reach_both_bearings():
    pytest.importorskip("OCP")
    from cadmcp.learn.pitch_link import _pin
    from cadmcp.learn.step_access import _cylinder
    from cadmcp.learn.step_change import _cut_solids

    def cyl(r, a, b):
        return _cylinder((0, 0, 0), (1, 0, 0), r, a, b)

    one, = _cut_solids(cyl(6, -8, -2), cyl(4, -9, 0))
    two, = _cut_solids(cyl(6, -2, 5), cyl(4, -5, 7))
    shapes = dict(fork=one, eye=two, pin=cyl(3.9, -7, -2))
    with pytest.raises(ValueError, match="reach"):
        _pin(shapes, (0, 0), 8, ("fork", "eye"), ("pin",))
    shapes["pin"] = cyl(3.9, -7, 3)
    assert _pin(shapes, (0, 0), 8, ("fork", "eye"), ("pin",)) == [7.8]


def test_two_rows_and_gap_are_measured():
    pytest.importorskip("OCP")
    from cadmcp.learn.pitch_link import _mount
    from cadmcp.learn.slot_bridge import _box
    from cadmcp.learn.step_access import _cylinder
    from cadmcp.learn.step_change import _cut_solids

    def plate(y, z, diameter, pitch):
        piece = _box(-30, 30, -10, 10, z, z+4)
        for x in (-pitch/2, pitch/2):
            piece, = _cut_solids(piece, _cylinder((x, y, 0), (0, 0, 1), diameter/2, z-1, z+5))
        return piece

    q = SimpleNamespace(seat="base", fixed_yz_mm=(0, -10), anchor_clearance_bore_mm=8,
                        seat_pilot_mm=6, seat_row_y_mm=3)
    shapes = dict(anchor=plate(0, -9, 8, 30), base=plate(3, -2, 6, 30))
    assert _mount(shapes, q)["trial_shift_mm"] == pytest.approx([0, 3, 3])
    shapes["base"] = plate(3, -2, 6, 34)
    with pytest.raises(ValueError, match="pitch"):
        _mount(shapes, q)
