"""Select a flush end cut for a recessed, reverse-counterbored mounting face."""
from fractions import Fraction
import math
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator


Length = Annotated[float, Field(gt=0, le=1e6)]


class TailRequest(BaseModel):
    """All longitudinal distances start at the end being milled, along the same axis."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False,
                              str_strip_whitespace=True, revalidate_instances="always")
    basis: str = Field(min_length=1)
    stock_mm: Length
    opposite_cut_mm: Length
    groove_depth_mm: Length
    seat_depth_mm: Length
    seat_diameter_mm: Length
    seat_from_end_mm: Length
    support_from_end_mm: Length
    min_rim_margin_mm: Length
    min_support_gap_mm: Length
    min_web_mm: Length
    min_recess_mm: Length
    pitch_mm: Length
    head_stack_max_mm: Length | None = None

    @model_validator(mode="after")
    def geometry(self):
        if self.seat_from_end_mm <= self.seat_diameter_mm / 2:
            raise ValueError("counterbore breaks out of stock")
        if not self.groove_depth_mm < self.seat_depth_mm < self.stock_mm - self.opposite_cut_mm:
            raise ValueError("seat floor must lie between the two machined faces")
        return self


def plan_seat_tail(request: TailRequest | dict) -> dict:
    """Cut both lands flush, holding the original shoulder and contact plane fixed."""
    req = TailRequest.model_validate(request)

    def number(x):
        return Fraction(str(x))

    outside = number(req.seat_from_end_mm) + number(req.seat_diameter_mm) / 2
    shortest = outside + number(req.min_rim_margin_mm)
    longest = number(req.support_from_end_mm) - number(req.min_support_gap_mm)
    pitch = number(req.pitch_mm)
    length = math.ceil(shortest / pitch) * pitch
    seat = number(req.seat_depth_mm) - number(req.groove_depth_mm)
    web = number(req.stock_mm) - number(req.opposite_cut_mm) - number(req.seat_depth_mm)
    gap = number(req.support_from_end_mm) - length
    issues = []
    if length > longest:
        issues.append("support_clearance")
    if web < number(req.min_web_mm):
        issues.append("seat_web")
    if seat < number(req.min_recess_mm):
        issues.append("recess_depth")
    head_gap = None
    pending = ["tolerances", "support_and_loads", "tool_access", "native_reassembly"]
    if req.head_stack_max_mm is None:
        pending.append("head_stack")
    else:
        head_gap = float(seat - number(req.head_stack_max_mm))
        if head_gap <= 0:
            issues.append("head_not_recessed")
    trial = None if issues else dict(length_mm=float(length), datum_mm=req.groove_depth_mm,
                                     recess_mm=float(seat), web_mm=float(web), support_gap_mm=float(gap),
                                     rim_margin_mm=float(length - outside), head_gap_mm=head_gap)
    return dict(status="hold", production_release=False, basis=req.basis,
                min_length_mm=float(shortest), max_length_mm=float(longest),
                issues=issues, pending=pending, trial=trial)
