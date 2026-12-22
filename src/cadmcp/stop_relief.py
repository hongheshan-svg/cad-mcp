"""Screen a two-hole stop with a central rail slot and an end step.

All dimensions are mm. Local x increases from the hole midpoint towards the
collar. The recesses have the same depth, through thickness and root radius.
Only in-plane play of a rigid stop on two nominal cylindrical shanks is modelled.
"""
import math
from fractions import Fraction

from pydantic import Field, model_validator

from .stop_window import Size, StopWindow, plan_stop_window


class StopRelief(StopWindow):
    length_mm: Size
    width_mm: Size
    pitch_mm: Size
    through_mm: Size
    shank_mm: Size
    outside_chamfer_mm: Size
    slot_width_mm: Size
    cut_depth_mm: Size
    root_radius_mm: Size
    rail_half_width_mm: Size
    collar_offset_mm: Size
    collar_radius_mm: Size
    tip_radius_mm: Size
    step_options_mm: list[Size] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def profile(self):
        if not self.shank_mm <= self.through_mm < self.seat_diameter_mm < self.pitch_mm < self.length_mm:
            raise ValueError("expected separated counterbores and fitting shanks")
        if not self.root_radius_mm < self.cut_depth_mm < self.width_mm / 2:
            raise ValueError("expected a shallow recess deeper than the cutter radius")
        if (not 2 * self.root_radius_mm < self.slot_width_mm < self.pitch_mm
                or self.outside_chamfer_mm >= min(self.width_mm / 2, (self.length_mm - self.pitch_mm) / 2)):
            raise ValueError("check slot and corner dimensions")
        if not self.tip_radius_mm <= self.collar_radius_mm < self.collar_offset_mm:
            raise ValueError("expected positive offset to the end contact")
        if len(set(self.step_options_mm)) != len(self.step_options_mm):
            raise ValueError("duplicate step position")
        return self


def plan_stop_relief(request: StopRelief | dict) -> dict:
    """Bound clearances for the entire allowed two-shank play, then compare options.

    A failed lower bound means clearance is unproven. It is not collision evidence.
    """
    req = StopRelief.model_validate(request)
    half, h, pitch = req.length_mm / 2, req.width_mm / 2, req.pitch_mm / 2
    slot, r = req.slot_width_mm / 2, req.root_radius_mm
    flat = h - req.cut_depth_mm
    face = req.mount_z_mm + flat
    play = (req.through_mm - req.shank_mm) / 2
    angle = 2 * math.asin(play / req.pitch_mm)
    sine, loss = math.sin(angle), 2 * (play / req.pitch_mm) ** 2
    # Both holes must fit simultaneously. For the normal translation t,
    # |t| + pitch*|sin(angle)| <= play. The along-row translation u obeys
    # u² + (pitch*sin(angle))² <= play² by averaging squared displacements.
    lateral = play * math.hypot(1, h / pitch) + half * loss

    def axial(x):
        return play + max(0., x - pitch) * sine + h * loss

    def gap(edge_gap, floor_gap, root_x):
        # High face, relieved floor and concave quarter circle. The fillet's
        # clearance vector is (a + r*cos(t), b + r*sin(t)), clipped at zero.
        # The negative part of (a,b) can reduce its norm by at most its length.
        side = edge_gap - lateral
        a = side - r
        b = floor_gap - axial(root_x) - r
        arc = max(0., a, b, r - math.hypot(min(0., a), min(0., b)))
        return min(side, floor_gap - axial(half), arc)

    rail_gap = gap(slot - req.rail_half_width_mm, req.rail_end_z_mm - face, slot)
    nominal = req.descent_mm - (req.free_tip_z_mm - face)
    tilt = axial(half)
    end = half - req.outside_chamfer_mm
    # Subtract nominal decimal dimensions before converting to floats. A
    # tangent fillet at the chamfer leaves no straight contact land.
    last_step = (Fraction(str(req.length_mm)) / 2 - Fraction(str(req.outside_chamfer_mm))
                 - Fraction(str(r)))
    budget = req.error_budget_mm
    rows = []
    for step in sorted(req.step_options_mm):
        if step <= pitch or Fraction(str(step)) >= last_step:
            raise ValueError("step start must be beyond the mounting hole and leave a flat contact land")
        # Sharp internal corners bound the true wall conservatively, since the
        # concave fillets add material. The outside chamfers stay beyond end.
        wall = min(h, end - pitch, pitch, math.hypot(pitch - slot, flat),
                   math.hypot(step - pitch, flat)) - req.seat_diameter_mm / 2
        collar_gap = gap(req.collar_offset_mm - req.collar_radius_mm - step,
                         req.collar_z_mm - req.descent_mm - face, step + r)
        footprint = min(end - req.collar_offset_mm, req.collar_offset_mm - step - r) - lateral - req.tip_radius_mm
        margins = dict(wall=wall - req.min_wall_mm, collar=collar_gap - req.min_collar_gap_mm,
                       rail=rail_gap - req.min_rail_gap_mm, footprint=footprint,
                       initial_gap=req.free_tip_z_mm - face - tilt,
                       engagement=nominal - tilt - req.min_compression_mm,
                       stroke=req.stroke_mm - req.reserve_mm - nominal - tilt)
        margins = {key: value - budget for key, value in margins.items()}
        rows.append(dict(step_start_mm=step, step_length_mm=half - step, face_z_mm=face,
                         nominal_compression_mm=nominal, wall_lower_mm=wall, collar_gap_lower_mm=collar_gap,
                         rail_gap_lower_mm=rail_gap, margins_mm=margins,
                         unproven=[key for key, value in margins.items() if value < 0]))
    # Prefer the largest worst margin. Among equal candidates remove less material.
    trial = max((row for row in rows if not row["unproven"]),
                key=lambda row: (min(row["margins_mm"].values()), row["step_start_mm"]), default=None)
    base = plan_stop_window(req.model_dump(include=set(StopWindow.model_fields)))
    return dict(status="hold", production_release=False, request=req.model_dump(mode="json"),
                unrelieved=base, play_mm=play, max_angle_deg=math.degrees(angle), lateral_bound_mm=lateral,
                axial_bound_mm=tilt, candidates=rows, trial=trial,
                pending=[*base["pending"], "screw_head_and_locking", "contact_in_thickness_direction"])
