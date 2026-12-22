"""Independent rod errors and signed plate travel through round-ended slots."""
import math
from itertools import product

import pytest
from pydantic import ValidationError

from cadmcp.slot_pattern_motion import SlotPatternMotion, plan_slot_pattern_motion


def slot(name="A", angle=0, offset=(0, 0), **updates):
    return dict(name=name, angle_deg=angle, width_min_mm=6.6, pitch_min_mm=10, rod_max_mm=6,
                rod_minus_slot_mm=offset, position_error_mm=0, clearance_mm=0) | updates


def run(*slots, directions=((1, 0),)):
    return plan_slot_pattern_motion(SlotPatternMotion(basis="合成试算", slots=slots, directions=directions))


def test_stop_and_inclined_head_edge_reduce_rod_only_interval():
    q = SlotPatternMotion(basis="two edges", slots=[slot()],
                          boundaries=dict(edge=dict(opening_xy=[3, 4], gap_mm=.7, reserve_mm=.1),
                                          stop=dict(opening_xy=[-2, 0], gap_mm=.5, reserve_mm=0)),
                          directions=[(1, 0), (-3, 0)])
    a, b = plan_slot_pattern_motion(q)["directions"]
    assert a["slot_only_mm"] == [-5.3, 5.3]
    assert a["interval_mm"] == [-1., .5] and b["interval_mm"] == [-.5, 1.]
    assert a["lower_boundaries"] == b["upper_boundaries"] == ["edge"]
    assert a["upper_boundaries"] == b["lower_boundaries"] == ["stop"]
    assert not a["lower_slots"] and not a["upper_slots"]


def test_closed_zero_parallel_and_conflicting_edges():
    args = dict(basis="edge", slots=[slot()], directions=[(0, 1), (1, 0)])
    edge = dict(opening_xy=[1, 0], gap_mm=0., reserve_mm=.1)
    q = SlotPatternMotion(**args, boundaries=dict(edge=edge))
    a, b = plan_slot_pattern_motion(q)["directions"]
    assert a["reason"] == "parallel_boundary" and a["blocked_by"] == "edge"
    assert b["interval_mm"] == [.1, 5.3] and not b["zero_feasible"]
    q = SlotPatternMotion(**args, boundaries=dict(edge=edge, stop=dict(edge, opening_xy=[-1, 0])))
    assert plan_slot_pattern_motion(q)["directions"][1]["reason"] == "boundary_conflict"
    with pytest.raises(ValidationError):
        SlotPatternMotion(**args, boundaries=dict(edge=dict(edge, opening_xy=[0, 0])))


def test_orthogonal_slot_pairs_limit_each_other_and_report_ties():
    opts = dict(position_error_mm=.1, clearance_mm=.1)
    horizontal = [slot(name, 0, (0, .025), **opts) for name in ("H1", "H2")]
    vertical = [slot(name, 90, (-.03, 0), **opts) for name in ("V1", "V2")]
    result = run(*horizontal, *vertical, directions=[(8, 0), (0, 3), (1, 1)])
    assert result["geometry_only"] and result["zero_feasible"]
    assert not result["motion_authorized"]
    assert not result["production_release"] and not result["purchase_authorized"]
    x, y, diagonal = result["directions"]
    assert x["unit_xy"] == [1, 0]
    assert x["interval_mm"] == pytest.approx([-.13, .07])
    assert x["lower_slots"] == x["upper_slots"] == ["V1", "V2"]
    assert y["interval_mm"] == pytest.approx([-.075, .125])
    assert y["lower_slots"] == y["upper_slots"] == ["H1", "H2"]
    assert diagonal["interval_mm"] == pytest.approx([-.075*math.sqrt(2), .07*math.sqrt(2)])
    assert diagonal["lower_slots"] == ["H1", "H2"]
    assert diagonal["upper_slots"] == ["V1", "V2"]


def test_slicing_a_circle_does_not_admit_the_corner_of_its_bounding_box():
    x, y, diag = run(slot(pitch_min_mm=0, angle=17), directions=[(1, 0), (0, 1), (3, 4)])["directions"]
    assert x["interval_mm"] == y["interval_mm"] == diag["interval_mm"] == [-.3, .3]
    assert diag["unit_xy"] == [.6, .8]
    assert not run(slot(pitch_min_mm=0, offset=(.29, .29)))["zero_feasible"]


def test_direction_reversal_with_off_center_rod_and_rounded_end():
    plus, minus = run(slot(offset=(2, .18)), directions=[(4, 0), (-.5, 0)])["directions"]
    assert plus["interval_mm"] == [-3.24, 7.24]
    assert minus["interval_mm"] == [-7.24, 3.24]
    # A fixed offset can be corrected along the queried line even though the
    # installed zero position is blocked.
    result = run(slot(offset=(6, 0)), directions=[(1, 0), (0, 1)])
    assert not result["zero_feasible"]
    assert result["directions"][0]["interval_mm"] == [.7, 11.3]
    assert result["directions"][1]["infeasible_slots"] == ["A"]


def test_zero_radius_parallel_and_transverse_paths():
    s = slot(angle=45, clearance_mm=.3)
    along, across = run(s, directions=[(1, 1), (1, -1)])["directions"]
    assert along["interval_mm"] == [-5, 5]
    assert across["interval_mm"] == [0, 0] and across["zero_feasible"]
    for invalid in [dict(position_error_mm=[0, 1e-8]), dict(clearance_mm=.3000000001)]:
        row, = run(s | invalid)["directions"]
        assert row["interval_mm"] is None and row["infeasible_slots"] == ["A"]


def test_position_box_corners_are_rotated_as_correlated_pairs():
    # At 45 degrees, the largest along-axis error has zero transverse
    # component. Applying both projected maxima at once loses real travel.
    s = slot(angle=45, position_error_mm=.2)
    row, = run(s, directions=[(1, 1)])["directions"]
    half = 5 + .3 - math.sqrt(2)*.2
    assert row["interval_mm"] == pytest.approx([-half, half])
    # Crossing the full error box cannot be avoided by extending the slot.
    blocked = s | dict(position_error_mm=.22, pitch_min_mm=1000)
    assert run(blocked)["directions"][0]["interval_mm"] is None


def test_tangent_and_just_outside_are_distinct():
    disk = slot(angle=23, width_min_mm=7, pitch_min_mm=0, offset=(.3, .4))
    result = run(disk, directions=[(4, -3), (0, 1), (1, 1)])
    assert result["zero_feasible"]
    assert result["directions"][0]["interval_mm"] == [0, 0]
    assert result["directions"][1]["interval_mm"] == [0, .8]
    outside = disk | dict(rod_minus_slot_mm=(.3000000001, .4))
    assert run(outside, directions=[(4, -3)])["directions"][0]["interval_mm"] is None


def test_disjoint_slot_limits_and_single_contact():
    first = slot("left", offset=(-5.3, 0))
    second = slot("right", offset=(5.3, 0))
    row, = run(first, second)["directions"]
    assert row["interval_mm"] == [0, 0] and row["zero_feasible"]
    row, = run(first, second | dict(rod_minus_slot_mm=(5.31, 0)))["directions"]
    assert row["reason"] == "disjoint_intervals" and row["interval_mm"] is None
    assert row["infeasible_slots"] == []
    assert row["lower_slots"] == ["right"] and row["upper_slots"] == ["left"]


@pytest.mark.parametrize("angle", [-162.5, 17.5, 89.999, 90, -90, 125.6, 257.25])
@pytest.mark.parametrize("direction", [(1, 0), (1, 2), (-.3, .08)])
def test_oblique_limits_against_distance_to_segment(angle, direction):
    # Direct distance checks in XY, independently of the interval calculation.
    s = slot(angle=angle, offset=(.04, -.03), position_error_mm=(.11, .05), clearance_mm=.02)
    row, = run(s, directions=[direction])["directions"]
    dx, dy = row["unit_xy"]
    a = math.radians(angle)
    u, v = math.cos(a), math.sin(a)

    def worst(t):
        values = []
        for ex, ey in product((-.11, .11), (-.05, .05)):
            x, y = .04 + ex - dx*t, -.03 + ey - dy*t
            projection = min(5, max(-5, x*u + y*v))
            values.append(math.hypot(x-projection*u, y-projection*v))
        return max(values)

    low, high = row["interval_mm"]
    assert low < 0 < high and row["zero_feasible"]
    for limit in (low, high):
        assert worst(limit) == pytest.approx(.28, abs=1e-12)
        assert worst(limit*.99999) < .28 < worst(limit*1.00001)


@pytest.mark.parametrize("bad", [
    dict(basis=" "), dict(slots=[]), dict(slots=[slot(), slot()]), dict(slots=[slot(" ")]),
    dict(directions=[]), dict(directions=[[0, 0]]), dict(directions=[[True, 1]]),
    dict(slots=[slot(pitch_min_mm=-1)]), dict(slots=[slot(position_error_mm=(0, -.01))]),
    dict(slots=[slot(rod_max_mm="6")]), dict(slots=[slot(angle=float("nan"))]),
    dict(slots=[slot(width_min_mm=float("inf"))]), dict(slots=[slot(unknown=0)]),
])
def test_invalid_patterns(bad):
    with pytest.raises(ValidationError):
        SlotPatternMotion.model_validate(dict(basis="synthetic", slots=[slot()], directions=[(1, 0)]) | bad)
