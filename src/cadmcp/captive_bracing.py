"""Limits for a rear-loaded pin with a captive flange, in millimetres."""
from typing import Literal

from pydantic import Field, model_validator

from .ir.common import Strict
from .joint_preload import Source
from .pin_bracing import PinBracing
from .slot_layout import Allowance, Length


class PinDeviations(Strict):
    """Diameters use diametral deviations. Other errors are linear, not statistical."""
    basis: Source
    shaft_minus_mm: Allowance
    bore_plus_mm: Allowance
    side_location_mm: Allowance
    eccentricity_mm: Allowance
    head_diameter_pm_mm: Allowance
    seat_diameter_pm_mm: Allowance
    head_thickness_pm_mm: Allowance
    seat_depth_pm_mm: Allowance
    plate_thickness_pm_mm: Allowance
    length_pm_mm: Allowance


class CaptiveBracing(PinBracing):
    insertion_mm: Length = Field(description="要求保留的最小直孔导向长度，按实测板厚扣除背面沉孔深度核对")
    flange_diameter_mm: Length
    flange_thickness_mm: Length
    seat_diameter_mm: Length
    seat_depth_mm: Length
    deviations: PinDeviations
    service: Literal["loose_bench", "withdraw_backing", "unknown"] = Field(
        description="散件台架，或拆除紧固件后沿 +Z 抽离背板。后者须登记固定障碍和检修间距")
    service_clearance_mm: Length | None = None

    @model_validator(mode="after")
    def retention(self):
        if not (self.diameter_mm < self.flange_diameter_mm <= self.seat_diameter_mm
                and self.flange_thickness_mm <= self.seat_depth_mm):
            raise ValueError("invalid flange or seat")
        if (self.service == "withdraw_backing") != (self.service_clearance_mm is not None):
            raise ValueError("specify service clearance only for backing withdrawal")
        return self


def fit_limits(q, thickness):
    """Parallel axes only. No friction lock or positive load transfer across free play."""
    d = q.deviations
    play = (d.bore_plus_mm+d.shaft_minus_mm)/2
    offset = d.eccentricity_mm+play
    radial = (q.seat_diameter_mm-d.seat_diameter_pm_mm-q.flange_diameter_mm-d.head_diameter_pm_mm)/2-offset
    overlap = (q.flange_diameter_mm-d.head_diameter_pm_mm-q.diameter_mm-d.bore_plus_mm)/2-offset
    nominal = q.seat_depth_mm-q.flange_thickness_mm
    spread = d.seat_depth_pm_mm+d.head_thickness_pm_mm
    travel = [nominal-spread, nominal+spread]
    guide = thickness-d.plate_thickness_pm_mm-q.seat_depth_mm-d.seat_depth_pm_mm
    shift = d.plate_thickness_pm_mm+d.length_pm_mm
    projection = [q.projection_mm-shift, q.projection_mm+shift+travel[1]]
    side = d.side_location_mm+play
    gap = [q.gap_mm-side, q.gap_mm+side+d.shaft_minus_mm/2]
    conflicts = []
    for reason, failed in [
        ("lost_section", q.diameter_mm <= d.shaft_minus_mm or q.flange_thickness_mm <= d.head_thickness_pm_mm),
        ("flange_protrusion", travel[0] < -1e-9), ("head_binding", radial < -1e-9),
        ("lost_shoulder", overlap <= 0), ("lost_projection", projection[0] <= 0),
        ("short_guide", guide < q.insertion_mm-1e-9), ("possible_side_interference", gap[0] < 0),
        ("possible_lost_contact", gap[1] > 0),
    ]:
        if failed:
            conflicts.append(reason)
    return dict(conflicts=conflicts, axial_float_mm=travel, projection_mm=projection,
                minimum_guide_mm=guide, minimum_radial_clearance_mm=radial,
                minimum_shoulder_overlap_mm=overlap, side_gap_mm=gap, radial_play_mm=play,
                credit_ideal_contact=gap == [0., 0.], tolerance_geometry_verified=False)
