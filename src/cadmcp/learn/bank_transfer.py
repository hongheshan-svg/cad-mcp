"""Register a level handoff to the actual fork drive, rail and one-sided stop."""
import math
from statistics import fmean

from ..cylinder_trial import match_bodies, recognize, signature
from ..fork_drive import ForkDrive
from ..ir.assembly_resolve import apply, invert_rigid, matmul
from .bank_pickup import _dot, _registration, _rotate
from .step_pair import _mounted


def _station_pair(source, destination, tol):
    # A witness must follow the same inter-station rigid transform as the contact part.
    def pair(a, b):
        if (a.sha256, a.configuration) != (b.sha256, b.configuration):
            raise ValueError("different product or configuration between stations")
        return a.model_copy(update=dict(held_world_mm=a.target_world_mm, target_world_mm=b.target_world_mm))

    witnesses = {w.name: w for w in destination.witnesses}
    if witnesses.keys() != {w.name for w in source.witnesses}:
        raise ValueError("inconsistent witness list between stations")
    ref = pair(source.contact, destination.contact)
    check = source.model_copy(update=dict(contact=ref, witnesses=[pair(w, witnesses[w.name])
                                                                 for w in source.witnesses]))
    return _registration(check, tol), matmul(ref.target_world_mm, invert_rigid(ref.held_world_mm))


def station_transfer(spec, registration, pickup, extension):
    heads = {h.occurrence: h for h in registration.heads}
    source, destination = heads[spec.source_head], heads[spec.destination_head]
    tol = registration.tolerance_mm
    axis = _rotate(registration.world_from_bank_mm, extension)
    if min(math.dist(axis, [sign*v for v in registration.traverse_world]) for sign in (-1, 1)) > 1e-7:
        raise ValueError("transverse drive not parallel to registered traverse")
    angle, delta = _station_pair(source, destination, tol)
    row = next(h for h in pickup["heads"] if h["occurrence"] == spec.source_head)
    if math.dist(_rotate(delta, row["axis_world"]), row["axis_world"]) > 1e-6:
        raise ValueError("delivery contact normal incompatible with source head")
    # Follow the actual source cup pattern. The other head supplies a product pose only.
    targets = {c["name"]: apply(delta, c["target_world_mm"]) for c in row["cups"]}
    start = pickup["common_traverse_mm"]*_dot(axis, registration.traverse_world)
    origin = {c["name"]: tuple(x + row["work_mm"]*a for x, a in
                               zip(c["reference_world_mm"], row["axis_world"])) for c in row["cups"]}
    finish = fmean(_dot(axis, targets[k])-_dot(axis, origin[k]) for k in origin)
    if abs(finish-start) <= tol:
        raise ValueError("no distinct transverse station pitch")
    used, contacts = set(), []
    for name, point in origin.items():
        end = tuple(x + finish*a for x, a in zip(point, axis))
        matches = [k for k, target in targets.items() if math.dist(end, target) <= tol]
        if len(matches) != 1 or matches[0] in used:
            raise ValueError("source head cannot reach a unique same-height destination pattern")
        key = matches[0]
        used.add(key)
        contacts.append(dict(cup=name, target_point=key, center_error_mm=math.dist(end, targets[key]),
                             end_world_mm=end))
    return dict(source=source.station, destination=destination.station, source_head=source.occurrence,
                extension_world=axis, start_mm=start, finish_mm=finish, signed_pitch_mm=finish-start,
                travel_mm=[min(0., start, finish), max(0., start, finish)], delivery_contacts=contacts,
                rotation_deg=angle, translation_pose_matches=angle <= 1e-5)


def _limits(plan, drive, result):
    g = drive.guide
    limits = result["guide"]["limits"]
    ends = limits["end_gaps_mm"]
    sign = -1 if g.toward == "retract" else 1
    rear, front = result["budget"]["reversal_gaps_mm"]
    seating = result["budget"]["seating_extension_mm"]
    positions = {}
    for name in ("start", "finish"):
        t = plan[name+"_mm"]
        gap = limits["nominal_gap_mm"]-sign*t
        positions[name] = dict(offset_mm=t, nominal_stop_gap_mm=gap,
                               stop_margin_mm=gap-g.operating_clearance_mm-g.stop_error_mm,
                               rail_end_gaps_mm=[ends[0]+t, ends[1]-t],
                               rod_on_pull_mm=seating+t-rear, rod_on_push_mm=seating+t+front)
    # Bound a possible rail shift after moving the stop just enough to allow working clearance.
    retreat = max(0., -limits["operating_margin_mm"])
    worst = limits["worst_stop_mm"]+sign*retreat
    lo, hi = drive.travel_mm
    reserve = g.guide_reserve_mm+g.guide_error_mm
    lower = max(hi, worst)+reserve-ends[1]
    upper = min(lo, worst)+ends[0]-reserve
    return dict(positions=positions, minimum_stop_retreat_mm=retreat, worst_after_retreat_mm=worst,
                rail_shift_bounds_mm=[lower, upper],
                rail_shift_range_after_retreat_mm=[lower, upper] if lower <= upper else None,
                required_span_mm=hi-lo, mounting_verified=False, axial_only=True)


def check_transfer(spec, registration, pickup, bodies, plate, fork, cylinder, solve, rail_sources=None):
    setup = spec.drive
    installed = _mounted(fork, setup.fork.backing_from_part_mm[:3])
    for member, reference in ((spec.backing, plate), (spec.fork, installed)):
        match_bodies([bodies[member]], [signature(reference)])
    group = recognize(setup.cylinder, cylinder)
    axis = [group["sign"]*r[group["axis"]] for r in setup.backing_from_cylinder_mm[:3]]
    plan = station_transfer(spec, registration, pickup, axis)
    drive = ForkDrive(**setup.model_dump(), travel_mm=plan["travel_mm"])
    result = solve(drive)
    if math.dist(axis, result["extension_direction"]) > 1e-7:
        raise ValueError("transverse direction changed during drive check")
    issues = list(result["issues"])
    if not plan["translation_pose_matches"]:
        issues.append("transfer_rotation_required")
    if any(h["issues"] for h in pickup["heads"]):
        issues.append("pickup_review")
    limits = _limits(plan, drive, result)
    fit = None
    if spec.rail_fit:
        from .transfer_rail import trial_rail

        fit = trial_rail(spec.rail_fit, drive, result, limits, bodies[spec.rail_fit.support], plate, rail_sources)
        if fit["common_shift_range_mm"] is None:
            issues.append("rail_shift_incompatible_with_holes")
    return dict(status="hold", basis=spec.basis, plan=plan, drive=result, issues=issues,
                limits=limits, rail_fit=fit, full_path_verified=False, motion_authorized=False,
                purchase_authorized=False, production_release=False)
