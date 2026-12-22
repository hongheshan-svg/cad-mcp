"""Recover static end positions from registered product features and installed cup plates."""
import math
from statistics import fmean

from ..ir.assembly_resolve import apply, invert_rigid, matmul
from ..traverse_trial import _walls
from .step_pair import _bounds


def _dot(a, b):
    return sum(x*y for x, y in zip(a, b, strict=True))


def _rotate(m, v):
    return tuple(_dot(row[:3], v) for row in m[:3])


def _registration(head, tol):
    ref = head.contact
    delta = matmul(ref.target_world_mm, invert_rigid(ref.held_world_mm))
    for check in head.witnesses:
        predicted = matmul(delta, check.held_world_mm)
        if (math.dist([r[3] for r in predicted], [r[3] for r in check.target_world_mm]) > tol
                or any(math.dist(a[:3], b[:3]) > 1e-7 for a, b in zip(predicted, check.target_world_mm))):
            raise ValueError("independent product component disagrees with registration")
    cosine = (sum(delta[i][i] for i in range(3))-1)/2
    sine = math.hypot(*(delta[i][j]-delta[j][i] for i, j in ((2, 1), (0, 2), (1, 0))))/2
    return math.degrees(math.atan2(sine, cosine))


def _head(spec, head, drive, plate):
    tol = spec.tolerance_mm
    direction = drive["axis"]
    k = max(range(3), key=lambda i: abs(direction[i]))
    sign = math.copysign(1, direction[k])
    axis = _rotate(spec.world_from_bank_mm, direction)
    if abs(direction[k]) < 1-1e-12 or abs(_dot(axis, spec.traverse_world)) > 1e-7:
        raise ValueError("require cardinal plate bores and perpendicular traverse")
    angle = _registration(head, tol)
    issues = ["product_rotation_required"] if angle > 1e-5 else []
    bank = invert_rigid(spec.world_from_bank_mm)
    walls = _walls(plate, k)
    front = _bounds(plate)[int(sign > 0)][k]
    used, cups = set(), []
    for c in head.cups:
        lip = apply(c.cup_world_mm, c.lip_local_mm)
        local = apply(bank, lip)
        uv = [x for i, x in enumerate(local) if i != k]
        holes = [w for w in walls if abs(w[2]-head.bore_mm) <= 1e-5 and math.dist(w[:2], uv) <= tol
                 and abs(w[3+int(sign > 0)]-front) <= 1e-5]
        projection = sign*(local[k]-front)
        if len(holes) != 1 or holes[0] in used or projection <= 0:
            raise ValueError("require distinct cup bores facing the projected lips")
        used.add(holes[0])
        held, target = head.contact.held_world_mm, head.contact.target_world_mm
        error = math.dist(apply(held, c.product_local_mm), lip)
        facing = tuple(-v for v in axis)
        if error > tol or math.dist(_rotate(held, c.normal_local), facing) > 1e-6:
            raise ValueError("cup center or product normal inconsistent at reference")
        if math.dist(_rotate(target, c.normal_local), facing) > 1e-6:
            raise ValueError("target contact normal incompatible with pickup axis")
        gaps = c.sampled_gaps_mm
        cups.append(dict(name=c.name, reference_world_mm=lip, target_world_mm=apply(target, c.product_local_mm),
                         reference_error_mm=error, bore_offset_mm=math.dist(holes[0][:2], uv),
                         projection_mm=projection, sample_count=len(gaps),
                         sampled_gap_range_mm=[min(gaps), max(gaps)] if gaps else None))
    if any(abs(x) > tol for c in head.cups for x in c.sampled_gaps_mm):
        issues.append("lip_sample_gap")
    # Centroids are invariant under a permutation of symmetric pickup points.
    change = [fmean(c["target_world_mm"][i]-c["reference_world_mm"][i] for c in cups) for i in range(3)]
    work = _dot(axis, change)
    if not 0 < work <= 1e6:
        raise ValueError("pickup requires a positive working displacement")
    sources = [dict(name=r.name, configuration=r.configuration, sha256=r.sha256)
               for r in [head.contact, *head.witnesses]]
    return dict(occurrence=head.occurrence, station=head.station, plate=head.plate, axis_world=axis,
                work_mm=work, traverse_mm=_dot(spec.traverse_world, change), orientation_change_deg=angle,
                issues=issues, cups=cups, product_sources=sources)


def plan_pickup(spec, drives, bodies):
    by_name = {h.occurrence: h for h in spec.heads}
    heads = []
    for drive in drives:
        head = by_name[drive["occurrence"]]
        heads.append(_head(spec, head, drive, bodies[head.plate]))
    shift = fmean(row["traverse_mm"] for row in heads)
    for row in heads:
        used = set()
        for c in row["cups"]:
            end = tuple(x + shift*t + row["work_mm"]*a for x, t, a in
                        zip(c["reference_world_mm"], spec.traverse_world, row["axis_world"]))
            hits = [p for p in row["cups"] if math.dist(end, p["target_world_mm"]) <= spec.tolerance_mm]
            if len(hits) != 1 or hits[0]["name"] in used:
                raise ValueError("no unique cup pattern at a common traverse")
            hit = hits[0]
            used.add(hit["name"])
            c.update(target_point=hit["name"], center_error_mm=math.dist(end, hit["target_world_mm"]))
        row["translation_pose_matches"] = "product_rotation_required" not in row["issues"]
    return dict(status="hold", basis=spec.basis, heads=heads, traverse_world=spec.traverse_world,
                common_traverse_mm=shift, centers_match=True, tolerance_mm=spec.tolerance_mm,
                translation_pose_matches=all(h["translation_pose_matches"] for h in heads),
                traverse_reach_verified=False, seal_verified=False, motion_authorized=False, production_release=False)
