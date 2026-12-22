"""One-dimensional closure of a direct cylinder drive with a fully supported carriage."""
from __future__ import annotations

from fractions import Fraction
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


# Keep the input range finite even after sums and differences.
_Length = Annotated[float, Field(ge=-1e9, le=1e9)]
_Interval = Annotated[list[_Length], Field(min_length=2, max_length=2)]
_Allowance = Annotated[float, Field(ge=0, le=1e9)]


class _Input(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False, revalidate_instances="always")


class AxisBudget(_Input):
    """Independent worst-case losses in each relative clearance, in mm."""

    basis: str = Field(pattern=r"\S")
    guide_error_mm: _Allowance
    guide_reserve_mm: _Allowance
    drive_error_mm: _Allowance
    retract_reserve_mm: _Allowance
    extend_reserve_mm: _Allowance
    stop_errors_mm: dict[str, _Allowance]


class RigidStop(_Input):
    """Already verified transverse overlap. Motion toward the stop decreases clearance."""

    name: str = Field(pattern=r"\S")
    basis: str = Field(pattern=r"\S")
    toward: Literal["+", "-"]
    fixed_face_mm: _Length
    moving_face_mm: _Length


class GuidedAxis(_Input):
    basis: str = Field(pattern=r"\S")
    axis: Literal["X", "Y", "Z"]
    extends_toward: Literal["+", "-"]
    rail_mm: _Interval
    carriage_mm: _Interval
    retracted_tip_mm: _Length
    mating_face_mm: _Length
    projection_mm: float = Field(ge=0, le=1e9)
    stroke_mm: float = Field(gt=0, le=1e9)
    required_offsets_mm: _Interval | None = None
    stops: list[RigidStop] = Field(default_factory=list)

    @model_validator(mode="after")
    def intervals(self):
        if any(lo >= hi for lo, hi in (self.rail_mm, self.carriage_mm)):
            raise ValueError("rail and carriage each require increasing end coordinates")
        if self.required_offsets_mm is not None and self.required_offsets_mm[0] > self.required_offsets_mm[1]:
            raise ValueError("requested offsets must be ordered from low to high")
        if len({s.name.strip().casefold() for s in self.stops}) != len(self.stops):
            raise ValueError("duplicate stop name")
        return self


def _datum_study(requested, guide, drive, stops):
    """Translate fixed geometry along the world axis, retaining both targets and zero."""
    if requested is None:
        return None
    start, end = min(0, requested[0]), max(0, requested[1])
    # Each interval is a limit on moving-group displacement. Translating the
    # fixed group by d changes [lo, hi] to [lo+d, hi+d].
    lows = [("guide", guide[0]), ("drive", drive[0])]
    highs = [("guide", guide[1]), ("drive", drive[1])]
    for stop, offset in stops:
        (lows if stop.toward == "-" else highs).append(("stop:" + stop.name, offset))
    lo = max(value for _, value in lows)
    hi = min(value for _, value in highs)
    left, right = end - hi, start - lo
    feasible = left <= right
    nearest = min(max(0, left), right) if feasible else None
    blockers = [key for key, value in lows if value > start]
    blockers.extend(key for key, value in highs if value < end)
    individual = []
    for stop, offset in stops:
        if blockers == ["stop:" + stop.name]:
            # A single stop may only remove its own violation. A point contact
            # does not establish adjustment range or positive running clearance.
            target = start if stop.toward == "-" else end
            individual.append(dict(name=stop.name, shift_mm=float(target-offset),
                                   contact_offset_mm=float(target)))
    return dict(covered_offsets_mm=[float(start), float(end)], blockers=blockers,
                fixed_group_shift_mm=[float(left), float(right)] if feasible else None,
                closest_shift_mm=float(nearest) if feasible else None,
                shift_window_width_mm=float(right-left) if feasible else None,
                span_shortfall_mm=float(max(0, left-right)),
                lower_shift_limits=[key for key, value in highs if value == hi],
                upper_shift_limits=[key for key, value in lows if value == lo],
                single_stop_trials=individual, production_release=False)


def _budget_limits(budget, sign, guide, drive, stops):
    def mm(value):
        return Fraction(str(value))

    rail = mm(budget.guide_error_mm) + mm(budget.guide_reserve_mm)
    retract = mm(budget.drive_error_mm) + mm(budget.retract_reserve_mm)
    extend = mm(budget.drive_error_mm) + mm(budget.extend_reserve_mm)
    low, high = (retract, extend) if sign > 0 else (extend, retract)
    guide = guide[0]+rail, guide[1]-rail
    drive = drive[0]+low, drive[1]-high
    tightened = [(s, offset + (1 if s.toward == "-" else -1)*mm(budget.stop_errors_mm[s.name]))
                 for s, offset in stops]
    return guide, drive, tightened


def _budget_study(budget, requested, sign, guide, drive, stops):
    if set(budget.stop_errors_mm) != {s.name for s, _ in stops}:
        raise ValueError("supply exactly one error bound for each stop")
    if requested is None:
        return dict(budget=budget.model_dump(), evaluated=False, production_release=False)

    start, end = min(0, requested[0]), max(0, requested[1])
    guide, drive, tightened = _budget_limits(budget, sign, guide, drive, stops)
    common = _datum_study(requested, guide, drive, tightened)
    for trial in common["single_stop_trials"]:
        # The limiting position is the extreme of the stop error band, not
        # the nominal contact location after the proposed adjustment.
        trial["worst_case_contact_offset_mm"] = trial.pop("contact_offset_mm")
    # Keep the rail and all fixed stops in one group. The actuator may
    # alternatively move on its own bracket relative to the same world datum.
    rail_low, rail_high = guide
    for s, offset in tightened:
        if s.toward == "-":
            rail_low = max(rail_low, offset)
        else:
            rail_high = min(rail_high, offset)

    def window(interval):
        left, right = end-interval[1], start-interval[0]
        if left > right:
            return None
        return [float(left), float(right)]

    fixed = (rail_low, rail_high)
    drive_window = window(drive)
    return dict(budget=budget.model_dump(), evaluated=True, production_release=False,
                current_fits=not common["blockers"], fixed_group=common,
                rail_and_stops_shift_mm=window(fixed), independent_drive_shift_mm=drive_window,
                drive_only_shift_mm=drive_window if rail_low <= start and rail_high >= end else None,
                drive_span_shortfall_mm=float(max(0, end-start-(drive[1]-drive[0]))),
                rail_and_stops_span_shortfall_mm=float(max(0, end-start-(rail_high-rail_low))),
                drive_margin_mm=dict(retracted=float(start-drive[0] if sign > 0 else drive[1]-end),
                                     extended=float(drive[1]-end if sign > 0 else start-drive[0])),
                guide_margin_mm=[float(start-guide[0]), float(guide[1]-end)],
                stop_margin_mm={s.name: float(start-offset if s.toward == "-" else offset-end)
                                for s, offset in tightened})


def _axis_limits(req):
    sign = 1 if req.extends_toward == "+" else -1

    def mm(x):
        return Fraction(str(x))

    tip, face, projection, stroke = map(mm, (req.retracted_tip_mm, req.mating_face_mm,
                                           req.projection_mm, req.stroke_mm))
    rail_lo, rail_hi = map(mm, req.rail_mm)
    block_lo, block_hi = map(mm, req.carriage_mm)
    guide_lo, guide_hi = rail_lo - block_lo, rail_hi - block_hi
    gap = sign * (face - tip)
    extension = gap + projection
    drive_lo, drive_hi = sorted((-sign * extension, sign * (stroke - extension)))
    return sign, gap, extension, stroke, (guide_lo, guide_hi), (drive_lo, drive_hi)


def plan_guided_axis(request: GuidedAxis | dict, *, budget: AxisBudget | dict | None = None) -> dict:
    """Use world coordinates. Positive extension is along the cylinder direction.

    At closure the tip projects past the moving mating face by projection_mm.
    A load offset t changes required extension by sign*t. Both the guide and
    cylinder have closed limits. No seal, thread, actuator force or collision
    capacity is inferred from this idealized model.
    """
    req = GuidedAxis.model_validate(request)
    sign, gap, extension, stroke, guide, drive = _axis_limits(req)
    guide_lo, guide_hi = guide
    drive_lo, drive_hi = drive

    def bounds(lo, hi):
        return [float(lo), float(hi)] if lo <= hi else None

    def mm(x):
        return Fraction(str(x))

    lo, hi = max(guide_lo, drive_lo), min(guide_hi, drive_hi)
    issues = []
    if not guide_lo <= 0 <= guide_hi:
        issues.append("reference_carriage_outside_rail")
    if not 0 <= extension <= stroke:
        issues.append("reference_face_unreachable")
    free = bounds(lo, hi)
    contacts = []
    stops = []
    requested = list(map(mm, req.required_offsets_mm)) if req.required_offsets_mm is not None else None
    beyond_stop = False
    for stop in req.stops:
        offset = mm(stop.fixed_face_mm) - mm(stop.moving_face_mm)
        stops.append((stop, offset))
        gap_at_reference = offset if stop.toward == "+" else -offset
        if stop.toward == "+":
            hi = min(hi, offset)
            if requested and requested[1] > offset:
                beyond_stop = True
        else:
            lo = max(lo, offset)
            if requested and requested[0] < offset:
                beyond_stop = True
        if gap_at_reference < 0:
            issues.append("reference_stop_overlap:" + stop.name)
        contacts.append(dict(name=stop.name, reference_clearance_mm=float(gap_at_reference),
                             contact_offset_mm=float(offset), contact_extension_mm=float(extension + sign*offset)))
    if lo > hi:
        issues.append("no_common_position")
    elif lo == hi:
        issues.append("no_travel")
    margins = None
    if requested is None:
        issues.append("required_offsets_unknown")
    else:
        start, end = requested
        margins = [float(start-lo), float(hi-end)]
        if start < guide_lo or end > guide_hi:
            issues.append("requested_beyond_guide")
        if start < drive_lo or end > drive_hi:
            issues.append("requested_beyond_stroke")
        if beyond_stop:
            issues.append("requested_beyond_stop")
    study = None
    if budget is not None:
        study = _budget_study(AxisBudget.model_validate(budget), requested, sign,
                              (guide_lo, guide_hi), (drive_lo, drive_hi), stops)
        if study["evaluated"] and not study["current_fits"]:
            issues.append("axis_budget_insufficient")
    return dict(status="hold" if issues else "review_only", production_release=False, budget_study=study,
                request=req.model_dump(mode="json"), issues=issues, retracted_tip_gap_mm=float(gap),
                reference_extension_mm=float(extension), extension_remaining_mm=float(stroke-extension),
                guide_offsets_mm=bounds(guide_lo, guide_hi), drive_offsets_mm=bounds(drive_lo, drive_hi),
                before_stops_mm=free, contacts=contacts,
                datum_study=_datum_study(requested, (guide_lo, guide_hi), (drive_lo, drive_hi), stops),
                common_offsets_mm=bounds(lo, hi), offset_margins_mm=margins)


class HandoffVariant(_Input):
    drive: GuidedAxis
    budget: AxisBudget


class GuidedHandoff(_Input):
    """One shared shift of the pickup position. Frame, cylinder and stops stay fixed."""

    basis: str = Field(pattern=r"\S")
    allowed_shift_mm: _Interval
    variants: dict[str, HandoffVariant] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def compatible(self):
        if self.allowed_shift_mm[0] > self.allowed_shift_mm[1]:
            raise ValueError("allowed setup shifts must be ordered")
        if len({v.drive.axis for v in self.variants.values()}) != 1:
            raise ValueError("all pickup offsets must use the same signed coordinate axis")
        for name, variant in self.variants.items():
            travel = variant.drive.required_offsets_mm
            if not name.strip() or not travel or not travel[0] <= 0 <= travel[1] or travel[0] == travel[1]:
                raise ValueError("each named drive needs a relative travel interval including pickup at zero")
            if set(variant.budget.stop_errors_mm) != {s.name for s in variant.drive.stops}:
                raise ValueError("supply exactly one error bound for each stop")
        return self


def plan_guided_handoff(request: GuidedHandoff | dict) -> dict:
    """Translate the entire commanded travel, never require traversing the archived pose."""
    req = GuidedHandoff.model_validate(request)

    def mm(x):
        return Fraction(str(x))

    def interval(lo, hi):
        return [float(lo), float(hi)] if lo <= hi else None

    low, high = map(mm, req.allowed_shift_mm)
    rows = {}
    drives = {}
    for name, variant in req.variants.items():
        axis = variant.drive
        sign, _, extension, _, guide, drive = _axis_limits(axis)
        stops = [(s, mm(s.fixed_face_mm) - mm(s.moving_face_mm)) for s in axis.stops]
        guide, drive, stops = _budget_limits(variant.budget, sign, guide, drive, stops)
        start, end = map(mm, axis.required_offsets_mm)
        # For a stationary receiver, [shift + start, shift + end] must be
        # contained in every tightened interval, including one-sided stops.
        lower = {"rail": guide[0], "drive": drive[0]}
        upper = {"rail": guide[1], "drive": drive[1]}
        for stop, position in stops:
            (lower if stop.toward == "-" else upper)["stop:" + stop.name] = position
        lo, hi = max(lower.values()) - start, min(upper.values()) - end
        low, high = max(low, lo), min(high, hi)
        drives[name] = (start, end, sign, extension)
        rows[name] = dict(shift_window_mm=interval(lo, hi), reference_fits=lo <= 0 <= hi,
                          lower_limits=[k for k, x in lower.items() if x == lo + start],
                          upper_limits=[k for k, x in upper.items() if x == hi + end],
                          reference_stop_gaps_mm={s.name: float((1 if s.toward == "+" else -1) *
                              (mm(s.fixed_face_mm) - mm(s.moving_face_mm))) for s in axis.stops})
    shift = min(max(0, low), high) if low <= high else None
    if shift is not None:
        for name, (start, end, sign, extension) in drives.items():
            motion = [shift + start, shift + end]
            rows[name].update(head_offsets_mm=list(map(float, motion)),
                              pickup_extension_mm=float(extension + sign * shift),
                              extension_range_mm=sorted(float(extension + sign * x) for x in motion))
    return dict(status="hold" if shift is None else "review_only", motion_authorized=False,
                production_release=False, request=req.model_dump(mode="json"), variants=rows,
                common_shift_mm=interval(low, high), shortfall_mm=float(max(0, low - high)),
                nearest_shift_mm=float(shift) if shift is not None else None)
