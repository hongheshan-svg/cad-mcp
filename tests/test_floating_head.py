import math

import pytest
from pydantic import ValidationError

from cadmcp.floating_head import FloatingHead, evaluate


def head(**changes):
    dims = dict(basis="synthetic effective dimensions", stem_max_mm=6,
                bore_min_mm=10, head_od_max_mm=20, flats_max_mm=16,
                pocket_min_mm=19, corner_r_max_mm=1, rotation_deg=0)
    return FloatingHead(**{**dims, **changes})


def test_radial_disk_combines_with_rotation():
    result = evaluate(head(), .5)
    assert result["passed"] and result["pending"]
    assert result["stem_limit_mm"] == 2
    assert result["radial_limit_mm"] == 1.5
    angle = math.degrees(math.acos(.8) - math.acos(.9))
    assert result["rotation_limit_deg"] == pytest.approx(angle, abs=1e-8)
    assert evaluate(head(rotation_deg=angle - .001), .5)["passed"]
    assert not evaluate(head(rotation_deg=angle + .001), .5)["passed"]


def test_rounded_corner_reduces_clearance_even_at_zero_rotation():
    # (8, 6) faces the quadrant centered on (1.5, 1.5).
    h = head(corner_r_max_mm=8)
    gap = 8 - math.hypot(6.5, 4.5)
    assert evaluate(h, .09)["head_limit_mm"] == pytest.approx(gap)
    assert evaluate(h, .09)["passed"]
    result = evaluate(h, .1)
    assert not result["passed"] and result["rotation_limit_deg"] is None
    assert result["issues"]


def test_quarter_turn_endpoint_fits_but_sweep_hits_side():
    assert evaluate(head(), 0)["passed"]
    result = evaluate(head(rotation_deg=90), 0)
    assert not result["passed"]
    assert result["head_limit_mm"] == pytest.approx(-.5)


def test_stem_contact_and_unrestricted_orientation():
    h = head(pocket_min_mm=22, corner_r_max_mm=11, bore_min_mm=7.2, rotation_deg=180)
    assert evaluate(h, .6)["rotation_limit_deg"] == 180
    assert evaluate(h, .6)["passed"]
    assert not evaluate(h, .600001)["passed"]
    assert evaluate(h, .600001)["rotation_limit_deg"] is None


def test_worst_case_width_bounds_may_include_square():
    h = head(head_od_max_mm=24, pocket_min_mm=24, corner_r_max_mm=12)
    result = evaluate(h, .5)
    assert result["head_limit_mm"] == pytest.approx(12 - math.sqrt(128))
    assert result["passed"]


@pytest.mark.parametrize("change", [
    {"corner_r_max_mm": 10}, {"rotation_deg": 181}, {"stem_max_mm": 16},
    {"flats_max_mm": 20}, {"head_od_max_mm": float("inf")}, {"basis": " "},
    {"rotation_deg": True}, {"unknown": 1},
])
def test_invalid_dimensions(change):
    with pytest.raises(ValidationError):
        head(**change)


@pytest.mark.parametrize("travel", [-.01, True, float("nan"), float("inf"), "1"])
def test_reject_invalid_travel(travel):
    with pytest.raises(ValidationError):
        evaluate(head(), travel)


def test_recheck_copied_input():
    with pytest.raises(ValidationError):
        evaluate(head().model_copy(update={"corner_r_max_mm": -1}), 0)
