"""One descending damper and a centred, unrelieved stop. Axial dimensions in mm."""
from fractions import Fraction
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

Coord = Annotated[float, Field(ge=-1e7, le=1e7)]
Size = Annotated[float, Field(gt=0, le=1e7)]
Allowance = Annotated[float, Field(ge=0, le=1e7)]


class StopWindow(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False, revalidate_instances="always")
    basis: str = Field(pattern=r"\S")
    mount_z_mm: Coord
    seat_diameter_mm: Size
    rail_end_z_mm: Coord
    free_tip_z_mm: Coord
    collar_z_mm: Coord
    descent_mm: Size
    stroke_mm: Size
    reserve_mm: Size
    min_wall_mm: Size
    min_rail_gap_mm: Size
    min_collar_gap_mm: Size
    min_compression_mm: Allowance
    error_budget_mm: Allowance

    @model_validator(mode="after")
    def ordered(self):
        if self.collar_z_mm <= self.free_tip_z_mm or self.reserve_mm >= self.stroke_mm:
            raise ValueError("expected collar above tip and reserve below stroke")
        return self


def plan_stop_window(request: StopWindow | dict) -> dict:
    """Maximise the smallest axial margin. No inference about available braking energy.

    The same budget applies separately to each *resulting* clearance or margin,
    not to every contributing dimension. A stop contacting the collar by design
    requires another model.
    """
    req = StopWindow.model_validate(request)

    def q(value):
        return Fraction(str(value))

    axis, radius = q(req.mount_z_mm), q(req.seat_diameter_mm) / 2
    tip, collar, rail = map(q, (req.free_tip_z_mm, req.collar_z_mm, req.rail_end_z_mm))
    travel = q(req.descent_mm)
    last = tip - travel
    low = {"seat_wall": axis + radius + q(req.min_wall_mm),
           "engagement": last + q(req.min_compression_mm)}
    high = {"rail": rail - q(req.min_rail_gap_mm),
            "collar": collar - travel - q(req.min_collar_gap_mm),
            "stroke": last + q(req.stroke_mm) - q(req.reserve_mm),
            "initial_contact": tip}
    allowance = q(req.error_budget_mm)
    lower, upper = max(low.values()) + allowance, min(high.values()) - allowance
    trial = None
    if lower <= upper:
        face = (lower + upper) / 2
        trial = dict(face_z_mm=float(face), width_mm=float(2 * (face - axis)),
                     bottom_z_mm=float(2 * axis - face), wall_mm=float(face - axis - radius),
                     first_contact_descent_mm=float(tip - face), compression_mm=float(face - last),
                     collar_gap_mm=float(collar - travel - face), rail_gap_mm=float(rail - face),
                     remaining_margin_mm=float((upper - lower) / 2))
    return dict(status="hold", production_release=False, request=req.model_dump(mode="json"),
                lower_bounds_mm={k: float(v) for k, v in low.items()},
                upper_bounds_mm={k: float(v) for k, v in high.items()},
                lower_mm=float(lower), upper_mm=float(upper), trial=trial,
                pending=["end_position", "contact_footprint", "support_and_strength", "damping_duty",
                         "tolerance_stack", "swept_volume", "installation_access"])
