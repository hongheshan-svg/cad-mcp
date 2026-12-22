"""Static endpoint and independent tolerance checks for opposed springs."""
import itertools
import json
import math

import pytest
from pydantic import ValidationError

from cadmcp.opposed_springs import SpringPair, evaluate


S = dict(free_mm=[14.95, 15.05], installed_mm=[11.95, 12.05], solid_mm=[6.9, 7.1],
         rate_n_mm=[1.9, 2.1], min_preload_n=2, max_load_n=10, solid_margin_mm=.5)


def pair(minus=S, plus=S):
    return SpringPair(basis="Independent limit test", minus=minus, plus=plus)


def test_symmetric_pair_at_both_limits_and_zero():
    r = evaluate(pair(), 1.5, 1.5)
    json.dumps(r, allow_nan=False)
    assert r["passed"] and not r["issues"]
    assert r["bias_n"] == [-1, 1]
    assert r["resistance_n"] == dict(minus=7, plus=7)
    assert not r["force_estimate_extrapolated"]
    assert not r["motion_authorized"] and not r["production_release"]
    end = r["states"]["plus"]
    assert end["position_mm"] == 1.5 and end["net_n"] == [-7, -5]
    assert end["plus"]["length_mm"] == [10.45, 10.55]
    assert end["plus"]["load_reserve_n"] == .34
    assert end["minus"]["preload_reserve_n"] == .66
    assert end["plus"]["solid_reserve_mm"] == 2.85


def test_mismatched_pair_against_independent_corners_throughout_travel():
    p = pair(plus=dict(S, rate_n_mm=[1.5, 1.8], installed_mm=[11.8, 12]))
    r = evaluate(p, 1.1, .7)
    assert r["passed"]

    def forces(spring, shortening):
        return [k*(free-installed+shortening) for free, installed, k in
                itertools.product(spring.free_mm, spring.installed_mm, spring.rate_n_mm)]

    nets = [left-right for i in range(-11, 8) for left in forces(p.minus, -i/10)
            for right in forces(p.plus, i/10)]
    assert r["resistance_n"] == pytest.approx(dict(minus=max(nets), plus=-min(nets)))


def test_strong_asymmetry_does_not_return_negative_drive_load():
    r = evaluate(pair(minus=dict(S, rate_n_mm=[4, 4], max_load_n=20)), .2, .2)
    assert r["passed"] and r["bias_n"][0] > 0
    assert r["resistance_n"]["plus"] == 0
    assert r["resistance_n"]["minus"] == pytest.approx(4*3.3-1.9*2.7)


def test_overload_and_loss_of_preload_while_zero_is_clear():
    r = evaluate(pair(), 0, 3.2)
    assert not r["passed"]
    assert set(r["issues"]) == {"plus:minus:insufficient_preload", "plus:plus:overload"}
    assert r["states"]["plus"]["minus"]["force_n"] == [0, 0]
    assert r["states"]["zero"]["plus"]["issues"] == []


def test_decimal_equalities_and_zero_solid_gap_are_distinct():
    limit = dict(S, min_preload_n=2.66, max_load_n=9.66, solid_margin_mm=3.35)
    assert evaluate(pair(limit, limit), 1.5, 1.5)["passed"]
    r = evaluate(pair(minus=dict(limit, solid_margin_mm=3.351)), 1.5, 0)
    assert r["issues"] == ["minus:minus:solid_margin"]
    blocked = dict(limit, solid_mm=[10, 10.45], solid_margin_mm=0)
    r = evaluate(pair(plus=blocked), 0, 1.5)
    assert r["issues"] == ["plus:plus:coil_bind"] and not r["passed"]
    assert r["force_estimate_extrapolated"]


@pytest.mark.parametrize("changes", [
    dict(free_mm=[15, 14]), dict(installed_mm=[10, 9]), dict(solid_mm=[7, 6]),
    dict(solid_mm=[7, 15]), dict(rate_n_mm=[2, 1]), dict(rate_n_mm=[0, 1]),
    dict(rate_n_mm=[1, math.inf]), dict(min_preload_n=True), dict(max_load_n="10"),
    dict(solid_margin_mm=-1), dict(min_preload_n=11), dict(unknown=1),
])
def test_invalid_spring(changes):
    with pytest.raises(ValidationError):
        pair(plus=S | changes)


@pytest.mark.parametrize("travel", [-.1, math.nan, math.inf, True, "1"])
def test_invalid_stroke(travel):
    with pytest.raises(ValueError):
        evaluate(pair(), travel, 1)
