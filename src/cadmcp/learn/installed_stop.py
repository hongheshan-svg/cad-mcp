"""Recheck a stop setting on the registered assembly, including motion to the far stop."""
import base64
import hashlib
import math

from ..ir.assembly_resolve import translate
from ..linear_sweep import sweep_report
from .bench_export import _roundtrip
from .step_pair import _mounted
from .stepped_flange import compare
from .translation import check_translation


def _bindings(s, request, guide, bodies, plate, fork, stops, bracket):
    g = request.guide
    i = guide["stop"]["stop_body_index"]
    targets = {s.backing: plate,
               s.fork: _mounted(fork, request.fork.backing_from_part_mm[:3]),
               s.bolt: _mounted(stops[i], g.backing_from_stop_mm[:3]),
               s.nut: _mounted(stops[1-i], g.backing_from_stop_mm[:3]),
               s.bracket: _mounted(bracket, g.stop_mount.backing_from_part_mm[:3])}
    return {name: compare(item, bodies[name]) for name, item in targets.items()}


def _protection(s, bodies, limit):
    """Only the measured stop/plate pair may enter the intentional contact zone."""
    sw = s.scene.sweep
    path = [(0., 0., 0.), tuple(limit*v for v in sw.axis)]
    moving = {k: bodies[k] for k in sw.moving}
    fixed = {k: bodies[k] for k in sw.fixed if k != s.bolt}
    gap = sw.clearance_mm+sw.uncertainty_mm
    first = check_translation(moving, fixed, path, gap, sw.budget)
    del moving[s.backing]
    second = check_translation(moving, {s.bolt: bodies[s.bolt]}, path, gap,
                               sw.budget-first["distance_checks"])
    return dict(except_bolt=first, other_members_to_bolt=second,
                excluded_contact=[s.backing, s.bolt], contact_response_verified=False)


def _secondary_paths(s, request, drive, bodies):
    """Independent parallel groups. Only intra-carriage relative travel cancels the main stroke."""
    from .step_pair import _cross

    spec = s.secondary_sweep
    heads = s.guide_patterns.duty.secondary_axes
    x, z = request.fork.fork_joint.opening, drive["extension_direction"]
    frame = (x, _cross(z, x), z)
    first = next(iter(heads.values())).axis
    axis = tuple(math.sumprod(first, column) for column in zip(*frame, strict=True))
    unassigned = set(s.scene.sweep.moving)
    groups, missing = [], []
    for name, head in heads.items():
        keys = set(head.members).intersection(unassigned)
        unassigned -= keys
        missing.extend(k for k in head.members if k not in keys)
        lo, hi = spec.limits_mm[name]
        if math.sumprod(first, head.axis) < 0:
            lo, hi = -hi, -lo
        groups.append((name, {k: bodies[k] for k in sorted(keys)}, lo, hi))
    groups.append((None, {k: bodies[k] for k in sorted(unassigned)}, 0., 0.))
    checks, used = [], 0
    gap = spec.clearance_mm+spec.uncertainty_mm
    for i, (name, moving, lo, hi) in enumerate(groups):
        for peer, other, a, b in groups[i+1:]:
            interval = [lo-b, hi-a]
            path = [tuple(t*v for v in axis) for t in interval]
            result = check_translation(moving, other, path, gap, spec.budget-used)
            used += result["distance_checks"]
            checks.append(dict(head=name, peer=peer, relative_mm=interval, path=result))
    statuses = {c["path"]["status"] for c in checks}
    return dict(status="blocked" if "blocked" in statuses else "clear" if statuses == {"clear"} else "unresolved",
                request=spec.model_dump(mode="json"), axis=axis, required_gap_mm=gap, checks=checks,
                distance_checks=used, omitted_members=missing, scope="registered_intra_carriage_only",
                full_motion_verified=False, motion_authorized=False)


def study_stop(s, request, drive, guide, scene, bodies, measure, plate, fork, stops, bracket,
               *, rail=None, block=None, load=None, review=None):
    sw = s.scene.sweep
    g = request.guide
    issues = []
    report = dict(status="hold", issues=issues, original=scene, trial=None,
                  work_mm=sw.travel_mm, expanded_mm=request.travel_mm,
                  contact_overrun_mm=g.overrun_mm, motion_authorized=False,
                  production_release=False, adjustment_authorized=False)
    if not scene["matched"]:
        issues.append("unverified_stop_assembly")
        return report
    if scene["sweep"]["status"] != "clear":
        issues.append("original_sweep_"+scene["sweep"]["status"])
    if math.dist(sw.axis, drive["extension_direction"]) > 1e-9:
        raise ValueError("assembly sweep axis differs from cylinder extension")
    proof = _bindings(s, request, guide, bodies, plate, fork, stops, bracket)
    report["bindings"] = proof
    if not all(v["matched"] for v in proof.values()):
        issues.append("stop_role_geometry_mismatch")
        return report
    if s.secondary_sweep:
        paths = report["secondary_sweep"] = _secondary_paths(s, request, drive, bodies)
        if paths["status"] != "clear":
            issues.append("secondary_sweep_"+paths["status"])
    window = guide["mount"]["stop_side_trial"]
    after = None
    if not window and s.rail_recovery:
        from ..bank_reversal import RailHoleFit
        from .bank_transfer import _limits
        from .transfer_rail import trial_rail

        q = s.guide_patterns
        fields = {"support", "hole_count", "pilot_mm", "shank_mm", "head_mm", "radial_loss_mm"}
        fit = RailHoleFit(**q.model_dump(include=fields), **s.rail_recovery.model_dump())
        original = dict(drive, guide=guide)
        lo, hi = request.travel_mm
        limits = _limits(dict(start_mm=lo, finish_mm=hi), request, original)
        captured = {}
        recovery = trial_rail(fit, request, original, limits, bodies[q.support], plate,
                              (rail, block, stops, bracket), capture=captured)
        report["rail_recovery"] = dict(recovery, axial_limits=limits, original_rail_sha256=g.rail.sha256)
        if captured:
            rail, after = captured["rail"], captured["guide"]
            window = after["mount"]["stop_side_trial"]
            issues.append("rail_revision_required")
    if not window:
        issues.append("no_installed_stop_window")
        return report

    # Move only the bolt. Its two intentional thread envelopes are verified
    # by the guide check at both settings, not treated as clearance pairs.
    advance = window["midpoint_mm"]
    sign = 1 if g.toward == "retract" else -1
    offset = tuple(sign*advance*v for v in drive["extension_direction"])
    revised_rail = after is not None
    if not revised_rail:
        mount = g.stop_mount.model_copy(update=dict(advance_mm=advance))
        current = request.model_copy(update=dict(guide=g.model_copy(update=dict(stop_mount=mount))))
        after = measure(current)
    elif abs(after["mount"]["advance_mm"]-advance) > 1e-6:
        raise ValueError("reopened rail changed the stop adjustment")
    if after["stop"]["stop_body_index"] != guide["stop"]["stop_body_index"]:
        raise ValueError("trial changed the stop body")
    revised = dict(bodies)
    revised[s.bolt] = _mounted(bodies[s.bolt], translate(*offset)[:3])
    travel = check_translation({s.bolt: bodies[s.bolt]},
        {k: v for k, v in bodies.items() if k not in (s.bolt, s.nut, s.bracket)},
        [(0., 0., 0.), offset], sw.clearance_mm+sw.uncertainty_mm, sw.budget)
    sweep = sweep_report(sw, revised, check_translation)
    limit = after["limits"]["worst_stop_mm"]
    protection = _protection(s, revised, limit)
    failed = list(drive["issues"])+after["issues"]
    if s.secondary_sweep and paths["status"] != "clear":
        failed.append("secondary_sweep_"+paths["status"])
    for label, value in (("adjustment", travel), ("work", sweep),
                         ("to_limit", protection["except_bolt"]),
                         ("to_bolt", protection["other_members_to_bolt"])):
        if value["status"] != "clear":
            failed.append(label+"_"+value["status"])
    trial = report["trial"] = dict(advance_mm=advance, bolt_offset_mm=offset, guide=after,
        requires_rail_revision=revised_rail,
        adjustment_path=travel, sweep=sweep, protection=protection, issues=failed,
        pending=list(drive["pending"]), motion_authorized=False, production_release=False)
    if failed:
        issues.append("installed_stop_trial_unresolved")
    if s.guide_patterns:
        from .guide_patterns import review_patterns

        trial["guide_patterns"] = review_patterns(s.guide_patterns, request, drive, limit, bodies,
                                                  s.backing, rail, block, load=load,
                                                  scene_digests=set(scene["source_sha256"].values()))
        if s.load_revision:
            from ..carriage_revision import recheck_load
            from .guide_patterns import guide_frame

            trial["load_revision"] = recheck_load(s.load_revision, s.guide_patterns.duty,
                trial["guide_patterns"], revised, guide_frame(request, drive), review)
            issues.append("load_revision_review_required")
    if s.export_step:
        restored, raw = _roundtrip(revised)
        checks = {k: compare(v, restored[k]) for k, v in revised.items()}
        if not all(v["matched"] for v in checks.values()):
            raise ValueError("changed installed stop trial geometry on readback")
        again = sweep_report(sw, restored, check_translation)
        far = _protection(s, restored, limit)
        if (again["status"] != sweep["status"] or any(far[k]["status"] != protection[k]["status"]
                for k in ("except_bolt", "other_members_to_bolt"))):
            raise ValueError("installed stop trial motion changed on readback")
        trial["diagnostic_step"] = dict(sha256=hashlib.sha256(raw).hexdigest(),
            step_base64=base64.b64encode(raw).decode("ascii"), comparisons=checks,
            sweep=again, protection=far, diagnostic_only=True, production_release=False)
    return report
