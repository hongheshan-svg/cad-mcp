"""Worst-case clearance and guide envelope under two engaged bore sections."""
from __future__ import annotations

import math

from pydantic import model_validator

from ..drawing_delivery import Label
from ..ir.common import Strict
from .orientation_ports import Allowance
from .tripod import Coordinate, Distance


class DiameterBand(Strict):
    lower: Coordinate
    upper: Coordinate

    @model_validator(mode="after")
    def ordered(self):
        if self.lower >= self.upper:
            raise ValueError("diameter deviations must increase from lower to upper")
        return self

    def limits(self, nominal):
        if nominal+self.lower <= 0:
            raise ValueError("non-positive minimum diameter")
        return [nominal+self.lower, nominal+self.upper]


class GuideFit(Strict):
    basis: Label
    bore: DiameterBand
    stem: DiameterBand
    guide: DiameterBand
    minimum_diametral_clearance_mm: Distance
    position_xy_mm: tuple[Allowance, Allowance]
    axis_offset_mm: Allowance
    front_setback_mm: Allowance
    engaged_span_mm: Distance
    axial_allowance_mm: Allowance


def guide_fit(g, pad_height):
    """Screen an assumed rigid circular fit, without credit for shoulder restraint.

    The bore must provide two complete, parallel sections of known separation.
    At either section the shank centre is at most half the maximum diametral
    clearance from the bore axis. Opposite offsets give the limiting slope.
    """
    fit = g.fit
    bore = fit.bore.limits(g.bore_mm)
    stem = fit.stem.limits(g.stem_mm)
    guide = fit.guide.limits(g.guide_diameter_mm)
    low, high = bore[0]-stem[1], bore[1]-stem[0]
    span = fit.engaged_span_mm
    axial = fit.axial_allowance_mm
    height = g.projection_above_support_mm
    length = pad_height+height
    if (span < .001 or fit.front_setback_mm+span > g.stem_length_mm+1e-10
            or axial >= min(pad_height, height)):
        raise ValueError("invalid guide engagement or axial allowance")
    reasons = []
    if low+1e-10 < fit.minimum_diametral_clearance_mm:
        reasons.append("minimum_clearance")
    if guide[0] <= bore[1]:
        reasons.append("no_shoulder")
    fixed = math.hypot(*fit.position_xy_mm)+fit.axis_offset_mm
    reach = length+axial+fit.front_setback_mm
    multiplier = .5+reach/span
    allowed = (g.radial_float_mm-fixed)/multiplier
    remaining = g.radial_float_mm-fixed-high/2
    required_span = high*reach/remaining if high > 0 and remaining > 0 else None
    slope = max(0., high)/span
    factor = math.hypot(1., slope)
    # End-plane slant at the rim plus shortening of the axis projection.
    tip_loss = guide[1]/2*slope + length*(1-1/factor)
    if tip_loss > axial+1e-10:
        reasons.append("axial_allowance")
    # Both reference planes must stay in the straight part of the engaged shank.
    end_loss = stem[1]/2*slope+g.stem_length_mm*(1-1/factor)
    if min(fit.front_setback_mm, g.stem_length_mm-fit.front_setback_mm-span) < end_loss-1e-10:
        reasons.append("engagement_span")
    drift = fixed+max(0., high)*multiplier
    if drift > g.radial_float_mm+1e-10:
        reasons.append("axis_budget")
    # Keep the declared axis budget even when the calculated demand is smaller.
    # The horizontal sections of a tilted cylinder have major radius R/cos(theta).
    outer = max(g.guide_diameter_mm, guide[1]*factor)/2+g.radial_float_mm
    core = min(g.guide_diameter_mm, guide[0])/2-g.radial_float_mm
    if core < .001:
        reasons.append("no_common_core")
    return dict(reason="fit_unresolved" if reasons else "fit_candidate", rejected_by=reasons,
                bore_mm=bore, stem_mm=stem, guide_mm=guide, diametral_clearance_mm=[low, high],
                maximum_clearance_for_axis_budget_mm=allowed, fixed_error_mm=fixed,
                required_span_for_axis_budget_mm=required_span,
                maximum_slope=slope, tilt_contribution_mm=slope*reach, tilt_end_loss_mm=tip_loss,
                axis_demand_mm=drift, axis_reserve_mm=g.radial_float_mm-drift,
                outer_radius_mm=outer, core_radius_mm=core,
                minimum_height_mm=height-axial, maximum_height_mm=height+axial,
                tolerance_verified=False, retention_verified=False, production_release=False)
