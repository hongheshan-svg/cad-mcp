"""Direct-backed symmetric pin fingers. Distances are between the two slider faces."""
import math
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .finger_search import Nonnegative
from .grip_drive import ClosingEnvelope, Rank
from .ir.common import Strict
from .jaw_pickup import Length
from .selection_order import Priorities, shortlist


class PinDrive(Strict):
    basis: Label
    # Worst attainable inner/outer limits after stops, losses and tolerances.
    closed_limit_mm: Nonnegative
    open_limit_mm: Length
    stroke_mm: Length
    stroke_unit: Literal["per_jaw", "symmetric_pair"]
    open_control: Literal["positioned", "end_stop"]
    open_error_per_jaw_mm: Nonnegative
    force: ClosingEnvelope | None = None
    finger_limit_kg: Length | None = None
    # Only direct backing across the full width and a longitudinal two-bolt row.
    datum_behind_pad_mm: Nonnegative
    face_width_mm: Length
    pitch_mm: Length
    shank_max_mm: Length
    head_diameter_max_mm: Length
    head_projection_mm: Nonnegative
    radial_error_mm: Nonnegative
    interface_basis: Label | None = None
    risk: Rank | None = None
    total_cost_minor: Rank | None = None
    manufacturing: Rank | None = None
    installation: Rank | None = None

    @model_validator(mode="after")
    def valid(self):
        if self.head_diameter_max_mm < self.shank_max_mm:
            raise ValueError("mounting head smaller than shank")
        if self.closed_limit_mm >= self.open_limit_mm:
            raise ValueError("slider opening limits reversed")
        return self


class PinDriveStudy(Strict):
    basis: Label
    min_bar: Length
    max_bar: Length
    alignment_error_mm: Nonnegative
    seated_tilt_deg: float = Field(strict=True, ge=0, lt=90, allow_inf_nan=False)
    release_min_mm: Length
    finger_extra_kg: Nonnegative
    currency: Label
    candidates: dict[Label, PinDrive] = Field(min_length=1, max_length=12)

    @model_validator(mode="after")
    def ordered(self):
        if self.min_bar > self.max_bar:
            raise ValueError("reversed pin drive pressure")
        if any(len(k) > 64 for k in self.candidates):
            raise ValueError("use short drive identifiers")
        return self


def requirements(search, tool, case, fits, nominal, row, loading, study):
    """Bound displacement at the load point, not at the projecting nose."""
    root = row["root_mm"]
    transition = row["transition_mm"]
    t = search.size_tolerance_mm
    carry = search.transport
    low, high = search.normal_per_jaw_n
    min_pin, max_pin = fits.pin_mm
    weight = loading["body_force_n"]

    def compliance(sign, reach):
        width = tool.jaw_width_mm+sign*t
        split = transition-sign*search.station_tolerance_mm
        thin, thick = tool.jaw_thickness_mm+sign*t, root+sign*t
        return 4*(split**3/thin**3+(reach**3-split**3)/thick**3)/(case.modulus_mpa*width)

    soft = compliance(-1, loading["support_mm"])
    stiff = compliance(1, tool.reach_mm)
    # Opposed normals are P +/- W/2. Their sum stays 2P. Common-mode
    # self weight cannot be assumed to cancel with independent tolerances.
    dead = row["loads"]["tip_dead_load_mm"]
    error = carry.mount_motion_mm+dead
    closed_lo = min_pin+2*(root-t-high*soft-error)
    closed_hi = max_pin+2*(root+t-low*stiff+error)
    # A fixed stop must not overclamp the stiff, thick pair nor lose grip
    # on the soft, thin pair. These limits generally cross.
    stop_lo = max_pin+2*(root+t-high*stiff+error)
    stop_hi = min_pin+2*(root-t-low*soft-error)
    gap = nominal+2*(root+tool.open_per_side_mm)
    center = t+(soft-stiff)*high/2+(soft+stiff)*weight/4+error+study.alignment_error_mm
    radial = (fits.bore_mm[0]-max_pin)/2
    # At the outer ear, a tilted through cylinder projects an ellipse of
    # semi-major radius r/cos(theta). Combine the major axis and the
    # centre drift in the same adverse direction. Cover both complete ears.
    span = fits.gap_mm[1]/2+fits.ear_mm[1]

    def reserve(angle):
        return radial-center-span*math.tan(angle)-max_pin/2*(1/math.cos(angle)-1)

    lo, hi = 0., math.pi/2
    for _ in range(56):
        mid = (lo+hi)/2
        if reserve(mid) > 0:
            lo = mid
        else:
            hi = mid
    tilt_margin = reserve(math.radians(study.seated_tilt_deg))
    # Use the most material at both thicknesses, earliest step, no hole credit.
    early = transition-search.station_tolerance_mm
    volume = (tool.jaw_width_mm+t)*((tool.pad_radius_mm+early)*(tool.jaw_thickness_mm+t)
                                   +(tool.reach_mm+search.mount_mm-early)*(root+t))
    return dict(root_mm=root, compliance_mm_n=[stiff, soft], closed_gap_mm=[closed_lo, closed_hi],
                fixed_stop_min_mm=stop_lo, fixed_stop_max_mm=stop_hi, fixed_stop_possible=stop_lo <= stop_hi,
                open_target_mm=gap, radial_clearance_mm=radial, center_error_mm=center,
                center_reserve_mm=radial-center, allowable_root_half_difference_mm=tilt_margin+t,
                outer_ear_distance_mm=span, seated_tilt_deg=study.seated_tilt_deg,
                tilt_below_deg=math.degrees(lo), tilted_reserve_mm=tilt_margin,
                free_error_mm=error, loaded_sweep_mm=(max(abs(max_pin-nominal), abs(min_pin-nominal))/2
                +center+row["loads"]["tip_mm"]+carry.mount_motion_mm), mass_per_finger_kg=volume*search.material_density_kg_m3*1e-9
                +study.finger_extra_kg)


def check_drive(drive, study, search, tool, req, fits):
    issues = []
    missing = []
    closed, high = req["closed_gap_mm"]
    target = req["open_target_mm"]
    opened = target if drive.open_control == "positioned" else drive.open_limit_mm
    # For a fixed open stop, open_limit is the guaranteed minimum. The
    # upper deviation is specified per jaw. A controlled stop has +/- error.
    err = drive.open_error_per_jaw_mm
    open_low = opened-(2*err if drive.open_control == "positioned" else 0.)
    open_high = opened+2*err
    stroke = drive.stroke_mm/(2 if drive.stroke_unit == "symmetric_pair" else 1)
    travel = (open_high-closed)/2
    if drive.closed_limit_mm >= closed or high >= open_low:
        issues.append("slider_closure")
    if drive.open_control == "positioned" and drive.open_limit_mm < open_high:
        issues.append("slider_opening")
    if travel > stroke:
        issues.append("loaded_stroke")
    # The high end of the open sweep is limited by the obstacle box, even
    # if a longer-stroke drive can mechanically open further.
    free = req["free_error_mm"]+study.alignment_error_mm
    # After release a parallel pin can settle against either bore wall.
    # Before settling allow the full loaded offset. Tilt is checked separately.
    envelope = max(fits.bore_mm[1]/2, fits.pin_mm[1]/2+req["center_error_mm"])
    release = open_low/2-req["root_mm"]-search.size_tolerance_mm-free-envelope
    if release < study.release_min_mm:
        issues.append("release_gap")
    if abs(opened-target)/2+err+free+search.size_tolerance_mm >= tool.margin_mm:
        issues.append("outside_open_sweep")
    if req["loaded_sweep_mm"] >= tool.margin_mm:
        issues.append("outside_loaded_sweep")
    if req["center_reserve_mm"] <= 0:
        issues.append("pin_off_axis")
    elif req["tilted_reserve_mm"] <= 0:
        issues.append("tilted_pin_binding")
    if drive.face_width_mm < tool.jaw_width_mm+search.size_tolerance_mm:
        issues.append("support_width")
    edge = ((search.bore_mm-drive.shank_max_mm-abs(search.pitch_mm-drive.pitch_mm))/2
            -drive.radial_error_mm)
    if edge <= 0:
        issues.append("bolt_pattern")
    # Screw heads project into the gap between the two pads. A shank
    # that passes through the holes does not ensure opposed heads clear.
    head_gap = closed-2*(req["root_mm"]+search.size_tolerance_mm+drive.head_projection_mm)
    pad = min(tool.jaw_width_mm-search.size_tolerance_mm, search.pitch_mm, search.mount_mm-search.pitch_mm)
    land = (pad-drive.head_diameter_max_mm-abs(search.pitch_mm-drive.pitch_mm))/2-drive.radial_error_mm
    if head_gap <= 0:
        issues.append("opposing_heads")
    if land <= 0:
        issues.append("head_footprint")
    if not drive.interface_basis:
        missing.append("mount_evidence")
    if drive.finger_limit_kg is None:
        missing.append("finger_mass")
    elif drive.finger_limit_kg < req["mass_per_finger_kg"]:
        issues.append("finger_mass")
    force = drive.force
    projection = tool.reach_mm+drive.datum_behind_pad_mm
    band = None
    if not force:
        missing.append("force_envelope")
    else:
        if force.min_bar > study.min_bar or force.max_bar < study.max_bar:
            missing.append("pressure_coverage")
        if force.projection_limit_mm < projection:
            missing.append("projection_coverage")
        if force.evidence != "bounded":
            missing.append("force_bounds")
        if force.unit == "pair_sum" and force.weaker_share_min is None:
            missing.append("force_split")
        else:
            share = 1 if force.unit == "per_finger" else force.weaker_share_min
            upper = 1 if force.unit == "per_finger" else 1-share
            band = [force.low_N*share, force.high_N*upper]
            if band[0] < search.normal_per_jaw_n[0] or band[1] > search.normal_per_jaw_n[1]:
                issues.append("outside_preload_case")
    return dict(issues=issues, missing=missing, force_per_jaw_n=band, required_projection_mm=projection,
                stroke_per_jaw_mm=stroke, required_travel_mm=travel, open_gap_mm=[open_low, open_high],
                release_per_jaw_mm=release, pin_envelope_mm=envelope, bolt_radial_reserve_mm=edge,
                loaded_head_gap_mm=head_gap, head_edge_mm=land)


def screen(report, spec, tool, diameter):
    study = spec.pin_drive
    search = spec.finger_search
    rows = {}
    selected = []
    for i in report["eligible"]:
        req = requirements(search, tool, spec.grip_case, spec.fits, diameter, report["rows"][i],
                           report["loading"], study)
        checks = {}
        scores = {}
        for name, drive in study.candidates.items():
            result = check_drive(drive, study, search, tool, req, spec.fits)
            checks[name] = result
            if not result["issues"] and not result["missing"]:
                scores[name] = Priorities(drive.risk, drive.total_cost_minor, drive.manufacturing, drive.installation)
        if scores:
            selected.append(i)
        ranking = (shortlist(scores, cost_field="total_cost_minor")
                   if all(p.residual_risk is not None for p in scores.values())
                   else dict(status="incomplete_comparison", criterion="residual_risk", preferred=[]))
        rows[str(i)] = dict(requirements=req, checks=checks, candidates=list(scores), ranking=ranking)
    report["drive"] = dict(basis=study.basis, currency=study.currency, finger_indices=report["eligible"],
                           rows=rows, eligible=selected, installation_verified=False,
                           pending=["drive_sweep", "full_closure_without_pin", "bolt_seating_and_tool",
                                    "torsion_and_dynamic_loads", "fault_retention", "bore_entry"],
                           purchase_authorized=False, production_release=False)
    report["eligible"] = selected
