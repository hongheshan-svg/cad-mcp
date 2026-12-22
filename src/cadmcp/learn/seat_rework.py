"""Plan a deeper seat for a measured screw without assuming threaded engagement."""
import math

from pydantic import model_validator

from ..drawing_delivery import Label
from ..ir import DrawingSpec, PartSpec
from ..ir.assembly_resolve import apply
from ..ir.common import Strict
from ..ir.part import Hole
from ..ir.resolve import resolve_part
from ..rules import check_part, summarize
from ..slot_layout import Allowance, Length, _d
from .screw_substitution import _datum, _trial
from .step_pair import _common, _mounted, _require_solid, _volume
from .step_scene import EPS


class SeatRework(Strict):
    basis: Label
    group: Label
    trial_name: Label
    revision: Label
    max_depth_mm: Length
    step_mm: Length
    min_insertion_mm: Length
    min_reserve_mm: Length
    min_floor_mm: Length
    min_side_wall_mm: Length
    min_contact_mm2: Length
    min_head_recess_mm: Allowance
    axial_error_mm: Allowance
    grip_error_mm: Allowance
    wall_depth_loss_mm: Allowance
    radial_loss_mm: Allowance
    head_recess_loss_mm: Allowance

    @model_validator(mode="after")
    def limits(self):
        if self.axial_error_mm < self.grip_error_mm:
            raise ValueError("axial error must include grip error")
        return self


def _window(limits, depth, thickness, length, height, bore):
    """All axial constraints refer to the same bearing plane and straight wall."""
    grip = _d(thickness) - _d(depth)
    error = _d(limits.axial_error_mm)
    floor = _d(limits.grip_error_mm) + _d(limits.min_floor_mm)
    nominal = _d(length) - grip
    lower = max(_d(limits.min_insertion_mm)+error-nominal,
                _d(limits.min_head_recess_mm)+_d(limits.head_recess_loss_mm)+_d(height)-_d(depth))
    upper = min(grip-floor, _d(bore)-_d(limits.wall_depth_loss_mm)-nominal-error-_d(limits.min_reserve_mm))
    return lower, upper


def _match(plate, group, pose, targets, rows):
    """Bind every counterbore in the spec to one actual shoulder, including its axis."""
    hole, = [h for h in resolve_part(plate).holes if h.name == group]
    if hole.type != "counterbore" or not hole.through or len(hole.instances) != len(targets):
        raise ValueError("expected an entire through counterbore group")
    diameter, depth = hole.cbore
    origins = {}
    for instance in hole.instances:
        mouth = apply(pose, instance.xyz)
        normal = [-sum(v*n for v, n in zip(row[:3], instance.normal)) for row in pose[:3]]
        origin = [v+n*depth for v, n in zip(mouth, normal)]
        origins[instance.index] = (origin, normal)
    axes = {}
    for row in rows:
        name = row["screw"]
        seat = row["nominal_seat_margins"]
        if (not seat or "counterbore_mm" not in seat
                or abs(seat["counterbore_mm"]-diameter) > EPS
                or abs(seat["counterbore_depth_mm"]-depth) > EPS
                or abs(seat["passage_mm"]-hole.drill) > EPS
                or abs(row["grip_mm"]+depth-hole.depth) > EPS):
            raise ValueError("seat dimensions disagree with observed plate")
        frame = _datum(targets[name])[0]
        matches = [idx for idx, (point, direction) in origins.items()
                   if math.hypot(*apply(frame, point)) <= EPS and math.dist(frame[2][:3], direction) <= EPS]
        if len(matches) != 1:
            raise ValueError("unbound or ambiguous counterbore occurrence")
        axes[name] = origins.pop(matches[0])
    if origins:
        raise ValueError("uncovered counterbore")
    return hole, axes


def _cut(shape, axes, hole, delta, side, floor):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.TopAbs import TopAbs_SOLID
    from .locator_walls import _items
    from .step_access import _cylinder

    # A continuous annular stock check catches crossing cuts and free edges.
    # Test against the final group too, so neighbouring cuts cannot consume the wall.
    radius = hole.cbore[0]/2
    for origin, direction in axes.values():
        tool = _cylinder(origin, direction, radius, 0, delta)
        expected = math.pi*(radius**2-(hole.drill/2)**2)*delta
        if abs(_common(tool, shape)-expected) > EPS:
            return None
        op = BRepAlgoAPI_Cut(shape, tool)
        if not op.IsDone():
            raise ValueError("failed trial cut")
        op.SimplifyResult(True, True)
        solids = list(_items(op.Shape(), TopAbs_SOLID, "Solid"))
        if len(solids) != 1:
            return None
        shape = _require_solid(solids[0])
    for origin, direction in axes.values():
        outer = _cylinder(origin, direction, radius+side, -hole.cbore[1], delta)
        expected = math.pi*((radius+side)**2-radius**2)*(delta+hole.cbore[1])
        if abs(_common(outer, shape)-expected) > EPS:
            return None
        # A back pocket can thin the floor away from the measured bore wall.
        bottom = _cylinder(origin, direction, radius, delta, delta+floor)
        expected = math.pi*(radius**2-(hole.drill/2)**2)*floor
        if abs(_common(bottom, shape)-expected) > EPS:
            return None
    return shape


def plan_seat(study, parts, context, targets, poses, report, rework):
    limits, plate, drawing = rework
    if not study.candidate_profile:
        raise ValueError("measured native candidate required for a seat change")
    if (plate.name.casefold() == limits.trial_name.casefold() or drawing.model != plate.name
            or any(key.strip().casefold() == "revision" and value.casefold() == limits.revision.casefold()
                   for key, value in drawing.title_block.items())):
        raise ValueError("expected paired source specs and a new trial name and revision")
    feature, = [h for h in plate.features if isinstance(h, Hole) and h.name == limits.group]
    if (feature.counterbore is None or feature.counterbore.intermediate
            or feature.counterbore.depth_tolerance or not isinstance(feature.counterbore.depth, (int, float))):
        raise ValueError("require a single explicit numeric seat depth without a deviation")
    rows = report["replacement"]
    hole, axes = _match(plate, limits.group, parts[study.clamped][2], targets, rows)
    depth = hole.cbore[1]
    step = _d(limits.step_mm)
    span = _d(limits.max_depth_mm)-_d(depth)
    if step < _d(.001) or not step <= span < 129*step:
        raise ValueError("expected 1 to 128 deepening steps of at least 0.001 mm")
    count = int(span // step)
    dims = report["candidate_profile_comparison"]["dimensions"]
    lower, upper = _window(limits, depth, hole.depth, dims["length_mm"], dims["head_height_mm"],
                           min(row["straight_wall_mm"] for row in rows))
    result = dict(basis=limits.basis, original_depth_mm=depth, trials=[], proposed=None,
                  axial_min_depth_mm=float(_d(depth)+lower), axial_max_depth_mm=float(_d(depth)+upper),
                  full_spec_equivalence_verified=False, thread_fit_verified=False, production_release=False)
    radial = min(hole.drill-dims["root_mm"], hole.drill-dims["shank_mm"],
                 hole.cbore[0]-dims["head_diameter_mm"])/2-limits.radial_loss_mm
    result["min_radial_remaining_mm"] = radial
    if radial <= EPS or any("diameter_difference" in row["issues"] for row in rows):
        return dict(result, reason="radial_or_bore_mismatch")
    ranked = []
    for i in range(1, count+1):
        change = i*step
        trial_depth = float(_d(depth)+change)
        margin = min(change-lower, upper-change)
        record = dict(depth_mm=trial_depth, axial_margin_mm=float(margin), status="outside_window")
        result["trials"].append(record)
        if margin >= 0:
            record["status"] = "not_checked"
            ranked.append((-margin, change, record))
    for _, change, record in sorted(ranked):
        delta = float(change)
        revised = plate.model_copy(deep=True)
        revised.name = limits.trial_name
        edit, = [h for h in revised.features if isinstance(h, Hole) and h.name == limits.group]
        edit.counterbore.depth = record["depth_mm"]
        revised = PartSpec.model_validate(revised.model_dump())
        resolved = resolve_part(revised)
        if not summarize(check_part(resolved))["passed"]:
            record["status"] = "part_rules"
            continue
        clamp = context[study.clamped]
        changed = _cut(clamp, axes, hole, delta, limits.min_side_wall_mm,
                       limits.min_floor_mm+limits.grip_error_mm)
        if changed is None:
            record["status"] = "stock_or_wall"
            continue
        moved, frames = {}, {}
        for key, (_, direction) in axes.items():
            shift = [v*delta for v in direction]
            frames[key] = [[*row[:3], row[3]+s] for row, s in zip(poses[key], shift)]
            shift_matrix = [[float(i == j) for j in range(3)]+[s] for i, s in enumerate(shift)]
            moved[key] = _mounted(targets[key], shift_matrix)
        checks = _trial(moved, {**context, study.clamped: changed}, study)
        if any(row["issues"] or row["contact_mm2"] < limits.min_contact_mm2
               or not row["nominal_seat_margins"]
               or abs(row["nominal_seat_margins"].get("counterbore_depth_mm", 0)-record["depth_mm"]) > EPS
               for row in checks):
            record["status"] = "contact_or_collision"
            continue
        sheet = drawing.for_trial(revised.name, "仅供几何试验，禁止投产。")
        sheet.title_block["revision"] = limits.revision
        sheet.notes = list(dict.fromkeys(sheet.notes))
        sheet = DrawingSpec.model_validate(sheet.planning_payload())
        record["status"] = "trial"
        result["proposed"] = dict(depth_mm=record["depth_mm"], removed_mm3=_volume(clamp)-_volume(changed),
                                  floor_min_mm=hole.depth-record["depth_mm"]-limits.grip_error_mm,
                                  insertion_min_mm=min(r["insertion_mm"] for r in checks)-limits.axial_error_mm,
                                  reserve_min_mm=min(r["straight_reserve_mm"] for r in checks)
                                  -limits.axial_error_mm-limits.wall_depth_loss_mm,
                                  matrices_mm=frames, checks=checks,
                                  trial_job=dict(part=revised.model_dump(mode="json"),
                                                 drawing=sheet.planning_payload()))
        return result
    return dict(result, reason="no_feasible_trial")
