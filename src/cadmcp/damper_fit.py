"""Rigid two-nut damper pointing toward decreasing coordinates, in millimetres."""
from __future__ import annotations

from fractions import Fraction
from math import hypot
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator


_Coord = Annotated[float, Field(ge=-1e7, le=1e7)]
_Size = Annotated[float, Field(gt=0, le=1e7)]
_Interval = Annotated[list[_Coord], Field(min_length=2, max_length=2)]


class DamperFit(BaseModel):
    """Axial intervals share a datum. The mounting bore is transverse to the damper."""

    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False, revalidate_instances="always")
    basis: str = Field(pattern=r"\S")
    seat_mm: _Interval
    lower_nut_mm: _Interval
    upper_nut_mm: _Interval
    body_cylinder_mm: _Interval
    tip_mm: _Coord
    stop_face_mm: _Coord
    bore_pitch_mm: _Size
    nut_radius_mm: _Size
    nominal_thread_mm: _Size
    recess_diameter_mm: _Size
    mount_edge_mm: _Size
    min_wall_mm: _Size
    min_nut_clearance_mm: _Size
    shoulder_increment_mm: _Size
    edge_increment_mm: _Size
    stock_options_mm: list[_Size] = Field(min_length=1)

    @model_validator(mode="after")
    def geometry(self):
        if not (self.tip_mm < self.body_cylinder_mm[0] <= self.lower_nut_mm[0] < self.lower_nut_mm[1]
                < self.upper_nut_mm[0] < self.upper_nut_mm[1] <= self.body_cylinder_mm[1]):
            raise ValueError("expected ordered nuts within the cylindrical envelope behind the tip")
        if self.seat_mm[0] >= self.seat_mm[1] or self.stop_face_mm >= self.seat_mm[0]:
            raise ValueError("expected stop below seat")
        if self.nut_radius_mm <= self.nominal_thread_mm / 2:
            raise ValueError("nut must extend beyond the thread")
        return self


def plan_damper_fit(request: DamperFit | dict) -> dict:
    """Preserve the purchased part, seat midplane and mounting axis.

    One hypothesis only: both nuts bear against the milled land, and the free
    tip just touches the stop. No spring deflection or usable stroke is inferred.
    """
    req = DamperFit.model_validate(request)

    def mm(v):
        return Fraction(str(v))

    lower = mm(req.lower_nut_mm[1])
    upper = mm(req.upper_nut_mm[0])
    gap = upper - lower
    low, high = map(mm, req.seat_mm)
    shift = (low + high - lower - upper) / 2
    stop_change = mm(req.tip_mm) + shift - mm(req.stop_face_mm)
    pitch = mm(req.bore_pitch_mm)
    radius = mm(req.recess_diameter_mm) / 2
    wall = mm(req.min_wall_mm)
    step = mm(req.shoulder_increment_mm)
    # Largest step location on the given grid that clears the entire swept nut radius.
    shoulder = ((pitch - mm(req.nut_radius_mm) - mm(req.min_nut_clearance_mm)) // step) * step
    edge_step = mm(req.edge_increment_mm)
    extension = max(0, -((mm(req.mount_edge_mm) - radius - wall) // edge_step)) * edge_step
    web = pitch - radius - mm(req.nominal_thread_mm) / 2
    limits = []
    if gap > high - low:
        limits.append("requires_added_land_material")
    if shoulder <= 0 or shoulder**2 + (gap / 2)**2 < (radius + wall)**2:
        limits.append("nut_clearance_conflicts_with_corner_wall")
    if web < wall:
        limits.append("insufficient_web_between_bores")
    if stop_change < 0:
        limits.append("requires_recessed_stop")
    options = []
    for stock in sorted(set(req.stock_options_mm)):
        thick = mm(stock)
        reasons = []
        if thick < max(high - low, gap):
            reasons.append("undersize_stock")
        if thick / 2 - radius < wall:
            reasons.append("insufficient_recess_wall")
        options.append(dict(stock_mm=stock, issues=reasons))
    selected = next((o["stock_mm"] for o in options if not o["issues"]), None)
    if selected is None:
        limits.append("no_stock_option")
    trial = None
    if not limits:
        margins = dict(edge=float(mm(req.mount_edge_mm) + extension - radius),
                       stock=float(mm(selected)/2 - radius),
                       shoulder=hypot(shoulder, gap/2) - float(radius), thread_web=float(web))
        trial = dict(stock_mm=selected, mount_extension_mm=float(extension),
                     shoulder_from_mount_mm=float(shoulder), land_mm=float(gap),
                     nut_clearance_mm=float(pitch - shoulder - mm(req.nut_radius_mm)),
                     margins_mm=margins, min_screened_wall_mm=min(margins.values()),
                     land_faces_mm=[float(lower + shift), float(upper + shift)],
                     damper_shift_mm=float(shift), stop_raise_mm=float(stop_change),
                     contact_mm=float(mm(req.tip_mm) + shift))
    return dict(request=req.model_dump(mode="json"), status="hold", production_release=False,
                nut_gap_mm=float(gap), original_excess_mm=float(high - low - gap),
                original_tip_gap_mm=float(mm(req.tip_mm) - mm(req.stop_face_mm)),
                options=options, conflicts=limits, trial=trial,
                pending=["mounting_intent", "tolerance_and_thread_engagement", "loads_and_stroke",
                         "machining_and_tool_access", "cost", "assembly_motion"])
