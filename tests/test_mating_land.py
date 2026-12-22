"""Rigid radial clearance only, independent of material behaviour."""
import pytest

from cadmcp.mating_land import MatingLand, land_labels, screen_land
from cadmcp.turned_evidence import BoreTolerance

ROWS = [("B1", "X", 0, 0, 6, 9.06, 9.06), ("B1", "X", 0, 6, 17, 10.3, 10.3)]
TOLS = [BoreTolerance(bore="B1", diameter_mm=d, plus_minus_mm=t) for d, t in [(9.06, .04), (10.3, .06)]]


def land(**kwargs):
    return MatingLand(**(dict(part="sleeve", basis="free", bore="B1", start_mm=0,
                              end_mm=11, diameter_mm=9) | kwargs))


@pytest.mark.parametrize("params", [{}, {"max_diameter_mm": 9.004}, {"max_axis_offset_mm": 0}])
def test_missing_limits_are_not_zero(params):
    req = land(**params)
    result = screen_land(req, TOLS, ROWS)
    assert result["status"] == "missing_limits"
    assert result["worst_radial_gap_mm"] is None
    assert "未定" in land_labels(req, result)[1]
    assert result["nominal_land_radial_gap_at_min_bore_mm"] == .01
    small, large = result["bands"]
    assert (small["bore_min_mm"], small["bore_max_mm"]) == (9.02, 9.1)
    assert (large["start_mm"], large["end_mm"]) == (6, 11)
    assert large["nominal_land_radial_gap_at_min_bore_mm"] == .62


@pytest.mark.parametrize("offset,expected,status", [
    (0, .008, "positive_rigid_gap"), (.008, 0, "possible_contact"), (.009, -.001, "possible_interference")
])
def test_eccentricity_is_radial(offset, expected, status):
    req = land(max_diameter_mm=9.004, max_axis_offset_mm=offset)
    result = screen_land(req, TOLS, ROWS)
    assert result["worst_radial_gap_mm"] == expected
    assert result["status"] == status and not result["production_release"]
    assert "刚性" in land_labels(req, result)[1]


def test_land_at_step_only_checks_occupied_band():
    assert len(screen_land(land(start_mm=6), TOLS[1:], ROWS)["bands"]) == 1


@pytest.mark.parametrize("rows", [ROWS[:1], ROWS[1:], ROWS*2,
                                  [ROWS[0], ("B1", "X", 0, 6, 17, 10.3, 10.4)]])
def test_reject_incomplete_ambiguous_or_tapered_land(rows):
    with pytest.raises(ValueError):
        screen_land(land(), TOLS, rows)


def test_reject_missing_tolerance_and_invalid_inputs():
    with pytest.raises(ValueError):
        screen_land(land(), TOLS[1:], ROWS)
    for params in [dict(max_diameter_mm=8), dict(max_axis_offset_mm=-.1), dict(start_mm=11)]:
        with pytest.raises(ValueError):
            land(**params)


def test_reverse_budget_preserves_unknowns_and_all_limited_bands():
    req = land()
    report = screen_land(req, TOLS, ROWS)
    budget = report["gap_budget"]
    assert budget["strict"] and budget["status"] == "missing_limits"
    assert budget["diameter_growth_plus_twice_offset_limit_mm"] == .02
    assert budget["offset_limit_at_declared_diameter_mm"] is None
    assert budget["diameter_limit_at_declared_offset_mm"] is None
    assert budget["limiting_band_indices"] == [0]
    assert "< 0.02 mm" in land_labels(req, report)[2]
    assert screen_land(req, TOLS, [*ROWS, ("B2", "X", 0, 0, 1, 6, 6)]) == report
    tied = [("B1", "X", 0, 0, 4, 9.06, 9.06), ("B1", "X", 0, 4, 11, 9.06, 9.06)]
    assert screen_land(req, TOLS, tied)["gap_budget"]["limiting_band_indices"] == [0, 1]


@pytest.mark.parametrize("diameter,offset,goal,state,cap_d,cap_e", [
    (None, .006, 0, "missing_limits", 9.008, None),
    (9.004, None, 0, "missing_limits", None, .008),
    (9.004, .008, 0, "insufficient", 9.004, .008),
    (9.004, .004, .004, "within_rigid_budget", 9.004, .004),
    (9.004, .004, .005, "insufficient", 9.002, .003),
    (9.03, None, 0, "insufficient", None, -.005),
    (None, .01, 0, "insufficient", 9, None),
    (None, None, .011, "insufficient", None, None)
])
def test_inverse_diameter_and_eccentricity(diameter, offset, goal, state, cap_d, cap_e):
    req = land(max_diameter_mm=diameter, max_axis_offset_mm=offset, required_radial_gap_mm=goal)
    result = screen_land(req, TOLS, ROWS)
    b = result["gap_budget"]
    assert b["status"] == state and not b["production_release"]
    assert b["diameter_limit_at_declared_offset_mm"] == cap_d
    assert b["offset_limit_at_declared_diameter_mm"] == cap_e
    if goal:
        assert not b["strict"] and "≤" in land_labels(req, result)[2]
    if offset is None or diameter is None:
        assert result["worst_radial_gap_mm"] is None


def test_positive_gap_can_still_miss_target():
    req = land(max_diameter_mm=9.004, max_axis_offset_mm=.004, required_radial_gap_mm=.0055)
    result = screen_land(req, TOLS, ROWS)
    assert result["status"] == "positive_rigid_gap"
    assert result["gap_budget"]["radial_shortfall_lower_bound_mm"] == .0015
    with pytest.raises(ValueError):
        land(required_radial_gap_mm=-1)
