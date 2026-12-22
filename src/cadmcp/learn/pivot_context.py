"""Prove a local replacement against a host before checking external static and swing pairs."""
from collections import Counter
import hashlib
import math

from .body_motion import _match
from .paired_span import _distance_bound, _EPS
from .pivot_sweep import _pair, swept_box
from .step_change import _difference
from .step_leaf import _measure
from .step_pair import _bounds, _mounted
from .translation import _distance


def _parts(data, bounds):
    solids = []
    _measure(len(bounds), data, _capture=solids, max_count=48)
    match = _match(solids, [lo+hi for lo, hi in bounds.values()])
    return {k: solids[i] for k, i in zip(bounds, match, strict=True)}


def _neighbors(request, data, original):
    solids = []
    _measure(request.host_count, data, _capture=solids, max_count=2048)
    mounted = [_mounted(s, request.world_from_host, copy=False) for s in solids]
    bounds = [sum(_bounds(s), ()) for s in mounted]
    used = set()
    for key, part in original.items():
        box = sum(_bounds(part), ())
        candidates = [i for i, b in enumerate(bounds) if math.dist(box, b) < .001]
        if not candidates or len(candidates) > 8:
            raise ValueError(f"{key}: missing or ambiguous host placement")
        hits = [i for i in candidates if _difference(mounted[i], part)["same_solid"]]
        if len(hits) != 1 or hits[0] in used:
            raise ValueError(f"{key}: expected a unique matching original solid in host")
        used.add(hits[0])
    for i, shape in enumerate(mounted):
        if i not in used:
            yield shape, None, None
    if request.keepouts:
        from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
        from OCP.gp import gp_Pnt

        for name, box in request.keepouts.items():
            lo, hi = box.bounds_mm
            yield BRepPrimAPI_MakeBox(gp_Pnt(*lo), gp_Pnt(*hi)).Shape(), name, box.basis


def _static(a, b, target):
    gap, volume = _distance(a, b, (0., 0., 0.))
    return dict(gap_mm=gap, overlap_mm3=volume,
                status="overlap" if volume else "clearance_hold" if gap <= target+_EPS else "clear")


def check(request, host, original, revised):
    motion = request.motion
    for ref, data in ((request.host, host), (request.original, original), (motion.scene, revised)):
        if hashlib.sha256(data).hexdigest() != ref.sha256:
            raise ValueError("pivot context digest changed")
    old = _parts(original, request.original_bounds_mm)
    new = _parts(revised, motion.bounds_mm)
    old_boxes = {k: _bounds(s) for k, s in old.items()}
    boxes = {k: _bounds(s) for k, s in new.items()}
    groups = {k: g for g in motion.groups for k in g.members}
    axis = "XYZ".index(motion.axis)
    envelopes = {k: swept_box(boxes[k], axis, g.pivot_mm, (0., g.turn_deg)) for k, g in groups.items()}
    target = motion.clearance_mm+motion.loss_mm
    neighbor = "_context"
    while neighbor in new:
        neighbor += "_"
    reports = []
    budget = [3200]
    for obstacle, label, basis in _neighbors(request, host, old):
        bound = _bounds(obstacle)
        source = {**new, neighbor: obstacle}
        env = {**envelopes, neighbor: (bound, 0.)}
        placement = {**boxes, neighbor: bound}
        static_rows, moving_rows = [], []
        for key, shape in new.items():
            broad = min(_distance_bound(b, bound) for b in (old_boxes[key], boxes[key]))
            if broad <= target+_EPS:
                if budget[0] < 2:
                    static_rows.append(dict(member=key, status="unresolved"))
                else:
                    budget[0] -= 2
                    before = _static(old[key], obstacle, target)
                    after = _static(shape, obstacle, target)
                    if label is not None:
                        for reading in (before, after):
                            if reading["status"] == "overlap":
                                reading["status"] = "envelope_hit"
                    static_rows.append(dict(member=key, before=before, after=after, status=after["status"]))
            if key in groups and _distance_bound(envelopes[key][0], bound) <= target+_EPS:
                row = _pair((key, neighbor), groups, axis, source, placement, env, target, motion.pair_budget, budget)
                row.pop("pair")
                row.pop("envelope_shift", None)
                if label is not None and row["status"] == "collision":
                    row["status"] = "envelope_hit"
                moving_rows.append(dict(member=key, **row))
        reports.append(dict(kind="envelope" if label is not None else "solid", label=label, basis=basis, bounds_mm=bound,
                            static=static_rows, moving=moving_rows))

    def summary(rows):
        static, moving = Counter(), Counter()
        for row in rows:
            static["box_clear"] += len(new)-len(row["static"])
            moving["box_clear"] += len(groups)-len(row["moving"])
            static.update(p["status"] for p in row["static"])
            moving.update(p["status"] for p in row["moving"])
        return dict(neighbors=len(rows), static_pairs=static.total(), swing_pairs=moving.total(),
                    static=dict(static), swing=dict(moving))

    solids = summary([r for r in reports if r["kind"] == "solid"])
    keepouts = summary([r for r in reports if r["kind"] == "envelope"])
    hits = [r for r in reports if r["static"] or r["moving"]]
    hold = any(p["status"] not in ("clear", "bounded_clear")
               for r in hits for p in r["static"]+r["moving"])
    return dict(basis=motion.basis, host_sha256=request.host.sha256, original_sha256=request.original.sha256,
                revised_sha256=motion.scene.sha256, matched_originals=len(old), target_mm=target,
                solids=solids, keepouts=keepouts, evaluated=3200-budget[0],
                detailed_neighbors=hits[:128], truncated=len(hits) > 128, status="hold" if hold else "external_clear",
                coverage="external_pairs_only", internal_verified=False, motion_authorized=False, production_release=False)
