"""Independent height limits for a second spacer sliding between two supported faces."""
from decimal import Decimal
from typing import Literal

from pydantic import Field, model_validator

from .ir.common import Strict
from .slot_layout import Allowance, Length, Position


class SpacerFit(Strict):
    reference: str = Field(pattern=r"\S", max_length=128)
    axis: Literal["X", "Y", "Z"]
    nominal_mm: Length
    limits_mm: tuple[Length, Length]
    size_stage: Literal["unknown", "finished", "before_coating"]
    buildup_mm: tuple[Allowance, Allowance] | None = None
    opening_error_mm: tuple[Position, Position] | None = None
    required_clearance_mm: Allowance | None = None
    basis: str = Field(pattern=r"\S", max_length=1024)

    @model_validator(mode="after")
    def validate_bounds(self):
        if not self.limits_mm[0] <= self.nominal_mm <= self.limits_mm[1]:
            raise ValueError("nominal outside spacer limits")
        if self.buildup_mm is not None and self.size_stage != "before_coating":
            raise ValueError("only add total buildup to pre-coating dimensions")
        for interval in (self.buildup_mm, self.opening_error_mm):
            if interval and interval[0] > interval[1]:
                raise ValueError("expected ordered limits")
        return self


def _d(value):
    return Decimal(str(value))


def spacer_fit(req: SpacerFit):
    lo, hi = map(_d, req.limits_mm)
    result = dict(size_only_gap_mm=[float(lo-hi), float(hi-lo)], issues=[],
                  finished_limits_mm=None, gap_mm=None, minimum_extra_opening_mm=None,
                  production_release=False)
    issues = result["issues"]
    if req.size_stage == "unknown":
        issues.append("size_stage_unknown")
    elif req.size_stage == "before_coating":
        if req.buildup_mm is None:
            issues.append("missing_buildup")
        else:
            lo += _d(req.buildup_mm[0])
            hi += _d(req.buildup_mm[1])
    if not issues:
        result["finished_limits_mm"] = [float(lo), float(hi)]
    if req.opening_error_mm is None:
        issues.append("missing_opening_error")
    if not issues:
        # Opening at the insertion site equals the first spacer's finished
        # height plus the declared local departure, including face errors.
        lower = lo - hi + _d(req.opening_error_mm[0])
        upper = hi - lo + _d(req.opening_error_mm[1])
        result["gap_mm"] = [float(lower), float(upper)]
        if lower < 0:
            issues.append("possible_interference")
        if upper > 0:
            issues.append("possible_seating_gap")
        if req.required_clearance_mm is not None:
            deficit = _d(req.required_clearance_mm) - lower
            result["minimum_extra_opening_mm"] = float(max(0, deficit))
            if deficit > 0:
                issues.append("insufficient_insertion_clearance")
    if req.required_clearance_mm is None:
        issues.append("missing_clearance_requirement")
    return result
