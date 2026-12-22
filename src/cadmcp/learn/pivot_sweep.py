"""Bound complete independent angular intervals, with STEP witnesses for violations."""
from collections import Counter, deque
import hashlib
from itertools import combinations, product
import math

from ..pivot_sweep import swept_box, transform
from .bench_export import _match, _measure
from .paired_span import _distance_bound, _EPS
from .pivot_seat import review
from .step_pair import _bounds, _mounted
from .translation import _distance


def _pair(keys, groups, axis, src, boxes, envelopes, target, budget, remaining):
    active = [groups[k] for k in keys if k in groups]
    ranges = tuple((0., g.turn_deg) for g in active)
    broad = _distance_bound(*(envelopes[k][0] for k in keys))
    row = dict(pair=keys, axes=[g.name for g in active], box_bound_mm=broad, evaluated=0)
    if broad > target+_EPS:
        return dict(row, status="bounded_clear", lower_bound_mm=broad, method="envelope")
    if len(active) == 1:
        # In the moving frame the other body rotates by the opposite angle.
        # A stop which touches only at zero may separate along a body axis.
        moving, fixed = keys if keys[0] in groups else keys[::-1]
        g = active[0]
        reverse, _ = swept_box(boxes[fixed], axis, g.pivot_mm, (0., -g.turn_deg))
        inverse = _distance_bound(boxes[moving], reverse)
        if inverse > target+_EPS:
            return dict(row, status="bounded_clear", lower_bound_mm=inverse, method="inverse_envelope")
        projections = []
        for frame, box, other in (("world", envelopes[moving][0], boxes[fixed]),
                                  (moving, boxes[moving], reverse)):
            for i, (low, high, a, b) in enumerate(zip(*box, *other, strict=True)):
                projections.append((max(low-b, a-high), frame, "XYZ"[i]))
        margin, frame, coordinate = max(projections)
        row["projection"] = dict(frame=frame, axis=coordinate, signed_margin_mm=margin)
        # These offsets separate a single pair of envelopes. Moving the
        # complete rigid group AND its axis is essential to preserve the sweep.
        swept = envelopes[moving][0]
        row["envelope_shift"] = dict(
            moving_group=g.name, fixed=fixed, move_pivot_with_group=True,
            negative_mm=[boxes[fixed][0][i]-swept[1][i]-target for i in range(3)],
            positive_mm=[boxes[fixed][1][i]-swept[0][i]+target for i in range(3)],
            pair_only=True, requires_recheck=True)
    samples = {}

    def test(angles):
        if angles in samples:
            return samples[angles]
        if len(samples) >= budget or not remaining[0]:
            return None
        remaining[0] -= 1
        shapes = []
        degrees = dict(zip(row["axes"], angles, strict=True))
        for k in keys:
            group = groups.get(k)
            if group and degrees[group.name]:
                pose = transform(axis, group.pivot_mm, degrees[group.name])
                shapes.append(_mounted(src[k], pose, copy=False))
            else:
                shapes.append(src[k])
        gap, volume = _distance(*shapes, (0., 0., 0.))
        point = dict(degrees=degrees, gap_mm=gap if not volume else 0., overlap_mm3=volume)
        samples[angles] = point
        row["evaluated"] += 1
        return point

    def result(status, **extra):
        if samples:
            row["witness"] = min(samples.values(), key=lambda p: (p["gap_mm"], -p["overlap_mm3"]))
        return dict(row, status=status, **extra)

    def middle(rect):
        return tuple((a+b)/2 for a, b in rect)

    def issue(point):
        if point["overlap_mm3"] > 0:
            return "collision"
        if point["gap_mm"] <= target+_EPS:
            return "clearance_hold"
        return None

    row["probes"] = []
    # Include asynchronous endpoint combinations, even when both closed and
    # both open are clear. Do not let an endpoint contact hide a midpoint clash.
    for angles in [*product(*ranges), middle(ranges)]:
        probe = test(angles)
        if probe is None:
            break
        row["probes"].append(probe)
    for status in ("collision", "clearance_hold"):
        if any(issue(p) == status for p in samples.values()):
            return result(status)

    queue = deque([ranges])
    minimum = math.inf
    while queue:
        rect = queue.popleft()
        interval = dict(zip(row["axes"], rect, strict=True))
        bounds = [swept_box(boxes[k], axis, groups[k].pivot_mm, interval[groups[k].name])[0]
                  if k in groups else boxes[k] for k in keys]
        box_gap = _distance_bound(*bounds)
        if box_gap > target+_EPS:
            minimum = min(minimum, box_gap)
            continue
        mid = middle(rect)
        probe = test(mid)
        if probe is None:
            return result("unresolved", reason="sample_budget", pending_ranges_deg=interval)
        if status := issue(probe):
            return result(status)
        # Every material point stays within this chord of its midpoint pose.
        # For independent groups the relative displacement is at most their sum.
        chords = [2*envelopes[k][1]*math.sin(math.radians(abs(b-a))/4)
                  for k, (a, b) in zip((k for k in keys if k in groups), rect, strict=True)]
        bound = probe["gap_mm"]-sum(chords)
        if bound > target+_EPS:
            minimum = min(minimum, bound)
            continue
        j = chords.index(max(chords))
        a, b = rect[j]
        if abs(b-a) < 1e-8:
            return result("unresolved", reason="angular_resolution", pending_ranges_deg=interval)
        for half in [(a, mid[j]), (mid[j], b)]:
            queue.append((*rect[:j], half, *rect[j+1:]))
    row.pop("envelope_shift", None)
    return result("bounded_clear", lower_bound_mm=minimum, method="subdivision")


def sweep(request, data):
    if hashlib.sha256(data).hexdigest() != request.scene.sha256:
        raise ValueError("scene digest changed")
    solids = []
    _measure(len(request.bounds_mm), data, _capture=solids, max_count=48)
    indices = _match(solids, [a+b for a, b in request.bounds_mm.values()])
    src = {k: solids[i] for k, i in zip(request.bounds_mm, indices, strict=True)}
    boxes = {k: _bounds(v) for k, v in src.items()}
    axis = "XYZ".index(request.axis)
    groups = {k: g for g in request.groups for k in g.members}
    envelopes = {k: swept_box(boxes[k], axis, g.pivot_mm, (0., g.turn_deg))
                 for k, g in groups.items()}
    envelopes.update({k: (box, 0.) for k, box in boxes.items() if k not in groups})
    target = request.clearance_mm+request.loss_mm
    remaining, rows = [3200], []
    for keys in combinations(src, 2):
        if groups.get(keys[0]) is groups.get(keys[1]):
            continue
        try:
            row = _pair(keys, groups, axis, src, boxes, envelopes, target, request.pair_budget, remaining)
            if request.inspect_seats:
                seat = review(row, groups, axis, src, boxes, target)
                if seat is not None:
                    row["seat"] = seat
        except (ValueError, RuntimeError, ArithmeticError) as exc:
            raise ValueError(f"cannot resolve {keys}: {exc}") from exc
        rows.append(row)
    counts = Counter(r["status"] for r in rows)
    clear = counts["bounded_clear"] == len(rows)
    seats = Counter(r["seat"]["status"] for r in rows if "seat" in r)
    return dict(basis=request.basis, scene_sha256=request.scene.sha256, axis=request.axis,
                seat_summary=dict(seats) if request.inspect_seats else None,
                groups=[g.model_dump(mode="json") for g in request.groups], fixed=sorted(src.keys()-groups.keys()),
                clearance_mm=request.clearance_mm, loss_mm=request.loss_mm,
                swept_bounds_mm={k: env[0] for k, env in envelopes.items()}, pairs=rows,
                relative_pairs=len(rows), summary=dict(counts), evaluated=3200-remaining[0],
                coverage="independent_angles_between_groups_only", status="bounded_clear" if clear else "hold",
                motion_authorized=False, production_release=False)
