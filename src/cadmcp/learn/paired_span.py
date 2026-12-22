"""Compare an isolated span change with an adjacent-member correction on registered STEP solids."""
import base64
import hashlib
import math
from itertools import combinations

from ..paired_span import partition
from .bench_export import _match, _measure, _roundtrip
from .span_resize import _move, resize
from .channel_export import _solid
from .step_change import _difference, _tool
from .step_pair import _bounds, _overlap, _volume
from .translation import _gap

_EPS = 1e-5


def _distance_bound(a, b):
    return math.hypot(*(max(0., low-other_high, other_low-high)
                        for low, high, other_low, other_high in zip(*a, *b, strict=True)))


def _measure_pair(first, second, bound, limit):
    if bound > limit + _EPS:
        return dict(state="outside_band", lower_bound_mm=bound)
    if bound <= _EPS:
        volume, common = _overlap(first, second)
        if volume > 0:
            return dict(state="overlap", volume_mm3=volume, region_mm=_bounds(common), gap_mm=0.)
    distance = _gap(first, second)
    return dict(state="contact" if distance <= _EPS else "near" if distance <= limit else "outside_band",
                gap_mm=distance)


def _delta(old, new):
    if new["state"] == "overlap":
        if old["state"] != "overlap":
            return "new_overlap"
        if new["volume_mm3"] > old["volume_mm3"] + _EPS:
            return "larger_overlap"
        return "remaining_overlap"
    if old["state"] == "overlap":
        return "cleared_overlap"
    if new["state"] != old["state"]:
        if old["state"] == "contact":
            return "contact_lost"
        return "contact_added" if new["state"] == "contact" else "band_change"
    if old["state"] == "near" and abs(old["gap_mm"]-new["gap_mm"]) > _EPS:
        return "gap_change"
    return "unchanged_class"


def _audit(scenes, boxes, limit):
    rows = []
    counts = {stage: dict(overlaps=0, new_or_larger=0, contacts=0) for stage in scenes}
    for left, right in combinations(scenes["original"], 2):
        distances = {name: _distance_bound(bounds[left], bounds[right]) for name, bounds in boxes.items()}
        if min(distances.values()) > limit + _EPS:
            continue
        history, cache = {}, {}
        for name, bodies in scenes.items():
            a, b = bodies[left], bodies[right]
            key = id(a), id(b)
            if key not in cache:
                try:
                    cache[key] = _measure_pair(a, b, distances[name], limit)
                except (ValueError, RuntimeError) as exc:
                    raise ValueError(f"{name} {left} / {right}: {exc}") from exc
            row = cache[key].copy()
            if name != "original":
                row["change"] = _delta(history["original"], row)
                if row["change"] in ("new_overlap", "larger_overlap"):
                    counts[name]["new_or_larger"] += 1
            if row["state"] == "overlap":
                counts[name]["overlaps"] += 1
            if row["state"] == "contact":
                counts[name]["contacts"] += 1
            history[name] = row
        if any(row["state"] != "outside_band" for row in history.values()):
            rows.append(dict(pair=[left, right], stages=history))
    return rows, counts


def _check_layout(request, layout, boxes):
    low, high = request.low.body, request.high.body
    axis = "XYZ".index(request.axis)
    a, b = (row[axis] for row in boxes[low])
    c, d = (row[axis] for row in boxes[high])
    if (math.dist([a, d], layout["outer_limits_mm"]) > _EPS
            or math.dist([b, c], layout["inner_limits_mm"]) > _EPS):
        raise ValueError("trial does not preserve the outside planes and intended seam")


def _relieve(body, cuts):
    """Measure the small removed region directly, independently of whole-panel quadrature."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut

    history = []
    for edit in cuts:
        tool = _tool(edit.tool)
        expected, _ = _overlap(body, tool)
        op = BRepAlgoAPI_Cut(body, tool)
        if not op.IsDone() or expected <= 1e-7:
            raise ValueError(f"empty or failed relief: {edit.name}")
        op.SimplifyResult(True, True)
        result = _solid(op.Shape())
        delta = _difference(body, result)
        removed = delta["removed"]["volume_mm3"]
        if (delta["added"]["count"] or not delta["removed"]["count"]
                or not math.isclose(removed, expected, rel_tol=1e-8, abs_tol=_EPS)
                or _overlap(result, tool)[0] > 0):
            raise ValueError(f"inconsistent relief: {edit.name}")
        history.append(dict(name=edit.name, operation="remove", volume_delta_mm3=-removed,
                            tool_intersection_mm3=expected, whole_volume_residual_mm3=_volume(body)-_volume(result)-removed))
        body = result
    return body, history


def balance(request, data):
    if hashlib.sha256(data).hexdigest() != request.scene.sha256:
        raise ValueError("scene digest changed")
    solids = []
    _measure(len(request.bounds_mm), data, _capture=solids, max_count=48)
    indices = _match(solids, [a+b for a, b in request.bounds_mm.values()])
    src = {name: solids[i] for name, i in zip(request.bounds_mm, indices, strict=True)}
    original = {name: _bounds(s) for name, s in src.items()}
    left, right, layout = partition(request, original)
    axis = "XYZ".index(request.axis)
    log, shifts = [], {}
    one = src.copy()
    both = None
    for end, spec, shift in ((request.low, left, left.high_shift_mm),
                             (request.high, right, right.low_shift_mm)):
        stage = one if both is None else both
        stage[end.body], row = resize(src[end.body], spec)
        log.append(row)
        for key in end.following:
            stage[key] = _move(src[key], axis, shift)
            shifts[key] = shift
        if both is None:
            both = one.copy()
    for key in request.center_followers:
        shifts[key] = layout["center_shift_mm"]
        both[key] = _move(src[key], axis, shifts[key])
    scenes = dict(original=src, single=one, balanced=both)
    final = both
    if request.low.reliefs or request.high.reliefs:
        final = both.copy()
        for end in (request.low, request.high):
            final[end.body], edits = _relieve(both[end.body], end.reliefs)
            if any(math.dist(a, b) > _EPS for a, b in zip(_bounds(final[end.body]), _bounds(both[end.body]))):
                raise ValueError("relief changed the member envelope")
            log.extend(dict(row, body=end.body) for row in edits)
        scenes["relieved"] = final
    trial = None
    if request.export_trial:
        reopened, raw = _roundtrip(final, max_bytes=16 << 20)
        for key in (request.low.body, request.high.body):
            if not _difference(final[key], reopened[key])["same_solid"]:
                raise ValueError(f"reopened trial member differs: {key}")
        scenes["reopened"] = reopened
        trial = dict(step_base64=base64.b64encode(raw).decode("ascii"),
                     sha256=hashlib.sha256(raw).hexdigest(), production_release=False)
    boxes = {stage: {name: _bounds(s) for name, s in bodies.items()} for stage, bodies in scenes.items()}
    for name in list(scenes)[2:]:
        _check_layout(request, layout, boxes[name])
    pairs, counts = _audit(scenes, boxes, request.review_distance_mm)
    layout["measured_gap_mm"] = {
        name: _gap(bodies[request.low.body], bodies[request.high.body])
        for name, bodies in scenes.items() if name not in ("original", "single")
    }
    if any(value < layout["separation_mm"]-_EPS for value in layout["measured_gap_mm"].values()):
        raise ValueError("measured gap below intended seam")
    if trial:
        previous = list(scenes)[-2]
        for row in pairs:
            a, b = (row["stages"][name] for name in (previous, "reopened"))
            if (a["state"] != b["state"] or any(not math.isclose(a.get(k, 0), b.get(k, 0),
                    rel_tol=1e-6, abs_tol=_EPS) for k in ("volume_mm3", "gap_mm") if k in a and k in b)):
                raise ValueError(f"reopened pair differs: {row['pair']}")
        trial.update(bounds_mm=boxes["reopened"], member_shapes_checked=[request.low.body, request.high.body])
    last = list(scenes)[-1]
    changes = {name: dict(before_mm=original[name], after_mm=boxes[last][name],
                          volume_delta_mm3=_volume(final[name])-_volume(src[name]))
               for name in src if final[name] is not src[name]}
    return dict(basis=request.basis, scene_sha256=request.scene.sha256, layout=layout, replay=log,
                shifts_mm=shifts, changes=changes, fixed=sorted(src.keys()-changes.keys()),
                solid_count=len(src), pair_count=math.comb(len(src), 2), pairs=pairs, summary=counts,
                final_stage=last, trial=trial, review_distance_mm=request.review_distance_mm,
                remaining_overlaps=counts[last]["overlaps"], status="review_only", motion_verified=False,
                mounting_verified=False, production_release=False)
