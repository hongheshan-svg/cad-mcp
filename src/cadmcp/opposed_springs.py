"""Quasi-static force bounds for two directly opposed linear compression springs."""
from fractions import Fraction
import math
from typing import Annotated

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict


Positive = Annotated[float, Field(strict=True, gt=0, le=1e9, allow_inf_nan=False)]
Limits = tuple[Positive, Positive]


class CompressionSpring(Strict):
    """Independent lower and upper limits. Installed length is measured at zero travel."""
    free_mm: Limits
    installed_mm: Limits
    solid_mm: Limits
    rate_n_mm: Limits
    min_preload_n: Positive
    max_load_n: Positive
    solid_margin_mm: float = Field(strict=True, ge=0, le=1e9, allow_inf_nan=False)

    @model_validator(mode="after")
    def ordered(self):
        if any(a > b for a, b in (self.free_mm, self.installed_mm, self.solid_mm, self.rate_n_mm)):
            raise ValueError("spring limits must be in increasing order")
        if self.min_preload_n > self.max_load_n or self.solid_mm[1] >= self.free_mm[0]:
            raise ValueError("incompatible spring force or free and solid height limits")
        return self


class SpringPair(Strict):
    basis: Label
    minus: CompressionSpring
    plus: CompressionSpring


def _q(value):
    # Compare limits exactly as decimal inputs, including equality at a rated load.
    return Fraction(str(value))


def _spring(spring, shortening):
    lo, hi = (_q(length)-shortening for length in spring.installed_mm)
    least = _q(spring.free_mm[0])-hi
    most = _q(spring.free_mm[1])-lo
    # An unseated compression spring cannot supply a tensile reaction.
    fmin = max(0, least)*_q(spring.rate_n_mm[0])
    fmax = max(0, most)*_q(spring.rate_n_mm[1])
    gap = lo-_q(spring.solid_mm[1])
    preload = fmin-_q(spring.min_preload_n)
    load = _q(spring.max_load_n)-fmax
    reserve = gap-_q(spring.solid_margin_mm)
    issues = []
    if preload < 0:
        issues.append("insufficient_preload")
    if load < 0:
        issues.append("overload")
    if gap <= 0:
        issues.append("coil_bind")
    elif reserve < 0:
        issues.append("solid_margin")
    details = dict(length_mm=[float(lo), float(hi)], force_n=[float(fmin), float(fmax)],
                   preload_reserve_n=float(preload), load_reserve_n=float(load),
                   solid_gap_mm=float(gap), solid_reserve_mm=float(reserve), issues=issues)
    return fmin, fmax, details


def evaluate(pair: SpringPair, negative_mm: float, positive_mm: float) -> dict:
    """Check [-negative_mm, +positive_mm]. Both input travels are magnitudes.

    Positive motion shortens the plus spring. Each spring's force and solid
    clearance are monotone, as is the signed resultant F_minus - F_plus.
    Independent worst tolerances therefore attain both bounds at the ends.
    """
    if any(type(x) not in (int, float) or not math.isfinite(x) or not 0 <= x <= 1e9
           for x in (negative_mm, positive_mm)):
        raise ValueError("expected nonnegative travel magnitudes in mm")
    states, issues = {}, []
    for key, pos in (("minus", -_q(negative_mm)), ("zero", _q(0)), ("plus", _q(positive_mm))):
        a, b, left = _spring(pair.minus, -pos)
        c, d, right = _spring(pair.plus, pos)
        states[key] = dict(position_mm=float(pos), minus=left, plus=right,
                           net_n=[float(a-d), float(b-c)])
        for side, details in (("minus", left), ("plus", right)):
            issues.extend(f"{key}:{side}:{issue}" for issue in details["issues"])
    # Only resistive forces count. Do not credit assistance toward drive sizing.
    resistance = dict(minus=max(0., states["minus"]["net_n"][1]),
                      plus=max(0., -states["plus"]["net_n"][0]))
    return dict(passed=not issues, issues=issues, resistance_n=resistance,
                bias_n=states["zero"]["net_n"], states=states, basis=pair.basis,
                force_estimate_extrapolated=any(i.endswith(":coil_bind") for i in issues),
                scope="linear_static_springs_only", motion_authorized=False, production_release=False)
