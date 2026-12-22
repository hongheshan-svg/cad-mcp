"""The guaranteed column is only the common annulus under a displaced head."""
import math

import pytest

from cadmcp.learn.backed_joint import measure_stack
from cadmcp.learn.backed_support import measure_support

pytest.importorskip("OCP")
from test_backed_joint import AXES, _cut, _parts


@pytest.fixture(scope="module")
def sample():
    upper, lower, rear = _parts()
    return upper, lower, rear, measure_stack(upper, lower, rear, AXES, 5., 6.)


@pytest.mark.parametrize("inner,offset,expected_inner,expected_outer", [
    (6., 0., 6.6, 10.), (6., .2, 6.6, 9.6), (7., .2, 7.4, 9.6)])
def test_bearing_is_bounded_by_head_root_clearance_and_radial_offset(
        sample, inner, offset, expected_inner, expected_outer):
    upper, lower, _, sites = sample
    result = measure_support(upper, lower, sites, 10., inner, offset)
    assert [row["axis_mm"] for row in result] == AXES
    for row, site in zip(result, sites, strict=True):
        area = math.pi*(expected_outer**2-expected_inner**2)/4
        assert row["inner_mm"] == pytest.approx(expected_inner)
        assert row["outer_mm"] == pytest.approx(expected_outer)
        assert row["width_mm"] == pytest.approx((expected_outer-expected_inner)/2)
        for name in ("area_mm2", "seat_area_mm2", "interface_area_mm2"):
            assert row[name] == pytest.approx(area)
            assert row[name] < site["seat_area_mm2"]


def test_bore_growth_can_control_the_inner_exclusion(sample):
    upper, lower, _, sites = sample
    rows = measure_support(upper, lower, sites, 10., 6., .2, bore_growth_mm=.2)
    assert rows[0]["inner_mm"] == pytest.approx(7.)
    with pytest.raises(ValueError):
        measure_support(upper, lower, sites, 10., 6., .2, bore_growth_mm=-.1)


def test_same_total_interface_area_different_support_coverage(sample):
    upper, lower, rear, _ = sample
    clear = _cut(lower, (17.15, 2, -9), .15, 10)
    blocked = _cut(lower, (16.15, 2, -9), .15, 10)
    original = measure_stack(upper, clear, rear, AXES, 5, 6)
    revised = measure_stack(upper, blocked, rear, AXES, 5, 6)
    assert original[0]["contact_area_mm2"] == pytest.approx(revised[0]["contact_area_mm2"])
    assert len(measure_support(upper, clear, original, 10., 6., .2)) == 2
    with pytest.raises(ValueError, match="interface bearing ring"):
        measure_support(upper, blocked, original, 10., 6., .2)


def test_a_void_entirely_inside_the_grip_has_intact_end_faces(sample):
    upper, lower, rear, sites = sample
    damaged = _cut(upper, (16, 2, -13), .25, 2)
    reread = measure_stack(damaged, lower, rear, AXES, 5, 6)
    assert reread[0]["seat_area_mm2"] == pytest.approx(sites[0]["seat_area_mm2"])
    assert reread[0]["contact_area_mm2"] == pytest.approx(sites[0]["contact_area_mm2"])
    with pytest.raises(ValueError, match="bearing column"):
        measure_support(damaged, lower, sites, 10., 6., .2)


def test_missing_seat_or_stale_registered_bore_is_rejected(sample):
    upper, lower, _, sites = sample
    broken = _cut(upper, (16, 2, -17), .2, 2)
    with pytest.raises(ValueError, match="shoulder|seat"):
        measure_support(broken, lower, sites, 10., 6.)
    with pytest.raises(ValueError, match="stale"):
        measure_support(upper, lower, [dict(sites[0], clearance_bore_mm=6.)], 10., 6.)
    with pytest.raises(ValueError, match="duplicate"):
        measure_support(upper, lower, [sites[0], sites[0]], 10., 6.)


@pytest.mark.parametrize("dims", [(7., 6., .2), (10., 9., .25), (10., 10., 0.), (8., 6., -.1),
                                  (10., True, .1), (10., 5., float("nan"))])
def test_empty_or_malformed_annulus_is_not_creditable(sample, dims):
    upper, lower, _, sites = sample
    with pytest.raises(ValueError):
        measure_support(upper, lower, sites, *dims)
