"""Dimension a symmetric clevis foot and keep limit fits separate from basic CAD sizes."""
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .finger_search import FingerSearch
from .ir.common import Strict
from .jaw_pickup import Coordinate, Length
from .pin_drive import PinDriveStudy
from .pin_entry import PinEntry
from .pin_lead import LeadSearch
from .ring_plate import RingFile
from .rules import hole_edge_screen_mm


class ClevisDimensions(Strict):
    length_mm: Length
    width_mm: Length
    base_mm: Length
    corner_mm: Length
    web_mm: Length
    ear_width_mm: Length
    ear_thickness_mm: Length
    gap_mm: Length
    height_mm: Length
    tip_chamfer_mm: Length
    axle_z_mm: Length
    axle_bore_mm: Length
    pitch_mm: Length
    clearance_bore_mm: Length
    head_bore_mm: Length
    recess_mm: Length


Band = tuple[Length, Length]


class ClevisFits(Strict):
    basis: Label
    gap_mm: Band
    flat_mm: Band
    bore_mm: Band
    pin_mm: Band
    eye_mm: Band | None = None
    ear_mm: Band
    shoulders_mm: Band
    groove_mm: Band
    ring_mm: Band | None = None

    @model_validator(mode="after")
    def ordered(self):
        for key, band in self.model_dump(exclude={"basis"}, exclude_none=True).items():
            if band[0] > band[1]:
                raise ValueError("reversed limits for "+key)
        return self


class PinTool(Strict):
    """Flat opposing jaws and a separate transverse blade. Lengths are nominal."""
    name: Label
    jaw_width_mm: Length
    jaw_thickness_mm: Length
    tail_setback_mm: Length
    open_per_side_mm: Length
    blade_thickness_mm: Length
    pad_radius_mm: Length
    backoff_mm: Length
    reach_mm: Length
    margin_mm: Length
    far_engagement_mm: Length


class GripCase(Strict):
    basis: Label
    modulus_mpa: float = Field(strict=True, gt=0, le=1e7, allow_inf_nan=False)
    bending_limit_mpa: Length
    friction_min: float = Field(strict=True, ge=.001, le=2, allow_inf_nan=False)
    axial_demand_n: Length
    deflection_limit_mm: Length


def jaw_screen(tool, case):
    """Two uniform cantilevers. Axial demand is already factored by the caller."""
    if not case:
        return dict(issues=["load_case_missing"], strength_verified=False)
    length, width, height = tool.reach_mm, tool.jaw_width_mm, tool.jaw_thickness_mm
    # Bilateral symmetric grip, station at the pin center. Worst corner
    # stress adds the magnitudes from both orthogonal bending moments.
    axial = case.axial_demand_n/2
    normal = axial/case.friction_min
    factor = 4*length**3/(case.modulus_mpa*width*height)
    dz = factor*normal/height**2
    dx = factor*axial/width**2
    contact = math.hypot(dx, dz)
    # Beyond the load point the unloaded nose follows the tangent.
    projection = 1+1.5*tool.pad_radius_mm/length
    dx *= projection
    dz *= projection
    tip = math.hypot(dx, dz)
    stress = 6*length/(width*height)*(normal/height+axial/width)
    clearance = min(tool.margin_mm, case.deflection_limit_mm)
    ratio = min(clearance/tip, case.bending_limit_mpa/stress)
    issues = []
    if tip >= clearance:
        issues.append("jaw_deflection")
    if stress >= case.bending_limit_mpa:
        issues.append("jaw_bending")
    return dict(minimum_normal_per_jaw_n=normal, contact_mm=contact, tip_dx_mm=dx, tip_dz_mm=dz, tip_mm=tip,
                deflection_budget_mm=clearance, corner_stress_mpa=stress,
                axial_bound_n=ratio*case.axial_demand_n, issues=issues, strength_verified=False)


class RingEnvelope(Strict):
    basis: Label
    shoulder_span_mm: Length
    groove_mm: Length
    root_diameter_mm: Length
    ring_mm: Length
    envelope_radius_mm: Length
    opening_radius_mm: Length
    approach_mm: Length

    @model_validator(mode="after")
    def limits(self):
        if self.opening_radius_mm < self.envelope_radius_mm:
            raise ValueError("opening cover smaller than seated ring")
        return self


class ClevisDesign(Strict):
    basis: Label
    pitch: RingFile
    source: ClevisDimensions
    row_y_mm: Coordinate
    number: Label
    material: Label
    material_density_kg_m3: Length | None = None
    increment_mm: Length
    max_length_mm: Length
    max_width_mm: Length
    wall_loss_mm: Length
    tool_extra_mm: Length
    feed_margin_mm: Length = Field(default=.5, description="裸销横向送入包络每侧扩大量，仅供筛选")
    fits: ClevisFits | None = None
    tools: list[PinTool] = Field(default_factory=list, max_length=4)
    retainer: RingEnvelope | None = None
    grip_case: GripCase | None = None
    finger_search: FingerSearch | None = None
    pin_drive: PinDriveStudy | None = None
    pin_entry: PinEntry | None = None
    pin_lead: LeadSearch | None = None

    @model_validator(mode="after")
    def distinct_tools(self):
        if len({t.name for t in self.tools}) != len(self.tools):
            raise ValueError("duplicate pin tool")
        if self.finger_search and (not self.grip_case or self.finger_search.tool not in {t.name for t in self.tools}
                                   or self.finger_search.number.casefold() == self.number.casefold()):
            raise ValueError("finger search requires a known tool, load case and separate trial number")
        if self.pin_lead and (not self.pin_entry or not self.retainer or not self.finger_search or
                              self.pin_lead.number.casefold() in {self.number.casefold(),
                                                                  self.finger_search.number.casefold()}):
            raise ValueError("a lead trial needs a pin entry study, retainer and unique part number")
        if self.pin_entry and (not self.pin_drive or self.pin_entry.travel_tilt_deg < self.pin_drive.seated_tilt_deg):
            raise ValueError("pin entry requires a drive and a tilt bound covering the seated condition")
        if self.pin_drive and not (self.finger_search and self.finger_search.transport and self.fits):
            raise ValueError("pin drive requires a transport and pin limits")
        if self.finger_search and self.finger_search.transport and self.fits:
            if self.finger_search.transport.contact_span_min_mm > self.fits.pin_mm[0]:
                raise ValueError("minimum contact span exceeds the minimum pin diameter")
        if self.retainer and self.fits and self.fits.ring_mm:
            if not self.fits.ring_mm[0] <= self.retainer.ring_mm <= self.fits.ring_mm[1]:
                raise ValueError("ring outside declared thickness range")
        return self


def fit_screen(fits):
    """Worst-case limits. Rings are at the outer stops, with no force or deformation model."""
    issues = ["ring_seating_and_load_unverified"]
    if fits is None:
        return dict(issues=issues+["limits_missing"], retention_verified=False)

    def play(a, b, key):
        result = [round(a[0]-b[1], 9), round(a[1]-b[0], 9)]
        if result[0] <= 0:
            issues.append(key)
        return result

    report = dict(side_total_mm=play(fits.gap_mm, fits.flat_mm, "fork_binding"),
                  pin_diametral_mm=play(fits.bore_mm, fits.pin_mm, "pin_binding"),
                  retention_verified=False, issues=issues)
    if fits.eye_mm:
        report["eye_diametral_mm"] = play(fits.eye_mm, fits.pin_mm, "eye_binding")
    else:
        issues.append("eye_limits_missing")
    if fits.ring_mm:
        report["groove_free_mm"] = play(fits.groove_mm, fits.ring_mm, "ring_binding")
        span = [a+2*(b-c) for a, b, c in zip(fits.shoulders_mm, fits.groove_mm, reversed(fits.ring_mm))]
        outer = [a+2*b for a, b in zip(fits.gap_mm, fits.ear_mm)]
        report["outer_stop_float_mm"] = play(span, outer, "no_axial_float")
    else:
        issues.append("ring_limits_missing")
    return report


def walls(d):
    radius = d.head_bore_mm/2
    x = (d.length_mm-d.pitch_mm)/2
    y = d.width_mm/2
    # Supporting half planes give a conservative bound even beyond a chamfer endpoint.
    return dict(end_mm=x-radius, side_mm=y-radius, corner_mm=(x+y-d.corner_mm)/math.sqrt(2)-radius,
                slot_mm=(d.pitch_mm-d.gap_mm)/2-radius)


def size_blank(spec):
    d = spec.source
    screen = hole_edge_screen_mm(d.clearance_bore_mm)
    required = screen + spec.wall_loss_mm + d.head_bore_mm/2
    step = spec.increment_mm

    def steps(delta):
        return max(0, math.ceil(delta/step-1e-10))

    # Minimize rectangular stock area. At fixed total growth the product is
    # concave in the length increment, so check both ends of the feasible range.
    i = steps(2*required + d.pitch_mm-d.length_mm)
    j = steps(2*required-d.width_mm)
    total = max(i+j, steps(2*(math.sqrt(2)*required+d.corner_mm)+d.pitch_mm-d.length_mm-d.width_mm))
    cap_x = math.floor((spec.max_length_mm-d.length_mm)/step+1e-10)
    cap_y = math.floor((spec.max_width_mm-d.width_mm)/step+1e-10)
    low, high = max(i, total-cap_y), min(total-j, cap_x)
    if low > high:
        raise ValueError("blank exceeds stock limits")
    choices = [(d.length_mm+k*step, d.width_mm+(total-k)*step) for k in (low, high)]
    length, width = min(choices, key=lambda xy: xy[0]*xy[1])
    new = ClevisDimensions.model_validate(dict(d.model_dump(), length_mm=length, width_mm=width))
    remaining = min(walls(new).values())-spec.wall_loss_mm
    if remaining < screen-1e-9:
        raise ValueError("insufficient wall to slot or stock edge")
    return new, dict(original=walls(d), trial=walls(new), screen_mm=screen, remaining_mm=remaining,
                     basis=spec.basis, wall_loss_mm=spec.wall_loss_mm, strength_verified=False)
