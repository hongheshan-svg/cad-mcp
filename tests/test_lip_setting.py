import json
from decimal import Decimal, localcontext

import pytest

from cadmcp.learn.lip_setting import solve_window


def test_endpoints_include_surface_variation_and_both_signs_of_error():
    result = solve_window({"a": [10, 10.2], "b": [10.4, 10.5]}, [1, 2], .1, [8, 10], .1)
    assert result["passed"] and result["issue"] is None
    assert result["common_mm"] == result["grid_mm"] == [8.6, 8.9]
    assert result["lip_z_mm"] == 8.7 and result["margin_mm"] == .1
    a, b = result["cases"].values()
    assert a["allowed_lip_mm"] == [8.3, 8.9] and b["allowed_lip_mm"] == [8.6, 9.3]
    assert a["compression_mm"] == [1.2, 1.6] and a["margin_mm"] == .2
    assert b["compression_mm"] == [1.6, 1.9] and b["margin_mm"] == .1
    assert json.loads(json.dumps(result, allow_nan=False)) == result


@pytest.mark.parametrize("travel, z", [([-2.95, -2.15], -2.15), ([-.95, 1.05], -.95)])
def test_travel_clips_one_side_without_moving_compression_optimum(travel, z):
    report = solve_window({"a": [0, 0]}, [0, 3], 0, travel, .2)
    assert report["lip_z_mm"] == z


def test_single_inclusive_grid_point_is_exact_even_with_low_context_precision():
    with localcontext() as ctx:
        ctx.prec = 2
        result = solve_window({"a": [Decimal(".421"), .521]}, [.1, .2], 0, [.021, .321], .1)
    assert result["passed"] and result["lip_z_mm"] == .321
    assert result["grid_mm"] == [.321, .321] and result["margin_mm"] == 0


def test_huge_grid_does_not_require_visiting_individual_positions():
    report = solve_window({"a": [1., 1.]}, [0, 3], 0, [-1e12, 1e12], 1e-24)
    assert report["lip_z_mm"] == -.5 and report["margin_mm"] == 1.5


def test_incompatible_surfaces_and_oversized_individual_spread():
    report = solve_window({"x": [1, 1], "y": [2, 2]}, [0, 1], .1, [-5, 5], .1)
    assert not report["passed"] and report["issue"] == "no_common_compression_window"
    assert report["gap_mm"] == .2 and report["common_mm"] is None
    assert report["lip_z_mm"] is report["margin_mm"] is None
    assert all(row["compression_mm"] is None for row in report["cases"].values())
    wide = solve_window({"wide": [0, 1]}, [0, 1], .1, [-2, 2], .1)
    assert wide["cases"]["wide"]["allowed_lip_mm"] is None
    assert wide["cases"]["wide"]["gap_mm"] == .2


def test_travel_and_grid_misses_are_distinct():
    for stop, expected_gap in [(1, .1), (.19, .15)]:
        report = solve_window({"x": [.2, .2]}, [0, .05], 0, [0, stop], .3)
        assert not report["passed"] and report["issue"] == "no_grid_point"
        assert report["gap_mm"] == expected_gap and report["grid_mm"] is None
        assert report["adjacent_grid_mm"] == [0, .3 if stop == 1 else None]
    result = solve_window({"x": [.2, .2]}, [0, .05], 0, [1, 2], .3)
    assert result["issue"] == "outside_adjustment" and result["gap_mm"] == .8
    assert result["common_mm"] == [.15, .2] and result["window_mm"] is None


@pytest.mark.parametrize("override", [
    {"surfaces": {}}, {"surfaces": {" ": [0, 1]}}, {"surfaces": {"x": [True, 1]}},
    {"surfaces": {"x": [1, 0]}}, {"compression_mm": [-.1, 1]}, {"compression_mm": [1]},
    {"adjustment_mm": [2, 1]}, {"step_mm": 0}, {"step_mm": "1"}, {"step_mm": float("nan")},
    {"z_error_mm": -1}, {"z_error_mm": float("inf")},
])
def test_malformed_inputs_are_rejected(override):
    values = dict(surfaces={"x": [0, 1]}, compression_mm=[0, 1], adjustment_mm=[-1, 1],
                  z_error_mm=0, step_mm=.1)
    with pytest.raises(ValueError):
        solve_window(**(values | override))
