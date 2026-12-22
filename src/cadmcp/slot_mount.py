"""Screen declared paired rim axes against measured slot mouths at a saved pose."""
import math
from decimal import Decimal
from typing import Literal

from pydantic import Field, model_validator

from .ir.assembly_resolve import apply, invert_rigid, matmul
from .ir.common import Strict
from .joint_loads import Vector
from .joint_preload import Positive, Source
from .slot_layout import Allowance, Position
from .slot_readback import Matrix
from .slot_travel import _common_travel
from .stepped_joint import _dot, _rigid_matrix, _unit

_TOL = 1e-5


class RimPair(Strict):
    plate_opening: Literal["slot", "round"] = "slot"
    name: Source
    contact_mm: Vector
    back_mm: Vector
    axis: Vector
    radius_mm: Positive


class WebTrial(Strict):
    pitch_step_mm: Positive = Field(ge=1e-4)
    min_web_mm: Positive
    web_loss_mm: Allowance


class SlotShiftRequest(Strict):
    baseline_file: Source
    baseline_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    reference_file: Source
    part_no: Source = Field(pattern=r"^[^\W_][\w.-]{0,79}$")
    grid_mm: Positive = Field(ge=1e-4)
    min_web_mm: Positive
    web_loss_mm: Allowance
    export_step: bool = False
    summary_only: bool = False

    @model_validator(mode="after")
    def output_mode(self):
        if self.summary_only and self.export_step:
            raise ValueError("summary_only excludes STEP export")
        return self


class MountLimits(Strict):
    web_trial: WebTrial | None = None
    basis: Source
    required_mm: tuple[Position, Position]
    rod_diameter_growth_mm: Allowance
    reference_diameter_loss_mm: Allowance
    reference_eccentricity_mm: Allowance
    width_loss_mm: Allowance
    pitch_loss_mm: Allowance
    axial_error_mm: Allowance
    transverse_error_mm: Allowance
    radial_reserve_mm: Allowance

    @model_validator(mode="after")
    def ordered(self):
        lo, hi = self.required_mm
        if not lo <= 0 <= hi or lo == hi:
            raise ValueError("expected nonzero rod travel containing zero")
        return self


class SlotMount(Strict):
    limits: MountLimits | None = None
    basis: Source
    reference_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    reference_configuration: Source
    reference_to_assembly_mm: Matrix
    plate_to_assembly_mm: Matrix
    travel_direction_plate: Vector
    trial_rod_diameter_mm: Positive
    rims: list[RimPair] = Field(min_length=1, max_length=64)


def _diff(a, b):
    return [x-y for x, y in zip(a, b)]


def _along(v, direction):
    amount = _dot(v, direction)
    return amount, math.dist(v, [amount*x for x in direction])


def _candidates(slots, point, inward, travel, rod, kind):
    for index, slot in enumerate(slots):
        for entry, other in (slot["openings"], slot["openings"][::-1]):
            depth, skew = _along(_diff(other["center_mm"], entry["center_mm"]), inward)
            if depth <= _TOL or skew > _TOL:
                continue
            span = 0.
            if kind == "slot":
                span, skew = _along(_diff(*entry["end_centers_mm"]), travel)
                if skew > _TOL or abs(span) <= _TOL:
                    continue
            delta = _diff(point, entry["center_mm"])
            normal = _dot(delta, inward)
            if abs(normal) > _TOL:
                continue
            axial, transverse = _along(_diff(delta, [normal*x for x in inward]), travel)
            gap = slot["width_mm"]/2 - math.hypot(transverse, max(0., abs(axial)-abs(span)/2))
            if gap >= 0:
                trial = dict(width_mm=slot["width_mm"], center_distance_mm=abs(span),
                             rod_diameter_mm=rod, axial_offset_mm=axial, transverse_offset_mm=transverse)
                identity = (dict(slot_index=index, slot_midpoint_mm=slot["center_mm"]) if kind == "slot"
                            else dict(bore_index=index, bore_midpoint_mm=slot["center_mm"], depth_mm=depth))
                yield dict(**identity, radial_margin_mm=gap-rod/2, trial=trial)


def _d(x):
    return Decimal(str(x))


def _bounded_travel(mount, trials):
    """Intersect signed intervals over independent, bounded position and size errors."""
    req = mount.limits
    diameter = _d(mount.trial_rod_diameter_mm) + _d(req.rod_diameter_growth_mm)
    radius = diameter / 2 + _d(req.radial_reserve_mm)
    requested_lo, requested_hi = map(_d, req.required_mm)
    rows, bounds, issues = [], [], set()
    for rim, slot in zip(mount.rims, trials, strict=True):
        bore = 2 * _d(rim.radius_mm) - _d(req.reference_diameter_loss_mm)
        width = _d(slot["width_mm"]) - _d(req.width_loss_mm)
        circular = rim.plate_opening == "round"
        pitch = Decimal(0) if circular else _d(slot["center_distance_mm"]) - _d(req.pitch_loss_mm)
        if min(bore, width) <= 0 or (not circular and pitch <= 0):
            raise ValueError("allowances leave nonpositive rim diameter, slot width or pitch")
        reference = bore / 2 - radius - _d(req.reference_eccentricity_mm)
        lateral = abs(_d(slot["transverse_offset_mm"])) + _d(req.transverse_error_mm)
        clearance = width / 2 - radius
        row = dict(name=rim.name, reference_margin_mm=float(reference),
                   lateral_margin_mm=float(clearance - lateral), slot_interval_mm=None)
        rows.append(row)
        if reference < 0:
            issues.add("reference_clearance")
        if clearance < lateral:
            issues.add("round_bore_or_location" if circular else "slot_width_or_location")
            continue
        arc = ((clearance - lateral) * (clearance + lateral)).sqrt()
        reach = pitch / 2 + arc - _d(req.axial_error_mm)
        axial = _d(slot["axial_offset_mm"])
        lo, hi = -axial - reach, -axial + reach
        # With unchanged midpoint both ends extend equally when pitch increases.
        extra = 2 * max(Decimal(0), lo - requested_lo, requested_hi - hi)
        if not circular:
            row["symmetric_pitch_increase_mm"] = float(extra)
        if extra:
            issues.add("retained_bore_limits_travel" if circular else "required_travel")
        if lo <= hi:
            row["slot_interval_mm"] = [float(lo), float(hi)]
            bounds.append((lo, hi))
    interval = None
    if len(bounds) == len(rows) and "reference_clearance" not in issues:
        low, high = max(x for x, _ in bounds), min(y for _, y in bounds)
        if low <= high:
            interval = [float(low), float(high)]
    return dict(axes=rows, interval_mm=interval, issues=sorted(issues),
                covers_required=not issues, production_release=False)


def _shift_plan(mount, rows, normals, travel):
    """Intersect allowed side shifts for a single row of parallel slot cuts.

    Only the selected cuts move. Rods, plate frame and other openings stay put.
    At an end cap the remaining transverse reach depends on axial travel.
    """
    n = normals[0]
    if any(math.dist(n, v) > 1e-8 for v in normals):
        return None
    side = _unit([n[1]*travel[2]-n[2]*travel[1], n[2]*travel[0]-n[0]*travel[2],
                  n[0]*travel[1]-n[1]*travel[0]])
    req = mount.limits
    start, end = map(_d, req.required_mm if req else (0, 0))
    bounds, signed = [], []
    for rim, row in zip(mount.rims, rows, strict=True):
        candidate, = row["candidates"]
        trial = candidate["trial"]
        point = row["contact_plate_mm"]
        if abs(_dot(_diff(point, rows[0]["contact_plate_mm"]), n)) > _TOL:
            return None
        offset = _d(_dot(_diff(point, candidate["slot_midpoint_mm"]), side))
        radius = _d(trial["rod_diameter_mm"])/2
        width = _d(trial["width_mm"])
        pitch = _d(trial["center_distance_mm"])
        axial = _d(trial["axial_offset_mm"])
        excursion = max(abs(axial+start), abs(axial+end))
        if req:
            radius += _d(req.rod_diameter_growth_mm)/2 + _d(req.radial_reserve_mm)
            width -= _d(req.width_loss_mm)
            pitch -= _d(req.pitch_loss_mm)
            excursion += _d(req.axial_error_mm)
        reference = _d(rim.radius_mm) - radius
        if req:
            reference -= _d(req.reference_diameter_loss_mm)/2 + _d(req.reference_eccentricity_mm)
        clearance = width/2 - radius
        beyond = max(Decimal(0), excursion-pitch/2)
        if reference < 0 or pitch <= 0 or clearance < beyond:
            return None
        reach = ((clearance-beyond)*(clearance+beyond)).sqrt()
        if req:
            reach -= _d(req.transverse_error_mm)
        if reach < 0:
            return None
        bounds.append((offset-reach, offset+reach))
        signed.append(offset)
    lo = max(a for a, _ in bounds)
    hi = min(b for _, b in bounds)
    if lo >= hi or lo <= 0 <= hi:
        return None
    shift = (lo+hi)/2
    trials = [dict(row["candidates"][0]["trial"], transverse_offset_mm=float(abs(delta-shift)))
              for row, delta in zip(rows, signed, strict=True)]
    bounded = _bounded_travel(mount, trials) if req else None
    if bounded and not bounded["covers_required"]:
        return None
    return dict(scope="matched_slot_cuts_only", slot_indices=[r["candidates"][0]["slot_index"] for r in rows],
                transverse_axis_plate=side, shift_interval_mm=[float(lo), float(hi)],
                shift_plate_mm=[float(shift)*v for v in side], travel=_common_travel(trials, allow_round=True),
                bounded=bounded, geometry_verified=False, production_release=False)


def screen_mount(slots, mount, bores=()):
    transform = matmul(invert_rigid(_rigid_matrix(mount.plate_to_assembly_mm)),
                       _rigid_matrix(mount.reference_to_assembly_mm))
    travel = _unit(mount.travel_direction_plate)
    if len({r.name for r in mount.rims}) != len(mount.rims):
        raise ValueError("duplicate reference rim name")
    rows, issues, used, trials, normals = [], [], set(), [], []
    for rim in mount.rims:
        direction, skew = _along(_diff(rim.contact_mm, rim.back_mm), _unit(rim.axis))
        if abs(direction) <= _TOL or skew > _TOL:
            raise ValueError("noncoaxial or coincident reference rims")
        point = apply(transform, rim.contact_mm)
        v = _diff(point, apply(transform, rim.back_mm))
        length = math.hypot(*v)
        if length <= _TOL:
            raise ValueError("unresolved transformed rim axis")
        inward = _unit([x/length for x in v])
        normals.append(inward)
        if abs(_dot(inward, travel)) > 1e-8:
            raise ValueError("travel is not perpendicular to reference axis")
        rod = mount.trial_rod_diameter_mm
        circular = rim.plate_opening == "round"
        matches = list(_candidates(bores if circular else slots, point, inward, travel, rod, rim.plate_opening))
        row = dict(name=rim.name, plate_opening=rim.plate_opening, contact_plate_mm=point,
                   reference_radial_margin_mm=rim.radius_mm-rod/2,
                   candidates=matches)
        rows.append(row)
        if len(matches) != 1:
            issues.append(("ambiguous_" if matches else "no_matching_") + ("bore" if circular else "slot"))
            continue
        match, = matches
        key = (rim.plate_opening, match["bore_index" if circular else "slot_index"])
        if key in used:
            issues.append("shared_bore" if circular else "shared_slot")
        used.add(key)
        if min(match["radial_margin_mm"], row["reference_radial_margin_mm"]) < 0:
            issues.append("trial_rod_interference")
        trials.append(match["trial"])
    result = dict(
        axes=rows, slots_without_selected_axis=[i for i in range(len(slots)) if ("slot", i) not in used],
        travel=_common_travel(trials, allow_round=True) if not issues else None, issues=sorted(set(issues)),
        scope="declared_rims_and_nominal_rods_only", production_release=False,
    )
    if mount.limits is not None:
        result["scope"] = "declared_rims_and_bounded_parallel_translation"
        result["bounded"] = None
        if not issues:
            result["bounded"] = _bounded_travel(mount, trials)
            if result["bounded"]["issues"]:
                result["issues"].append("mount_limits_review")
    if (result["issues"] in (["trial_rod_interference"], ["mount_limits_review"])
            and len(used) == len(rows) and all(r.plate_opening == "slot" for r in mount.rims)):
        if shift := _shift_plan(mount, rows, normals, travel):
            result["slot_shift_trial"] = shift
    return result
