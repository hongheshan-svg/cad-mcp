"""Axial contact sequence of a moving damper on a floating follower."""
import base64
import hashlib
import math

from ..damper_contact import _contact, _intersection
from ..ir.assembly_resolve import invert_rigid, matmul, translate
from ..traverse_trial import _walls
from .bank_stroke import EPS, _layout, _move, _sweep
from .bench_export import _roundtrip
from .port_bank import _read
from .step_pair import _bounds, _mounted


def _span(part):
    return tuple(round(point[0], 6) for point in _bounds(part))


def _advance(part, distance):
    return _move(part, (distance, 0., 0.))


def _single(rows, role):
    if len(rows) != 1:
        raise ValueError("missing or ambiguous damper "+role)
    return rows[0]


def _axial(part, inner=True):
    return [(d, a, b) for y, z, d, a, b in _walls(part, 0, inner=inner) if math.hypot(y, z) < EPS]


def _register(m, drive, items, source, sleeve):
    # The supplier's +Y is the direction in which the free head approaches the stop.
    frame = matmul([[0., 1., 0., 0.], [0., 0., 1., 0.], [1., 0., 0., 0.], [0., 0., 0., 1.]],
                   invert_rigid(m.damper_pose_mm))
    if math.dist(frame[0][:3], drive["axis"]) > 1e-9:
        raise ValueError("damper does not face the extension direction")
    block = _mounted(items[m.seat], frame[:3])
    stop = _mounted(items[m.stop], frame[:3])
    collar = _mounted(sleeve, matmul(frame, m.collar_pose_mm)[:3])
    seat_lo, seat_hi = _span(block)
    bore, _, _ = _single([(d, a, b) for d, a, b in _axial(block)
                           if abs(a-seat_lo) < EPS and abs(b-seat_hi) < EPS], "through seat bore")
    solids = [_mounted(s, matmul(frame, m.damper_pose_mm)[:3]) for s in source]
    candidates = [(i, d, a, b) for i, s in enumerate(solids) for d, a, b in _axial(s, False)
                  if d > bore and a <= seat_lo and b >= seat_hi]
    index, diameter, left, right = _single(candidates, "barrel")
    barrel = solids.pop(index)
    rear, front = sorted(solids, key=_span)
    for name, obj in (("rear nut", rear), ("front nut", front), ("collar", collar)):
        _single([(d, a, b) for d, a, b in _axial(obj) if d < diameter and left <= a < b <= right], name)
    if not (_span(rear)[1] < _span(front)[0] and abs(_span(front)[1]-_span(collar)[0]) < EPS
            and _span(collar)[1] < _span(barrel)[1]):
        raise ValueError("require separate nuts, front nut against collar and a projecting head")
    return frame, dict(Seat=block, Stop=stop, Barrel=barrel, Collar=collar, Rear=rear, Front=front), (left, right)


def _contact_at_stop(obj, stop):
    # Extreme planes establish separation for all earlier offsets. Require a real
    # patch on those planes, not just axial projection of disconnected features.
    plane = _span(stop)[0]
    offset = plane-_span(obj)[1]
    patch = _contact(_advance(obj, offset), stop, plane)
    if patch["overlap_detected"] or patch["area_mm2"] <= EPS:
        raise ValueError("no verified axial contact patch on damper stop")
    return offset, patch["area_mm2"]


def _window(spec, tip, hard, work, maximum):
    """Allow a hypothetical positive retreat of the stop along the drive axis."""
    low, high = spec.compression_mm
    error = spec.error_mm
    limit = min(tip+high, hard-spec.min_collar_gap_mm)-error
    minimum = tip+low+error
    # Work must engage the damper. Continued travel must respect both upper limits.
    required = max(0., maximum-limit)
    allowed = work-minimum
    return dict(min_work_offset_mm=minimum, max_offset_mm=limit,
                min_stop_retreat_mm=required, max_stop_retreat_mm=allowed,
                stop_retreat_window_mm=[required, allowed] if required <= allowed else None)


def _event(axis, guide, offset):
    """Axial coincidence only. A collar cannot be credited as a rated stop here."""
    lo, hi = axis["follower_range_mm"]
    push = offset-lo
    row = dict(follower_offset_mm=offset, rod_on_push_mm=push,
               rod_on_pull_mm=offset-axis["follower_at_retract_mm"],
               remaining_push_mm=axis["follower_at_extend_mm"]-offset,
               within_free_range=lo <= offset <= hi)
    if guide:
        gaps = guide["ranges"]["free"]["end_gaps_mm"]
        extension, retraction = gaps if guide["direction"] == -1 else gaps[::-1]
        row.update(rail_extension_gap_mm=extension+hi-offset, rail_retraction_gap_mm=retraction+offset-lo)
    return row


def _phase(spec, parts, work, axis):
    stop, barrel, collar = (parts[k] for k in ("Stop", "Barrel", "Collar"))
    tip, tip_area = _contact_at_stop(barrel, stop)
    hard, collar_area = _contact_at_stop(collar, stop)
    if not tip < hard:
        raise ValueError("collar would strike before free head")
    states = {}
    for key, distance in (("work", work), ("extension", axis["follower_at_extend_mm"]),
                          ("free", axis["follower_range_mm"][1])):
        gap = hard-distance
        collision = _intersection(_advance(collar, distance), stop)
        states[key] = dict(offset_mm=distance, required_compression_mm=max(0., distance-tip),
                           signed_collar_gap_mm=gap, collar_intersection=collision,
                           stop_study=_window(spec, tip, hard, work, distance))
    return dict(head_touch_mm=tip, collar_touch_mm=hard, exposed_mm=hard-tip,
                head_patch_mm2=tip_area, collar_patch_mm2=collar_area, states=states)


def _contacts(parts):
    seat, front = parts["Seat"], parts["Front"]
    lo, hi = _span(seat)
    checks = dict(rear_seat=_contact(parts["Rear"], seat, lo),
                  front_seat=_contact(front, seat, hi),
                  front_collar=_contact(front, parts["Collar"], _span(front)[1]))
    if any(a["overlap_detected"] or a["area_mm2"] <= EPS for a in checks.values()):
        raise ValueError("trial locknut contact unconfirmed")
    return checks


def _diagnostic(parts, tip):
    items = {k: s if k == "Stop" else _advance(s, tip) for k, s in parts.items()}
    opened, raw = _roundtrip(items)
    checks = _contacts(opened)
    offset, area = _contact_at_stop(opened["Barrel"], opened["Stop"])
    gap, _ = _contact_at_stop(opened["Collar"], opened["Stop"])
    if abs(offset) > EPS or gap <= EPS:
        raise ValueError("damper contact changed on STEP readback")
    return dict(scope="local_first_touch_only", sha256=hashlib.sha256(raw).hexdigest(),
                step_base64=base64.b64encode(raw).decode("ascii"), bounds_mm={k: _bounds(v) for k, v in opened.items()},
                contacts=checks, head_patch_mm2=area, collar_gap_mm=gap, production_release=False)


def _study(spec, m, drive, axis, items, source, sleeve, export):
    frame, raw, (left, right) = _register(m, drive, items, source, sleeve)
    work = drive["working_range_mm"][1]-drive["working_range_mm"][0]
    saved = _phase(spec, raw, work, axis)
    seat = raw["Seat"]
    a, b = _span(seat)
    rear, front = _span(raw["Rear"])[1], _span(raw["Front"])[0]
    shift = b-front
    adjust = a-rear-shift
    saved.update(nut_space_mm=front-rear, seat_thickness_mm=b-a,
                 rear_seat=_intersection(raw["Rear"], seat), front_seat=_intersection(raw["Front"], seat))
    issues = []
    result = dict(occurrence=drive["occurrence"], seat=m.seat, stop=m.stop, local_from_assembly_mm=frame,
                  saved=saved, body_shift_mm=shift, rear_relative_shift_mm=adjust, issues=issues)
    if abs(front-rear-(b-a)) > EPS:
        issues.append("saved_nut_spacing")
    if any(saved[k]["overlap_detected"] for k in ("rear_seat", "front_seat")):
        issues.append("saved_nut_overlap")
    if abs(adjust) > spec.max_nut_shift_mm+EPS:
        issues.append("nut_adjustment_limit")
        return result, None
    parts = {k: s if k in ("Stop", "Seat") else _advance(s, shift+(adjust if k == "Rear" else 0.))
             for k, s in raw.items()}
    if _span(parts["Rear"])[0] < left+shift-EPS or _span(parts["Front"])[1] > right+shift+EPS:
        issues.append("nut_outside_barrel")
        return result, None
    trial = _phase(spec, parts, work, axis)
    trial["contacts"] = _contacts(parts)
    trial["barrel_interfaces"] = {k: _intersection(parts["Barrel"], parts[k])
                                  for k in ("Rear", "Front", "Seat", "Collar")}
    result["reseated"] = trial
    if trial["head_touch_mm"] <= spec.error_mm:
        issues.append("head_preload_at_reference")
    if work < trial["states"]["work"]["stop_study"]["min_work_offset_mm"]:
        issues.append("insufficient_compression")
    for k, state in trial["states"].items():
        if state["signed_collar_gap_mm"] < spec.min_collar_gap_mm+spec.error_mm:
            issues.append(k+"_collar_gap")
        if state["required_compression_mm"]+spec.error_mm > spec.compression_mm[1]:
            issues.append(k+"_compression")
    if export and trial["head_touch_mm"] > spec.error_mm:
        result["diagnostic"] = _diagnostic(parts, trial["head_touch_mm"])
    return result, parts


def _neighbors(studies, drives, items, length, required, budget):
    # Check all new external pairs. Preserve the local interfaces as explicit
    # evidence, including intersections in the simplified thread geometry.
    scene, installed, added, local = items.copy(), [], set(), set()
    for i, ((row, parts), drive) in enumerate(zip(studies, drives, strict=True)):
        if parts is None:
            return dict(status="unresolved", reason="damper_setting")
        pose = invert_rigid(row["local_from_assembly_mm"])
        keys = {k: f"damper/{i}/{k}" for k in ("Barrel", "Collar", "Front", "Rear")}
        if scene.keys() & keys.values():
            raise ValueError("damper name conflicts with installed member")
        for role, key in keys.items():
            scene[key] = _mounted(parts[role], pose[:3])
        added.update(keys.values())
        installed.append(dict(drive, followers=[*drive["followers"], *keys.values()]))
        for other in ("Rear", "Front", "Collar"):
            local.add(frozenset((keys["Barrel"], keys[other])))
        local.add(frozenset((keys["Barrel"], row["seat"])))
        for role in ("Barrel", "Collar"):
            local.add(frozenset((keys[role], row["stop"])))

    def new_pair(a, b):
        return (a in added or b in added) and frozenset((a, b)) not in local

    check = _sweep(_layout(scene, installed, 0.), installed, length, required, budget, include_pair=new_pair)
    return dict(check, member_count=len(scene), required_mm=required,
                local_pairs=sorted(sorted(pair) for pair in local))


def check_dampers(spec, sources, drives, axes, items, export, length, required, budget, guides=None):
    if not sources:
        raise ValueError("missing damper and collar exports")
    source, (sleeve,) = _read(3, sources[0]), _read(1, sources[1])
    mounts = {m.occurrence: m for m in spec.mounts}
    cylinders = {d[k] for d in drives for k in ("rod", "nut", "housing")}
    if cylinders.intersection(m.stop for m in spec.mounts):
        raise ValueError("cannot use cylinder members as damper stops")
    studies = [_study(spec, mounts[d["occurrence"]], d, axis, items, source, sleeve, export)
               for d, axis in zip(drives, axes, strict=True)]
    rows = [r for r, _ in studies]
    guide_by_name = {g["occurrence"]: g for g in guides["axes"]} if guides else {}
    for row, axis in zip(rows, axes, strict=True):
        guide = guide_by_name.get(row["occurrence"])
        for name in ("saved", "reseated"):
            if name in row:
                phase = row[name]
                phase["events"] = {k: _event(axis, guide, phase[k+"_touch_mm"]) for k in ("head", "collar")}
    neighbors = _neighbors(studies, drives, items, length, required, budget)
    return dict(status="hold", basis=spec.basis, axes=rows, damper_sha256=spec.damper.sha256,
                collar_sha256=spec.collar.sha256, scope="axial_contacts_and_external_pairs", thread_verified=False,
                external_pairs=neighbors,
                surrounding_clearance_verified=False, identity_verified=False, absorption_verified=False,
                motion_authorized=False, production_release=False, purchase_authorized=False)
