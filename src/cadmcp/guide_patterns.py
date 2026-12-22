"""Screen common block shifts and single-row rail cuts on existing mounting holes."""
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .guide_duty import GuideDuty
from .ir.common import Strict
from .slot_layout import Allowance, Length

EPS = 1e-5


class GuidePattern(Strict):
    source: Label
    basis: Label
    width_mm: Length
    transverse_mm: Length
    axial_mm: Allowance = Field(description="中心对称四孔的纵距，零表示居中横向两孔")
    thread_nominal_mm: Length
    catalog_length_mm: Length
    envelope_mm: tuple[Length, Length] = Field(description="从孔组中心沿负、正行程到滑块最外端，包含端盖")
    installed_height_mm: Length
    rail_width_mm: Length
    rail_height_mm: Length
    length_mm: Length
    count: int = Field(strict=True, ge=2, le=64)
    first_mm: Length
    pitch_mm: Length
    bore_mm: Length
    recess_mm: Length
    recess_depth_mm: Length

    @model_validator(mode="after")
    def check(self):
        last = self.length_mm-self.first_mm-(self.count-1)*self.pitch_mm
        if (min(self.first_mm, last) <= self.recess_mm/2 or self.recess_mm >= self.pitch_mm
                or not self.bore_mm < self.recess_mm < self.rail_width_mm
                or not self.recess_depth_mm < self.rail_height_mm < self.installed_height_mm):
            raise ValueError("invalid rail cut, recess or installed height")
        if (self.transverse_mm <= self.thread_nominal_mm
                or self.transverse_mm+self.thread_nominal_mm >= self.width_mm
                or 0 < self.axial_mm <= self.thread_nominal_mm
                or min(self.envelope_mm)*2 <= self.axial_mm+self.thread_nominal_mm
                or sum(self.envelope_mm)+EPS < self.catalog_length_mm):
            raise ValueError("invalid carriage pattern or envelope smaller than catalog")
        return self


class GuidePatterns(Strict):
    basis: Label
    support: Label
    hole_count: int = Field(strict=True, ge=2, le=64)
    pilot_mm: Length
    shank_mm: Length
    head_mm: Length
    radial_loss_mm: Allowance
    plate_clearance_mm: Length
    choices: dict[Label, GuidePattern] = Field(min_length=1, max_length=12)
    duty: GuideDuty | None = None

    @model_validator(mode="after")
    def check(self):
        if not self.pilot_mm < self.shank_mm < self.head_mm:
            raise ValueError("expected increasing pilot, shank and head diameters")
        if self.duty and self.duty.ratings.keys() != self.choices.keys():
            raise ValueError("provide matching guide ratings for every pattern")
        return self


def _cuts(q, option, ref):
    """Intersect every radial fit interval. The rail can move only as a unit."""
    radius = min(option.bore_mm-q.shank_mm, option.recess_mm-q.head_mm)/2-q.radial_loss_mm
    pilots = ref["pilots_xz_mm"]
    if radius < 0:
        return []
    cuts = []
    for first in range(len(pilots)-option.count+1):
        lo, hi = -math.inf, math.inf
        for j, (x, z) in enumerate(pilots[first:first+option.count]):
            dx = x-ref["center_x_mm"]
            if abs(dx) > radius:
                break
            reach = math.sqrt(max(0., radius**2-dx**2))
            anchor = z-option.first_mm-j*option.pitch_mm
            lo, hi = max(lo, anchor-reach), min(hi, anchor+reach)
            if lo > hi:
                break
        else:
            cuts.append(dict(pilot_indices=list(range(first, first+option.count)), start_mm=[lo, hi]))
    return cuts


def _rows(option, ref):
    grid = ref["block"]
    if abs(grid["transverse_mm"]-option.transverse_mm) > EPS:
        return []
    if not option.axial_mm:
        return [-grid["axial_mm"]/2, grid["axial_mm"]/2]
    return [0.] if abs(grid["axial_mm"]-option.axial_mm) <= EPS else []


def _installation(q, option, ref, shift, origin, cut):
    """Record the *actual* plate and support holes, not only a nominal pitch."""
    retained = []
    for i, (x, z) in enumerate(ref["plate_xz_mm"]):
        if any(abs(abs(z-mid-shift)-option.axial_mm/2) <= EPS for mid in ref["centers_mm"]):
            retained.append(i)
    if len(retained) != len(ref["centers_mm"])*(4 if option.axial_mm else 2):
        raise ValueError("cannot uniquely bind the candidate to plate rows")
    holes = []
    radius = min(option.bore_mm-q.shank_mm, option.recess_mm-q.head_mm)/2
    for j, i in enumerate(cut["pilot_indices"]):
        u, v = ref["pilots_xz_mm"][i]
        center = origin+option.first_mm+j*option.pitch_mm
        remaining = radius-q.radial_loss_mm-math.hypot(u-ref["center_x_mm"], v-center)
        if remaining <= 0:
            raise ValueError("no remaining radial margin at trial position")
        holes.append(dict(index=i, center_z_mm=center, radial_margin_mm=remaining))
    return dict(plate_indices=retained, unused_plate_indices=sorted(set(range(len(ref["plate_xz_mm"])))-set(retained)),
                unused_pilot_indices=sorted(set(range(len(ref["pilots_xz_mm"])))-set(cut["pilot_indices"])),
                pilot_fits=holes, rail_shift_mm=origin-ref["rail_start_mm"],
                support_end_margins_mm=[origin-ref["support_span_mm"][0],
                                        ref["support_span_mm"][1]-origin-option.length_mm])


def _choice(q, option, ref):
    issues = []
    for key in ("installed_height_mm", "width_mm", "rail_width_mm", "rail_height_mm"):
        if abs(getattr(option, key)-ref[key]) > EPS:
            issues.append(key.removesuffix("_mm")+"_changed")
    if option.thread_nominal_mm+2*q.radial_loss_mm >= q.plate_clearance_mm:
        issues.append("plate_screw_clearance")
    offsets = _rows(option, ref)
    if not offsets:
        issues.append("no_matching_block_rows")
    cuts = _cuts(q, option, ref)
    if not cuts:
        issues.append("no_matching_contiguous_pilots")
    centers = ref["centers_mm"]
    length = sum(option.envelope_mm)
    if any(b-a <= length+EPS for a, b in zip(centers, centers[1:])):
        issues.append("blocks_touch_or_overlap")
    a, b = ref["travel_mm"]
    reserve = ref["reserve_mm"]
    floor, ceiling = ref["support_span_mm"]
    minimum = centers[-1]-centers[0]+length+b-a+2*reserve
    if option.length_mm < minimum-EPS:
        issues.append("rail_too_short")
    rows = []
    for shift in offsets:
        low = centers[-1]+shift+option.envelope_mm[1]+b+reserve-option.length_mm
        high = centers[0]+shift-option.envelope_mm[0]+a-reserve
        for cut in cuts:
            left = max(low, floor, cut["start_mm"][0])
            right = min(high, ceiling-option.length_mm, cut["start_mm"][1])
            origin = (left+right)/2 if right-left > EPS else None
            # Re-registering flush STEP end faces introduces sub-nanometre
            # round-off. Never grow the fit window or approve a point contact.
            stored = ref["rail_start_mm"]
            rows.append(dict(block_shift_mm=shift, travel_window_mm=[low, high] if low <= high else None,
                pilot_window_mm=cut["start_mm"], pilot_indices=cut["pilot_indices"],
                common_start_mm=[left, right] if left <= right else None,
                window_width_mm=right-left, trial_start_mm=origin,
                existing_start_in_window=origin is not None and left-1e-9 <= stored <= right+1e-9,
                installation=_installation(q, option, ref, shift, origin, cut) if origin is not None else None,
                end_margins_mm=[high-origin, origin-low] if origin is not None else None))
    valid = [row for row in rows if row["trial_start_mm"] is not None]
    if not valid:
        issues.append("no_positive_position_window")
    changes = []
    if not option.axial_mm:
        changes.extend(["two_instead_of_four_mounts", "load_center_shift"])
    if option.count < len(ref["pilots_xz_mm"]):
        changes.append("unused_rail_pilots")
    old = ref["rail"]
    if (abs(option.length_mm-old["length_mm"]) > EPS or
            any(abs(x-option.first_mm-i*option.pitch_mm) > EPS for i, x in enumerate(old["offsets_mm"]))
            or option.count != len(old["offsets_mm"])):
        changes.append("rail_cut_or_pattern")
    if any(abs(getattr(option, k)-old[k]) > EPS for k in ("bore_mm", "recess_mm", "recess_depth_mm")):
        changes.append("rail_screw_seat")
    if any(abs(d-ref["block"]["length_mm"]/2) > EPS for d in option.envelope_mm):
        changes.append("block_envelope")
    if valid and not any(r["existing_start_in_window"] for r in valid):
        changes.append("rail_repositioning")
    excess = length-option.catalog_length_mm
    return dict(input=option.model_dump(mode="json"), required_rail_mm=minimum,
                catalog_length_difference_mm=excess, rows=rows, changes=changes, issues=issues,
                status="excluded" if issues else "revision_only" if changes else "hold",
                hole_layout_candidate=not issues, direct_replacement_verified=False)


def screen_patterns(q, ref):
    return dict(basis=q.basis, support=q.support, reference=ref, index_base=0,
                mount_assumptions=q.model_dump(mode="json", exclude={"choices", "duty"}),
                choices={k: _choice(q, v, ref) for k, v in q.choices.items()},
                scope="fixed_spacing_common_axial_shift_contiguous_pilots_only",
                pending=["supplier_identity_and_version", "actual_end_caps_and_datum", "screw_fit_and_strength",
                         "support_land_and_overhang", "guide_profile_and_interference", "loads_and_service_life",
                         "assembly_access", "cost_and_availability"],
                purchase_authorized=False, motion_authorized=False, production_release=False)
