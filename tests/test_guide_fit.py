from types import SimpleNamespace

import pytest

from cadmcp.learn.guide_fit import GuideFit, guide_fit


def trial(*, bore=10.015, stem_length=22, budget=.03, **changes):
    args = dict(basis="trial", bore=dict(lower=-.004, upper=0),
                stem=dict(lower=.002, upper=.004), guide=dict(lower=-.006, upper=0),
                minimum_diametral_clearance_mm=.005, position_xy_mm=[.004, .003],
                axis_offset_mm=.003, axial_allowance_mm=.03, front_setback_mm=.4,
                engaged_span_mm=stem_length-.8)
    g = SimpleNamespace(fit=GuideFit(**{**args, **changes}), guide_diameter_mm=14, stem_mm=10,
                        bore_mm=bore, stem_length_mm=stem_length, projection_above_support_mm=14,
                        radial_float_mm=budget)
    return guide_fit(g, 5)


def test_tilt_defeats_radial_clearance_only():
    previous = trial(bore=10.025, stem_length=9)
    assert previous["diametral_clearance_mm"] == pytest.approx([.017, .023])
    assert previous["rejected_by"] == ["axis_budget"]
    assert previous["axis_demand_mm"] == pytest.approx(.07399878)
    assert trial(stem_length=9)["axis_reserve_mm"] < 0
    improved = trial()
    assert improved["reason"] == "fit_candidate"
    assert improved["axis_demand_mm"] == pytest.approx(.02641462)
    assert improved["maximum_clearance_for_axis_budget_mm"] == pytest.approx(.01553114)
    span = improved["required_span_for_axis_budget_mm"]
    assert 16 < span < 17
    assert trial(engaged_span_mm=span)["axis_reserve_mm"] == pytest.approx(0)
    assert trial(engaged_span_mm=span-.001)["rejected_by"] == ["axis_budget"]
    assert improved["outer_radius_mm"] > 7.03 and improved["core_radius_mm"] == pytest.approx(6.967)
    assert not any(improved[key] for key in ("retention_verified", "tolerance_verified", "production_release"))
    assert trial(budget=.012)["required_span_for_axis_budget_mm"] is None


@pytest.mark.parametrize("changes,reason", [
    (dict(bore=10.008), "minimum_clearance"),
    (dict(guide=dict(lower=-5, upper=0)), "no_shoulder"),
    (dict(axial_allowance_mm=.001), "axial_allowance"),
    (dict(front_setback_mm=0), "engagement_span"),
    (dict(engaged_span_mm=21.6), "engagement_span"),
    (dict(axis_offset_mm=.02), "axis_budget"),
    (dict(guide=dict(lower=-13.99, upper=0)), "no_common_core"),
])
def test_hold(changes, reason):
    assert reason in trial(**changes)["rejected_by"]


@pytest.mark.parametrize("changes", [
    dict(stem=dict(lower=.1, upper=.09)), dict(stem=dict(lower=0, upper=0)),
    dict(guide=dict(lower=-14, upper=0)), dict(position_xy_mm=[0, -1]),
    dict(axis_offset_mm=float("nan")), dict(engaged_span_mm=22), dict(axial_allowance_mm=5),
])
def test_invalid_limits(changes):
    with pytest.raises(ValueError):
        trial(**changes)
