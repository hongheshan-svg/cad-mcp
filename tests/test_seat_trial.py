import math
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cadmcp.seat_trial import RowCase, SeatTrial, row_response


def row(points, inward=(0, 0, -1)):
    return [SimpleNamespace(entry_mm=p, inward=inward) for p in points]


def test_cross_row_eccentricity_is_not_silently_distributed():
    sites = row([(10, y, 50) for y in (-20, 5, 30)])
    cases = [RowCase(case=str(x), forces=[dict(at_mm=[x, 30, 50], force_N=[0, 0, 6])]) for x in (10, 20)]
    for order in (sites, sites[::-1]):
        result = row_response(order, cases)
        assert result["status"] == "unresolved_moment"
        assert not result["preload_screened"] and not result["production_release"]
        assert result["row_axis"] == pytest.approx((0, 1, 0))
        along, across = result["cases"]
        assert not along["additional_support_required"] and across["additional_support_required"]
        assert across["moment_Nmm"] == pytest.approx((150, -60, 0))
        assert across["unresolved_moment_Nmm"] == pytest.approx((0, -60, 0))
        assert along["sites"] == across["sites"]
        assert sorted(s["signed_normal_N"] for s in across["sites"]) == pytest.approx([-1, 2, 5])


def test_rotated_row_torsion_and_direct_shear():
    sites = row([(6, -3, -4), (6, 3, 4)], inward=(-1, 0, 0))
    case = RowCase(case="combined", couple_Nmm=(100, 0, 0), forces=[dict(at_mm=(6, 0, 0), force_N=(4, 8, 0))])
    result = row_response(sites, [case])
    assert result["status"] == "trial_only"
    item, = result["cases"]
    assert item["sites"][0]["projected_force_N"] == pytest.approx([2, 12, -6])
    assert item["sites"][1]["shear_N"] == pytest.approx(math.hypot(-4, 6))
    assert item["projected_moment_residual_Nmm"] < 1e-10
    assert item["force_residual_N"] < 1e-10


def test_row_only_and_nonempty_cases():
    case = RowCase(case="Static", couple_Nmm=[0, 10, 0])
    for pts in [[(0, 0, 0)], [(0, 0, 0), (0, 0, 1)], [(0, 0, 0), (1, 0, 0), (2, .001, 0)]]:
        assert row_response(row(pts), [case])["status"] == "unsupported_pattern"
    with pytest.raises(ValidationError):
        RowCase(case="empty")
    with pytest.raises(ValidationError):
        SeatTrial(model="Trial", basis="test", row_cases=[case, case])
