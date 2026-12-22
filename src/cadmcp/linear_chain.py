"""Worst-case intervals for a total length equal to the sum of collinear segments."""
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .ir.common import Strict
from .joint_preload import Source

# GB/T 1804-2000 table 1, ordinary linear dimensions only. None denotes no entry.
_BANDS = (
    (3, (.05, .1, .2, None)), (6, (.05, .1, .3, .5)), (30, (.1, .2, .5, 1)),
    (120, (.15, .3, .8, 1.5)), (400, (.2, .5, 1.2, 2.5)), (1000, (.3, .8, 2, 4)),
    (2000, (.5, 1.2, 3, 6)), (4000, (None, 2, 4, 8)),
)
Grade = Literal["f", "m", "c", "v"]
Deviation = Annotated[float, Field(strict=True, ge=-1e6, le=1e6)]


class LinearLimit(Strict):
    mode: Literal["general", "explicit", "reference"]
    deviations_mm: tuple[Deviation, Deviation] | None = Field(
        default=None, description="单独标注时填有符号下偏差、上偏差")

    @model_validator(mode="after")
    def explicit_only(self):
        if (self.mode == "explicit") != (self.deviations_mm is not None):
            raise ValueError("only explicit dimensions require deviations")
        if self.deviations_mm and self.deviations_mm[0] > self.deviations_mm[1]:
            raise ValueError("lower deviation exceeds upper deviation")
        return self


class ChainDimension(LinearLimit):
    name: Source
    nominal_mm: float = Field(strict=True, gt=0, le=1e6)


class LinearChain(Strict):
    basis: Source
    grade_1804_2000: Grade | None = None
    total: ChainDimension
    segments: list[ChainDimension] = Field(min_length=2, max_length=128)

    @model_validator(mode="after")
    def connected(self):
        dims = [self.total, *self.segments]
        if len({d.name.strip().casefold() for d in dims}) != len(dims):
            raise ValueError("duplicate dimension")
        if sum(d.mode == "reference" for d in dims) > 1:
            raise ValueError("at most one reference dimension")
        if any(d.mode == "general" for d in dims) and not self.grade_1804_2000:
            raise ValueError("general linear tolerance grade required")
        if abs(sum(_dec(d.nominal_mm) for d in self.segments)-_dec(self.total.nominal_mm)) > Decimal("1e-9"):
            raise ValueError("nominal chain does not close")
        return self


def _dec(v):
    return Decimal(str(v))


def _bounds(d, grade):
    if d.mode == "reference":
        return None
    n = _dec(d.nominal_mm)
    if d.mode == "general":
        tol = next((row["fmcv".index(grade)] for end, row in _BANDS if .5 <= n <= end), None)
        if tol is None:
            raise ValueError(f"{d.name}: no GB/T 1804-2000 table 1 value")
        return n-_dec(tol), n+_dec(tol)
    return tuple(n+_dec(x) for x in d.deviations_mm)


def plan_linear_chain(request: LinearChain) -> dict:
    dims = [request.total, *request.segments]
    bounds = [_bounds(d, request.grade_1804_2000) for d in dims]
    # Write the closure as total + sum(-segment) = 0. Project the allowed
    # intervals onto each dimension, retaining independently possible extremes.
    signed = [b if i == 0 or b is None else (-b[1], -b[0]) for i, b in enumerate(bounds)]
    sums = [sum(b[k] for b in signed if b is not None) for k in (0, 1)]
    closed = None not in signed
    feasible = not closed or sums[0] <= 0 <= sums[1]
    rows = {}
    reasons = []
    if not feasible:
        reasons.append("incompatible_limits")
    for i, (dim, b) in enumerate(zip(dims, signed, strict=True)):
        implied = None
        allowed = bounds[i]
        if closed or b is None:
            low, high = b or (0, 0)
            implied = (high-sums[1], low-sums[0])
            if i:
                implied = (-implied[1], -implied[0])
            if allowed is None:
                allowed = implied
            else:
                allowed = max(allowed[0], implied[0]), min(allowed[1], implied[1])
        if feasible and allowed[0] <= 0 and "nonpositive_length" not in reasons:
            reasons.append("nonpositive_length")
        rows[dim.name] = dict(mode=dim.mode, nominal_mm=dim.nominal_mm,
                              specified_mm=list(map(float, bounds[i])) if bounds[i] else None,
                              implied_mm=list(map(float, implied)) if implied else None,
                              feasible_mm=list(map(float, allowed)) if feasible else None)
    return dict(status="review_required" if reasons or closed else "trial_only", basis=request.basis,
                grade_1804_2000=request.grade_1804_2000, all_dimensions_controlled=closed,
                reasons=reasons, dimensions=rows, production_release=False)
