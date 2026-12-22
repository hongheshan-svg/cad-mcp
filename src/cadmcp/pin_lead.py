"""Size the two straight leads of a double-groove pin without moving its grooves."""
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .finger_search import Nonnegative
from .ir.common import Strict
from .jaw_pickup import Length


APERTURE_GUARD_MM = .001


class SlideLimit(Strict):
    hard_stop_mm: Length
    guide_overlap_mm: Length
    min_overlap_mm: Length
    spring_travel_mm: Length | None = None
    lost_mm: Nonnegative

    def capacity(self):
        bounds = dict(hard_stop=self.hard_stop_mm, guide=self.guide_overlap_mm-self.min_overlap_mm)
        if self.spring_travel_mm is not None:
            bounds["spring"] = self.spring_travel_mm
        key = min(bounds, key=bounds.get)
        return dict(limiting=key, usable_mm=bounds[key]-self.lost_mm)


class LeadStop(Strict):
    """Axial dwell measured from the first outside ear. Signed limits are positive magnitudes."""
    basis: Label
    depth_mm: Length
    depth_error_mm: Nonnegative
    tracking_error_mm: Nonnegative
    y_minus: SlideLimit
    y_plus: SlideLimit
    z_minus: SlideLimit
    z_plus: SlideLimit

    @model_validator(mode="after")
    def dwell(self):
        if self.depth_error_mm >= self.depth_mm:
            raise ValueError("lead dwell must be inside the bore")
        return self


class LeadSearch(Strict):
    basis: Label
    number: Label
    material: Label
    lengths_mm: list[Length] = Field(min_length=1, max_length=16)
    tips_mm: list[Length] = Field(min_length=1, max_length=16)
    length_lower_mm: Length
    groove_shift_mm: Nonnegative
    lead_tolerance_mm: Nonnegative
    tip_tolerance_mm: Nonnegative
    land_min_mm: Length
    entry_offset_mm: Nonnegative
    free_depth_mm: Length
    stop: LeadStop | None = None

    @model_validator(mode="after")
    def unique(self):
        for group in (self.lengths_mm, self.tips_mm):
            if len(set(group)) != len(group):
                raise ValueError("duplicate pin lead dimension")
        if min(self.lengths_mm) <= self.lead_tolerance_mm or min(self.tips_mm) <= self.tip_tolerance_mm:
            raise ValueError("the pin lead can collapse at its tolerance limit")
        return self


def lead_depth(study, fits, angle, throat, length, tip):
    """Guaranteed first approach before guidance, from the centre of the tip face.

    At insertion depth x, even a tilted full-radius section cannot meet
    the entrance plane farther along the pin than (x+R sin a)/cos a.
    Evaluate the largest cone radius up to that bound. No friction credit.
    """
    r = fits.pin_mm[1]/2
    end = (tip+study.tip_tolerance_mm)/2
    shortest = length-study.lead_tolerance_mm
    a = math.radians(angle)
    space = throat-study.entry_offset_mm-end
    slope = max(0., r-end)/shortest+math.sin(a)
    station = min(shortest, max(0., space)/slope) if slope else shortest
    depth = station*math.cos(a)-r*math.sin(a)
    return dict(initial_radial_mm=space, free_depth_mm=max(0., depth),
                depth_reserve_mm=depth-study.free_depth_mm)


def compare_leads(spec, baseline, tool):
    study, fits, entry = spec.pin_lead, spec.fits, spec.pin_entry
    report = dict(basis=study.basis, source=baseline, rows=[], eligible=[], issues=[],
                  comparison="maximum_minimum_geometric_reserve", cost_verified=False,
                  installation_verified=False, production_release=False, purchase_authorized=False)
    if not fits.eye_mm:
        report["issues"].append("eye_limits_missing")
        return report
    if not study.length_lower_mm <= baseline["length_mm"]+1e-6 or (
            entry.length_upper_mm < baseline["length_mm"]-1e-6):
        raise ValueError("registered pin length outside lead study")
    if not (fits.shoulders_mm[0] <= baseline["shoulder_span_mm"] <= fits.shoulders_mm[1]
            and fits.groove_mm[0] <= baseline["groove_mm"] <= fits.groove_mm[1]):
        raise ValueError("groove limits do not cover the registered pin")
    # Offset is measured from the registered axis at the tip, not the grip.
    throat = min((fits.eye_mm if name == "eye" else fits.bore_mm)[0]/2
                 -axis.radial_error_mm-math.hypot(*axis.offset_yz_mm)
                 for name in ("negative_ear", "eye", "positive_ear")
                 for axis in [getattr(entry, name)])
    end_stock = (study.length_lower_mm-fits.shoulders_mm[1])/2-fits.groove_mm[1]-study.groove_shift_mm
    # The nose and full-bore screens are independent. Even perfect steering
    # needs enough stroke to return the worst initial offset to the axis.
    report.update(usable_radius_mm=throat, min_end_stock_mm=end_stock,
                  centering_range_mm=entry.centering.range_mm, transition_verified=False)
    if study.entry_offset_mm > entry.centering.range_mm:
        report["issues"].append("lead_offset_exceeds_centering_range")
    for length in study.lengths_mm:
        for tip in study.tips_mm:
            cut = lead_depth(study, fits, entry.travel_tilt_deg, throat, length, tip)
            if stop := study.stop:
                # Do not discard longer leads by choosing a locally good
                # capture which cannot reach the requested steering dwell.
                dwell = lead_depth(study, fits, entry.travel_tilt_deg, throat-stop.tracking_error_mm, length, tip)
                cut["dwell_depth_bound_mm"] = dwell["free_depth_mm"]
            land = end_stock-length-study.lead_tolerance_mm
            pad = (tip-study.tip_tolerance_mm)/2-tool.pad_radius_mm-tool.margin_mm
            issues = []
            if stop and cut["dwell_depth_bound_mm"] <= stop.depth_mm+stop.depth_error_mm+APERTURE_GUARD_MM+1e-8:
                issues.append("dwell_too_deep")
            if length < baseline["source_lead_mm"]-1e-6 or tip > baseline["source_tip_mm"]+1e-6:
                issues.append("outside_original_stock")
            if tip+study.tip_tolerance_mm >= fits.pin_mm[0] or tip >= baseline["diameter_mm"]:
                issues.append("non_reducing_taper")
            reserves = dict(remaining_land=land-study.land_min_mm, end_pad=pad,
                            lead_capture=cut["depth_reserve_mm"])
            issues.extend(k for k, v in reserves.items() if v <= 1e-8)
            row = dict(lead_mm=length, tip_diameter_mm=tip, min_land_mm=land, reserves_mm=reserves,
                       minimum_mm=min(reserves.values()), issues=issues, **cut)
            if not issues:
                report["eligible"].append(len(report["rows"]))
            report["rows"].append(row)
    report["eligible"].sort(key=lambda i: (-report["rows"][i]["minimum_mm"],
                                           report["rows"][i]["lead_mm"],
                                           -report["rows"][i]["tip_diameter_mm"]))
    if not report["eligible"]:
        report["issues"].append("no_screened_pin_lead")
    return report
