"""Resolve the approach of both stops and sweep a registered product family."""
import base64
import gzip
import hashlib
from itertools import combinations

from ..cylinder_trial import match_bodies, signature
from ..drawing_scope import spec_digest
from ..pusher_changeover import compare_strokes, contact_specs, squeeze_bounds
from .bench_export import _roundtrip
from .contact_sweep import contact_sweep
from .indexed_landing import _move, _unit
from .landing_pusher import _NEAR, _approach, _delta, _pairs
from .step_pair import _common, _mounted
from .translation import _distance


def _tolerance(shape):
    from OCP.BRep import BRep_Tool
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_VERTEX

    return max(BRep_Tool.MaxTolerance_s(shape, t) for t in (TopAbs_FACE, TopAbs_EDGE, TopAbs_VERTEX))


def _event(q, a, b, axis):
    hit = _approach(a, b, axis, q.stroke_mm, q.curve_budget)
    guard = _tolerance(a)+_tolerance(b)+_NEAR
    info = dict(approach=hit, guard_mm=guard, bracketed=False)
    if hit["status"] != "near":
        return info
    x = hit["travel_mm"]
    lo, hi = x-q.probe_mm, x+q.probe_mm
    if q.probe_mm <= guard or lo <= 0. or hi > q.stroke_mm or hit["overlap_mm3"]:
        return info
    before, _ = _distance(a, b, _delta(axis, lo))
    _, after = _distance(a, b, _delta(axis, hi))
    return dict(info, lower_mm=lo, upper_mm=hi, gap_before_mm=before, overlap_after_mm3=after,
                bracketed=before > guard and after > 0.)


def _internal(group):
    return [dict(pair=[a, b], overlap_mm3=volume) for (a, u), (b, v) in combinations(group.items(), 2)
            if (volume := _common(u, v))]


def _scene(q, v, moving, product, fixed, axis, row):
    # Export the separated side of both contact brackets, never a deformed seal.
    front = row["front_contact"]["lower_mm"]
    rear = row["rear_contact"]["lower_mm"]
    items = {**fixed, **{k: _move(s, _delta(axis, rear)) for k, s in product.items()},
             **{k: _move(s, _delta(axis, front+rear)) for k, s in moving.items()}}
    opened, raw = _roundtrip(items)
    for key, shape in items.items():
        match_bodies([shape], [signature(opened[key])])
    gaps = {}
    for a, b in ((q.front, v.front_target), (v.rear_target, q.rear)):
        gap, overlap = _distance(opened[a], opened[b], (0., 0., 0.))
        expected = row["front_contact" if a == q.front else "rear_contact"]["gap_before_mm"]
        if gap <= _NEAR or overlap or abs(gap-expected) > _NEAR:
            raise ValueError("contact separation changed on STEP readback")
        gaps[a] = gap
    packed = gzip.compress(raw, compresslevel=6, mtime=0)
    if len(packed) > 3 << 20:
        raise ValueError("contact STEP exceeds limit")
    return dict(sha256=hashlib.sha256(raw).hexdigest(), step_gzip_base64=base64.b64encode(packed).decode("ascii"),
                gaps_mm=gaps, stroke_mm=front+rear, product_offset_mm=rear, production_release=False)


def _counterexample(a, b, axis, stroke, follow, first):
    # Compare endpoints under two kinematic hypotheses. A gap at the end
    # cannot erase a critical approach earlier in the sweep.
    row = {}
    for mode, advance in (("stuck", 0.), ("follow", follow)):
        gap, overlap = _distance(a, b, _delta(axis, stroke-advance))
        row[mode] = dict(relative_mm=stroke-advance, gap_mm=gap, overlap_mm3=overlap)
        if first is not None:
            row[mode]["near_stroke_mm"] = first+advance
    return row


def _variant(q, v, moving, fixed, product, axis):
    front = _event(q, moving[q.front], product[v.front_target], axis)
    rear = _event(q, product[v.rear_target], fixed[q.rear], axis)
    issues = [k+"_unconfirmed" for k, event in (("front", front), ("rear", rear)) if not event["bracketed"]]
    row = dict(basis=v.basis, issues=issues, front_contact=front, rear_contact=rear,
               product_overlaps=_internal(product), paths=[], slide=[])
    if issues:
        return row
    touch = row["double_contact_mm"] = [front[k]+rear[k] for k in ("lower_mm", "upper_mm")]
    limit = q.stroke_mm
    for name, a, group, key, b in _pairs(moving, product, fixed):
        if group == "product" and (name, key) == (q.front, v.front_target):
            continue
        hit = _approach(a, b, axis, q.stroke_mm, q.curve_budget)
        # Relative drive travel can be greatest when the workpiece sticks.
        # A translating fixture sees full stroke regardless of workpiece motion.
        bound = max(0., hit.get("travel_mm", q.stroke_mm)-_tolerance(a)-_tolerance(b)-_NEAR)
        entry = dict(member=name, group=group, obstacle=key, check=hit, bound_mm=bound)
        if hit["status"] == "near" and group == "product" and hit["travel_mm"] > front["upper_mm"] and touch[1] < q.stroke_mm:
            entry["at_limit"] = _counterexample(a, b, axis, q.stroke_mm,
                                                 rear["approach"]["travel_mm"], hit["travel_mm"])
        row["paths"].append(entry)
        limit = min(limit, bound)
        if hit["status"] == "unresolved":
            issues.append("path_unresolved")
    row["path_bound_mm"] = limit
    if touch[1] < q.stroke_mm:
        row["pad_at_limit"] = _counterexample(moving[q.front], product[v.front_target], axis, q.stroke_mm,
                                              rear["approach"]["travel_mm"], None)
    if limit <= touch[1]:
        issues.append("insufficient_approach")
    demand = row["squeeze"] = squeeze_bounds(v.duty) if v.duty else None
    if v.duty and not demand:
        issues.append("insufficient_drive_or_front_capacity")
    distance = rear["upper_mm"]+(demand["rear_motion_mm"] if demand else 0.)+(q.axial_budget_mm or 0.)
    row["slide_mm"] = distance
    for name, part in product.items():
        for key, tool in fixed.items():
            if (name, key) == (v.rear_target, q.rear):
                continue
            if (name, key) in v.supports:
                check = contact_sweep(tool, part, _delta(axis, -distance), curve_budget=q.curve_budget)
                clear = check["status"] in ("box_separated", "no_nominal_overlap")
            else:
                check = _approach(part, tool, axis, distance, q.curve_budget)
                clear = check["status"] == "separated"
            row["slide"].append(dict(member=name, fixture=key, check=check))
            if not clear:
                issues.append("slide_unconfirmed")
    if q.export_contact and not issues:
        row["approach_step"] = _scene(q, v, moving, product, fixed, axis, row)
    return row


def review_changeover(q, load):
    def build(parts):
        return {name: _mounted(load(p.source), p.pose_mm[:3]) for name, p in parts.items()}

    moving, fixed = build(q.moving), build(q.fixed)
    rows = {name: _variant(q, v, moving, fixed, build(v.parts), _unit(q.toward))
            for name, v in q.variants.items()}
    for name, row in rows.items():
        if scene := row.get("approach_step"):
            row["native_trial"] = contact_specs(q, name, scene)
    return dict(status="hold", basis=q.basis, input_sha256=spec_digest(q.model_dump(mode="json")),
                moving_overlaps=_internal(moving), fixed_overlaps=_internal(fixed),
                variants=rows, shared=compare_strokes(q, rows), scope="axial_quasistatic_trial",
                seal_verified=False, motion_authorized=False, production_release=False,
                pending=["internal_overlaps", "support_and_guidance", "force_curves_and_axis_errors",
                         "jam_detection", "actuator_force_and_stopping", "seal_tests", "native_assembly"])
