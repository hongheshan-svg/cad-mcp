"""Locate a guide and a directly coupled cylinder on a new support.

The fixed stop is at the low end, the cylinder extends toward it. The high
position is defined by a specified residual extension, not an inferred stop.
All axial coordinates are in the same assembly frame as the guided axis.
"""
from __future__ import annotations

from fractions import Fraction
from math import ceil, floor, lcm
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .drawing_scope import spec_digest
from .guided_axis import AxisBudget, plan_guided_axis
from .ir import PartSpec
from .pneumatic_screen import Source
from .catalogs.rail import RailCatalog, check_rail_screw, compare_rail
from .rail_mount import RailMount
from .rail_parking import plan_parking
from .selection_order import screening_only
from .transfer import TransferRequest, plan_transfer

_Coordinate = Annotated[float, Field(ge=-1e8, le=1e8)]
_Reserve = Annotated[float, Field(ge=0, le=1e8)]


class TraverseHardware(BaseModel):
    """Same carriage envelope, mounting section and retracted rod datum."""
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False, revalidate_instances="always")

    basis: Source
    stroke_mm: float = Field(gt=0, le=1e8)
    rail_length_mm: float = Field(gt=0, le=1e8)
    hole_offsets_mm: list[_Reserve] = Field(min_length=2)

    @model_validator(mode="after")
    def stations(self):
        xs = self.hole_offsets_mm
        if not 0 < xs[0] or xs[-1] >= self.rail_length_mm or any(x >= y for x, y in zip(xs, xs[1:])):
            raise ValueError("replacement holes must increase from the low rail end")
        return self


class TraverseBlank(BaseModel):
    """A centered plate whose local X points down the travel axis toward the stop."""
    model_config = ConfigDict(strict=True, extra="forbid", revalidate_instances="always")

    part: PartSpec
    trial_name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]*$")
    trial_part_no: str = Field(pattern=r"^TEST-[A-Za-z0-9_-]+$")
    trial_title: Source
    length_parameter: Source
    rail_first_parameter: Source
    fixed_from_high: list[Source]
    rail_feature: Source

    @model_validator(mode="after")
    def distinct(self):
        names = [self.length_parameter, self.rail_first_parameter, *self.fixed_from_high]
        if len(names) != len(set(names)) or any(n not in self.part.parameters for n in names):
            raise ValueError("each plate control needs a distinct existing parameter")
        if (self.part.name.casefold() == self.trial_name.casefold()
                or self.part.part_no.casefold() == self.trial_part_no.casefold()
                or self.part.category != "machined"):
            raise ValueError("expected a manufactured part with a separate trial identity")
        return self


class RailEndObstacle(BaseModel):
    """A transverse overlap candidate rigidly tied to one end of the support."""
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False, revalidate_instances="always")
    name: Source
    basis: Source
    end: Literal["low", "high"]
    inset_mm: _Reserve
    error_mm: _Reserve
    clearance_mm: float = Field(gt=0, le=1e8)
    datum: Literal["rail_end", "hole_pattern"] = "rail_end"


class SupportFit(BaseModel):
    """Axial support edge requirements. The rail and extension use the same grid."""
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False, revalidate_instances="always")
    basis: Source
    edge_error_mm: _Reserve
    edge_reserve_mm: _Reserve
    step_mm: float = Field(ge=.000001, le=1e8)
    optimize_extension: bool = False
    end_obstacles: list[RailEndObstacle] = Field(default_factory=list)

    @model_validator(mode="after")
    def distinct_obstacles(self):
        if len({o.name.strip().casefold() for o in self.end_obstacles}) != len(self.end_obstacles):
            raise ValueError("duplicate rail end obstacle")
        return self


class TraverseLayout(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False, revalidate_instances="always")

    transfer: TransferRequest
    basis: Source
    support_mm: list[_Coordinate] = Field(min_length=2, max_length=2)
    rail_holes_mm: list[_Coordinate] = Field(min_length=2)
    high_extension_mm: _Reserve
    min_drive_reserve_mm: _Reserve
    min_guide_reserve_mm: _Reserve
    budget: AxisBudget | None = None
    support_fit: SupportFit | None = None
    replacement: TraverseHardware | None = None
    blank: TraverseBlank | None = None
    rail_catalog: RailCatalog | None = None
    rail_mount: RailMount | None = None

    @model_validator(mode="after")
    def check_family(self):
        if self.rail_mount and not self.rail_catalog:
            raise ValueError("rail mount requires a rail catalogue")
        if self.rail_catalog and not (self.replacement and self.blank and self.support_fit):
            raise ValueError("rail catalogue requires replacement, blank and support fit")
        if self.support_fit and not self.budget:
            raise ValueError("support fit requires a drive and guide budget")
        datum = self.transfer.traverse
        if not datum or datum.drive.extends_toward != "-":
            raise ValueError("expected direct drive extending toward the low end")
        drive = datum.drive
        if len(drive.stops) != 1 or drive.stops[0].toward != "-":
            raise ValueError("expected one fixed low stop")
        a, b = self.support_mm
        left, right = drive.rail_mm
        if not a <= left < right <= b:
            raise ValueError("existing guide must fit on the original support")
        xs = self.rail_holes_mm
        if not left < xs[0] or not xs[-1] < right or any(x >= y for x, y in zip(xs, xs[1:])):
            raise ValueError("expected ordered hole centers inside the rail")
        return self


def _mm(x):
    return Fraction(str(x))


def _make_blank(req, trial, rail_change=None):
    from . import rules
    from .ir.resolve import resolve_part

    spec = req.blank
    part = spec.part.model_copy(deep=True)
    if (part.base.type != "extrude" or part.base.profile.shape != "rect"
            or part.base.profile.width != spec.length_parameter
            or any(f.feature not in ("hole", "pocket") for f in part.features)
            or any(f.feature == "pocket" and f.profile.shape != "rect" for f in part.features)):
        raise ValueError("expected an extruded rectangular plate with holes and pockets")
    grids = [f for f in part.features if f.name == spec.rail_feature and f.feature == "hole"]
    if (len(grids) != 1 or grids[0].face != "top" or grids[0].type != "tapped"
            or getattr(grids[0].pattern, "kind", None) != "grid" or grids[0].pattern.ny != 1
            or grids[0].position_overrides):
        raise ValueError("expected a single unmodified top rail tap row")

    def geometry(resolved, ends, centers):
        low, high = ends
        middle = (high+low)/2
        box = resolved.bbox
        if max(abs(middle-box.xmax-low), abs(middle-box.xmin-high)) > 1e-7:
            raise ValueError("blank extents differ from the support")
        # Compare every non-rail feature in the fixed frame, except end holes
        # which move with their respective end face.
        locked = []
        for h in resolved.holes:
            geometry_key = (h.name, h.type, h.face, h.drill, h.nominal, h.depth, h.thread_depth,
                            h.cbore, h.csink, h.through, h.drill_point_depth)
            if h.name == spec.rail_feature:
                actual = sorted(middle-i.xyz[0] for i in h.instances)
                if len(centers) != len(actual) or any(abs(x-y) > 1e-7 for x, y in zip(actual, centers)):
                    raise ValueError("rail holes do not match the layout")
                if len({i.xyz[1:] for i in h.instances}) != 1:
                    raise ValueError("expected one axial row of rail holes")
                locked.append((None if rail_change else geometry_key, h.instances[0].xyz[1:]))
                continue
            positions = [(round(middle-x, 7) if h.face not in ("left", "right") else h.face, y, z)
                         for x, y, z in (i.xyz for i in h.instances)]
            locked.append((geometry_key, positions))
        for pocket in resolved.pockets:
            a, b, c, d = pocket["profile"].bbox2d
            locked.append((pocket["name"], pocket["face"], round(middle-a, 7),
                           round(middle-b, 7), c, d, pocket["depth"]))
        return (box.ymin, box.ymax, box.zmin, box.zmax, locked)

    old = resolve_part(part)
    fixed = geometry(old, req.support_mm, req.rail_holes_mm)
    part.name, part.part_no, part.title = spec.trial_name, spec.trial_part_no, spec.trial_title
    part.parameters[spec.length_parameter] = trial["length_mm"]
    for name in spec.fixed_from_high:
        part.parameters[name] = float(_mm(old.parameters[name])+_mm(trial["drive_shift_mm"]))
    centers = trial["hole_centers_mm"]
    part.parameters[spec.rail_first_parameter] = float(_mm(trial["support_mm"][1])-_mm(centers[-1]))
    grids[0].pattern.nx = float(len(centers))
    if rail_change:
        c, row = rail_change, grids[0]
        pitch = _mm(centers[1])-_mm(centers[0])
        if (row.pattern.dx != c.pitch_parameter or c.pitch_parameter not in part.parameters
                or c.pitch_parameter in (spec.length_parameter, spec.rail_first_parameter, *spec.fixed_from_high)
                or any(abs(_mm(b)-_mm(a)-pitch) > _mm(1e-7) for a, b in zip(centers, centers[1:]))):
            raise ValueError("replacement requires an independent uniform rail pitch")
        if c.depth_mm >= c.pilot_mm or row.thread_depth_tolerance or row.pilot_depth_tolerance:
            raise ValueError("review replacement pilot and tap depth limits")
        part.parameters[c.pitch_parameter] = float(pitch)
        row.size = c.thread
        reserved = {spec.length_parameter, spec.rail_first_parameter, c.pitch_parameter, *spec.fixed_from_high}
        for field, value in (("depth", c.pilot_mm), ("thread_depth", c.depth_mm)):
            key = getattr(row, field)
            if isinstance(key, str):
                if key not in part.parameters or key in reserved:
                    raise ValueError("replacement depth needs an independent parameter")
                part.parameters[key] = value
                reserved.add(key)
            else:
                setattr(row, field, value)
    updated = PartSpec.model_validate(part.model_dump())
    resolved = resolve_part(updated)
    if fixed != geometry(resolved, trial["support_mm"], centers):
        raise ValueError("support interfaces moved or changed")
    if rail_change:
        tapped, = [h for h in resolved.holes if h.name == spec.rail_feature]
        # Even the deepest underside relief must leave stock below the drill point.
        relief = max((p["depth"] for p in resolved.pockets if p["face"] == "bottom"), default=0.)
        floor_mm = resolved.bbox.zmax-resolved.bbox.zmin-relief-tapped.depth-tapped.drill_point_depth
        if floor_mm < rail_change.minimum_floor_mm-1e-7:
            raise ValueError("replacement pilot point leaves insufficient floor")
        trial["rail_floor_lower_mm"] = floor_mm
    findings = rules.summarize(rules.check_part(resolved))
    if not findings["passed"]:
        raise ValueError(f"support rules failed: {findings['findings']}")
    return dict(part=updated.model_dump(mode="json"), mass_kg=resolved.mass_kg, rules=findings,
                mass_change_kg=resolved.mass_kg-old.mass_kg, requires_new_drawing=True)


def _fit_grid(step, drive_min, drive_max, edge_low, edge_high, guide_low, guide_high, *, extension_cap=None):
    """Largest common surplus over six axial limits, then shortest support.

    x is high-end extension, y is rail shift. The support high end and
    both piston extremes translate by x. Hence y >= edge_low and
    guide_low <= y-x <= min(edge_high, guide_high).
    All attainable margins are integer multiples of 1/scale.
    """
    scale = lcm(*(v.denominator for v in (step, drive_min, drive_max, edge_low,
                                         edge_high, guide_low, guide_high)))

    def solve(ticks):
        margin = Fraction(ticks, scale)
        bottom = ceil((edge_low+margin)/step)
        left = ceil((guide_low+margin)/step)
        right = floor((min(edge_high, guide_high)-margin)/step)
        first = max(ceil((drive_min+margin)/step), bottom-right)
        last = floor((drive_max-margin)/step)
        if extension_cap is not None:
            last = min(last, floor(extension_cap/step))
        if first > last or left > right:
            return None
        return first, last, max(bottom, first+left), first+right

    bounds = solve(0)
    if bounds is None:
        return None
    good, bad = 0, floor((drive_max-drive_min)*scale/2)+1
    while bad-good > 1:
        mid = (good+bad)//2
        if solve(mid) is None:
            bad = mid
        else:
            good = mid
    first, _, low, high = solve(good)
    return (first*step, ((low+high)//2)*step, Fraction(good, scale),
            [float(v*step) for v in bounds[:2]])


@screening_only
def plan_traverse_layout(request: TraverseLayout | dict, *, support_limit_mm=None, rail_change=None) -> dict:
    """Balance full-stroke and support clearances subject to operating reserves.

    Keep the low support end, the moving coupling and the stop fixed. Change
    only the high support end, with the actuator rigidly attached to that end.
    A feasible result is a geometry study and never an actuator selection.
    """
    req = TraverseLayout.model_validate(request)
    source = req.transfer
    initial = plan_transfer(source)
    before = initial["axis_checks"]["Traverse"]
    axis = source.traverse.drive
    index = "XY".index(axis.axis)
    origin = _mm(source.traverse.reference_mm)
    low, high = sorted(_mm(point.xyz_mm[index]) - origin for point in (source.pickup, source.delivery))
    stop, = axis.stops
    ext = _mm(req.high_extension_mm)
    low_ext = ext + high - low
    option = req.replacement
    catalog = req.rail_catalog
    comparison = compare_rail(catalog, option) if catalog else None
    # Rail holes locate the part. A longer cut consumes edge space and a
    # shorter cut reduces support under the carriage, without moving taps.
    cut_growth = _mm(catalog.end_upper_mm) if catalog else 0
    cut_loss = -_mm(catalog.end_lower_mm) if catalog else 0
    stroke = option.stroke_mm if option else axis.stroke_mm
    remaining = _mm(stroke) - low_ext
    tip = high + _mm(axis.mating_face_mm) - _mm(axis.projection_mm) + ext
    growth = tip - _mm(axis.retracted_tip_mm)
    start, old_end = map(_mm, req.support_mm)
    end = old_end + growth
    left, right = map(_mm, axis.rail_mm)
    holes = list(map(_mm, req.rail_holes_mm))
    if option:
        right = left + _mm(option.rail_length_mm)
        holes = [left+_mm(dx) for dx in option.hole_offsets_mm]
    first, last = map(_mm, axis.carriage_mm)
    # Each of four clearances has slope +1 or -1. Maximize their minimum
    # at the crossing, clamped to legal shifts for the commanded positions.
    lower, upper = start-left, end-right
    low_space, high_space = first+low-left, right-last-high
    limit = _mm(req.min_guide_reserve_mm)
    retract_min = extend_min = _mm(req.min_drive_reserve_mm)
    if req.budget is not None:
        budget = req.budget
        if set(budget.stop_errors_mm) != {stop.name}:
            raise ValueError("supply the low stop error bound under its exact name")
        limit = max(limit, _mm(budget.guide_reserve_mm) + _mm(budget.guide_error_mm))
        retract_min = max(retract_min, _mm(budget.retract_reserve_mm) + _mm(budget.drive_error_mm))
        extend_min = max(extend_min, _mm(budget.extend_reserve_mm) + _mm(budget.drive_error_mm))
    max_extension = _mm(stroke) - (high-low) - extend_min
    issues = []
    if low != _mm(stop.fixed_face_mm)-_mm(stop.moving_face_mm):
        issues.append("fixed_stop_not_at_low_target")
    fit = req.support_fit
    fit_result = None
    end_limits = None
    if fit:
        if not low <= 0 <= high:
            raise ValueError("support fit requires the reference within the commanded interval")
        edge = _mm(fit.edge_error_mm) + _mm(fit.edge_reserve_mm) + cut_growth
        required = {"low": edge, "high": edge}
        obstacles = {}
        for obstacle in fit.end_obstacles:
            reserve = _mm(obstacle.inset_mm) + _mm(obstacle.clearance_mm) + _mm(obstacle.error_mm)
            if obstacle.datum == "rail_end":
                reserve += cut_growth
            required[obstacle.end] = max(required[obstacle.end], reserve)
            obstacles[obstacle.name] = (obstacle.end, reserve)
        if obstacles:
            # The high edge follows the drive. Bound length even when there
            # is no feasible grid point. This bound alone is not a fit test.
            max_length = end-ext+max_extension-start-sum(required.values())
            end_limits = dict(required_inset_mm={k: float(v) for k, v in required.items()},
                              max_length_by_edges_mm=float(max_length) if max_extension >= retract_min else None,
                              obstacles_mm={k: float(v) for k, (_, v) in obstacles.items()})
        extreme = limit + _mm(req.budget.drive_error_mm) + cut_loss
        step = _mm(fit.step_mm)
        if req.budget.stop_errors_mm[stop.name]:
            issues.append("axis_budget_insufficient")
        cap = None if support_limit_mm is None else _mm(support_limit_mm)-(end-start-ext)
        result = _fit_grid(step, retract_min, max_extension, lower+required["low"], upper-ext-required["high"],
                           extreme-high_space, low_space-remaining-ext-extreme)
        min_length = None
        if result is not None and cap is not None:
            min_length = end-start-ext+_mm(result[3][0])
            result = _fit_grid(step, retract_min, max_extension, lower+required["low"], upper-ext-required["high"],
                               extreme-high_space, low_space-remaining-ext-extreme, extension_cap=cap)
            if result is None:
                issues.append("support_length_limit")
        if result is None:
            issues.append("no_support_fit_on_grid")
        elif not issues:
            best_ext, best_shift, surplus, window = result
            fit_result = dict(extension_window_mm=window, best_extension_mm=float(best_ext),
                              best_guide_shift_mm=float(best_shift), best_min_margin_mm=float(surplus))
            if fit.optimize_extension:
                delta = best_ext-ext
                ext, shift = best_ext, best_shift
                tip += delta
                growth += delta
                end += delta
                upper += delta
                remaining -= delta
            else:
                a = max(lower+required["low"], extreme-high_space+ext)
                b = min(upper-required["high"], low_space-remaining-extreme)
                first_grid, last_grid = ceil(a/step), floor(b/step)
                if ext % step or first_grid > last_grid or not retract_min <= ext <= max_extension:
                    issues.append("requested_extension_outside_support_grid")
                else:
                    shift = ((first_grid+last_grid)//2)*step
            if not issues:
                fit_result.update(selected_extension_mm=float(ext), edge_margin_mm=[
                    float(shift-lower-edge), float(upper-shift-edge)])
                if end_limits:
                    distances = {"low": shift-lower, "high": upper-shift}
                    end_limits["obstacle_margin_mm"] = {
                        name: float(distances[side]-reserve) for name, (side, reserve) in obstacles.items()}
    else:
        increasing = min(-lower, high_space-ext)
        decreasing = min(upper, low_space-remaining)
        shift = min(upper, low_space-limit, max(lower, limit-high_space, (decreasing-increasing)/2))
    if remaining < 0:
        issues.append("stroke_too_short")
    elif ext < retract_min or remaining < extend_min:
        issues.append("drive_reserve_insufficient")
    if lower > upper:
        issues.append("support_too_short")
    if max(lower, limit-high_space) > min(upper, low_space-limit):
        issues.append("guide_reserve_insufficient")
    optional = ("budget", "support_fit", "rail_catalog", "rail_mount")
    payload = req.model_dump(mode="json", exclude={k for k in optional if getattr(req, k) is None})
    if req.rail_mount and req.rail_mount.translation is None:
        payload["rail_mount"].pop("translation")
    elif req.rail_mount and not req.rail_mount.translation.weighed_parts:
        payload["rail_mount"]["translation"].pop("weighed_parts")
    if req.rail_mount and req.rail_mount.moving_loads is None:
        payload["rail_mount"].pop("moving_loads")
    if req.rail_mount and req.rail_mount.preload is None:
        payload["rail_mount"].pop("preload")
    if req.rail_mount and req.rail_mount.parking is None:
        payload["rail_mount"].pop("parking")
    elif req.rail_mount and req.rail_mount.parking.movement is None:
        payload["rail_mount"]["parking"].pop("movement")
    elif req.rail_mount and req.rail_mount.parking.movement.recheck_order is None:
        payload["rail_mount"]["parking"]["movement"].pop("recheck_order")
    if fit and not obstacles:
        payload["support_fit"].pop("end_obstacles")
    elif fit:
        for item in payload["support_fit"]["end_obstacles"]:
            if item["datum"] == "rail_end":
                item.pop("datum")
    report = dict(status="hold", production_release=False, request=payload,
                  request_sha256=spec_digest(payload), before=before,
                  drive_only_high_extension_mm=([float(retract_min), float(max_extension)]
                                                if retract_min <= max_extension else None),
                  initial_unbound_brief_sha256=initial["review"]["brief_sha256"],
                  travel_mm=float(high-low), target_offsets_mm=[float(low), float(high)],
                  drive_reserves_mm=[float(remaining), float(ext)], issues=issues, trial=None)
    if fit:
        report["support_fit"] = fit_result
        if support_limit_mm is not None:
            report["support_limit_mm"] = float(support_limit_mm)
            report["minimum_support_mm"] = float(min_length) if min_length is not None else None
            report["request_sha256"] = spec_digest(dict(request=payload, support_limit_mm=float(support_limit_mm)))
    if end_limits:
        report["rail_end_limits"] = end_limits
    if comparison:
        report["rail_catalog"] = comparison
    if issues:
        return report
    gaps = [low_space-shift, high_space+shift]
    updated = source.model_copy(deep=True)
    updated.traverse.drive.rail_mm = [float(left+shift), float(right+shift)]
    updated.traverse.drive.retracted_tip_mm = float(tip)
    updated.traverse.drive.stroke_mm = stroke
    updated.traverse.drive.basis = req.basis if not option else option.basis
    revised = plan_transfer(updated)
    after = revised["axis_checks"]["Traverse"]
    if after["issues"]:
        issues.extend(after["issues"])
        return report
    if req.budget is not None:
        budget = req.budget
        if cut_loss:
            budget = budget.model_copy(update={"guide_error_mm": float(_mm(budget.guide_error_mm)+cut_loss)})
        checked = plan_guided_axis(after["request"], budget=budget)
        report["budget_study"] = checked["budget_study"]
        if checked["issues"]:
            issues.extend(checked["issues"])
            return report
    if not min(ext, remaining):
        issues.append("no_drive_end_reserve")
    if not min(gaps):
        issues.append("no_guide_end_reserve")
    if ext:
        issues.append("independent_high_stop_required")
    if remaining:
        issues.append("low_stop_before_full_extension")
    extreme_gaps = [gaps[0]-remaining, gaps[1]-ext]
    if min(extreme_gaps) < 0:
        issues.append("unrestrained_stroke_beyond_guide")
    if req.budget is not None:
        # If neither stop limits the piston, both endpoint uncertainties can
        # consume the guide gap together. Compare as fractions at the boundary.
        extreme_margins = [value-limit-_mm(req.budget.drive_error_mm)-cut_loss for value in extreme_gaps]
        report["budget_study"]["unrestrained_guide_margin_mm"] = list(map(float, extreme_margins))
        if min(extreme_margins) < 0:
            issues.append("unrestrained_guide_budget_insufficient")
    # The caller must rebind the selected parts and compare to an independent
    # station baseline. Never treat a local axis fit as station acceptance.
    report["trial"] = dict(after=after, transfer=revised["request"],
                           unbound_brief_sha256=revised["review"]["brief_sha256"],
                           unresolved=revised["brief"]["unresolved"],
                           support_mm=[float(start), float(end)],
                           length_mm=float(end-start), drive_shift_mm=float(growth),
                           guide_shift_mm=float(shift), guide_reserves_mm=list(map(float, gaps)),
                           hole_centers_mm=[float(x+shift) for x in holes],
                           support_reserves_mm=[float(shift-lower), float(upper-shift)],
                           unrestrained_guide_reserves_mm=list(map(float, extreme_gaps)),
                           unrestrained_offsets_mm=[float(low-remaining), float(high+ext)],
                           requires_native_recheck=True)
    if req.blank:
        report["trial"]["blank"] = _make_blank(req, report["trial"], rail_change)
    if comparison:
        comparison.update(check_rail_screw(
            catalog, report["trial"]["blank"]["part"], req.blank.rail_feature, req.rail_mount, report))
        if req.rail_mount:
            mount = comparison["mount"]
            if req.rail_mount.parking:
                parking = mount["parking"] = plan_parking(req.rail_mount, report)
                sequence = parking["sequence"]
                mount["candidate_pair"] = None
                if not sequence:
                    mount["issues"].append("no_rail_parking_sequence")
                    mount["issues"].extend(parking.get("movement", {}).get("issues", []))
                elif len(sequence["stages"]) > 1:
                    mount["issues"].append("rail_reposition_required")
                else:
                    mount["candidate_pair"] = dict(screw=sequence["screw"], driver=sequence["driver"])
            issues.extend(mount["issues"])
        if comparison["mounting_screw"]["failures"]:
            issues.append("catalog_screw_conflict")
    return report
