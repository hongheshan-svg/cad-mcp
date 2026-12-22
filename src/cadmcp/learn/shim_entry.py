"""Check fixed-orientation shim entry against supports and installed neighbors."""
from collections import Counter
from functools import lru_cache
import math

from .stack_fit import _box, _pose
from .step_pair import _common, _mounted
from .step_scene import EPS


def _swept_box(box, delta):
    return tuple((lo+min(0., d), hi+max(0., d)) for (lo, hi), d in zip(box, delta, strict=True))


def _distance(a, b):
    return math.hypot(*(max(0., x-v, u-y) for (x, y), (u, v) in zip(a, b, strict=True)))


def _support_path(shim, support, axis, start, end, gap):
    """Bound each interval by midpoint separation minus maximum translation."""
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    from OCP.StdFail import StdFail_NotDone

    todo = [(start, end)]
    minimum = math.inf
    checks = 0
    while todo and checks < 64:
        a, b = todo.pop()
        mid = (a+b)/2
        radius = (b-a)/2
        offset = [list(r) for r in _pose(0, (0, 0), (0, 0), 0)]
        offset[axis][3] = mid
        checks += 1
        try:
            placed = _mounted(shim, offset, copy=False)
            query = BRepExtrema_DistShapeShape(placed, support)
            if not query.IsDone() or not query.NbSolution() or not math.isfinite(query.Value()):
                return dict(status="unresolved")
            dist = query.Value()
            if dist <= EPS or query.InnerSolution():
                volume = _common(placed, support)
                if volume > 0:
                    return dict(status="blocked", offset_mm=mid, common_mm3=volume)
                return dict(status="contact", offset_mm=mid)
            if dist <= gap+EPS:
                return dict(status="gap_review", offset_mm=mid, gap_mm=dist)
            if dist-radius > gap+EPS:
                minimum = min(minimum, dist-radius)
                continue
            if radius <= EPS:
                return dict(status="unresolved")
            todo.extend([(a, mid), (mid, b)])
        except (ValueError, StdFail_NotDone):
            return dict(status="unresolved")
    if todo:
        return dict(status="unresolved")
    return dict(status="separated", interval_checks=checks, lower_bound_mm=minimum)


def _entry_vectors(box, outer, request):
    """Outward displacements, reversed when assembling."""
    down = (0., 0., -request.drop_mm)
    for label, axis, sense in (("below", 2, -1), ("-X", 0, -1), ("+X", 0, 1),
                               ("-Y", 1, -1), ("+Y", 1, 1)):
        v = [0., 0., 0.]
        v[axis] = (outer[axis][1]-box[axis][0]+request.outside_mm if sense > 0 else
                   outer[axis][0]-box[axis][1]-request.outside_mm)
        yield label, [tuple(v)] if axis == 2 else [down, tuple(v)]


def _move(box, vector):
    return tuple((lo+d, hi+d) for (lo, hi), d in zip(box, vector, strict=True))


def _bypasses(box, outer, request):
    # Rise beside the obstacle, move horizontally below the seat, then lift.
    if request.bypass_mm is None:
        return
    down = (0., 0., -request.drop_mm)
    extra = outer[2][0]-box[2][1]-request.outside_mm+request.drop_mm
    if extra >= -EPS:
        return
    for label, dx, dy in (("-X", -1, 0), ("+X", 1, 0), ("-Y", 0, -1), ("+Y", 0, 1)):
        step = (dx*request.bypass_mm, dy*request.bypass_mm, 0.)
        yield "below"+label, [down, step, (0., 0., extra)]


def _clip(box, other, axis, delta, gap):
    """Outside this interval the separation on the travel axis alone suffices."""
    lo = max(min(0., delta), other[axis][0]-box[axis][1]-gap-2*EPS)
    hi = min(max(0., delta), other[axis][1]-box[axis][0]+gap+2*EPS)
    return lo, hi


def check_entries(study, solutions, cache, keys, bounds, center, shim):
    req = study.access.shim_entry
    gap = req.support_gap_mm
    high = bounds[shim][1][2]
    supports = {p.id for p in study.parts if p.role == "support"}

    @lru_cache(maxsize=4096)
    def narrow(key, turn, origin, axis, start, end):
        # Support STEP files define the fixed common frame.
        pose = _pose(turn, center, origin[:2], origin[2]-high)
        moving = _mounted(cache[keys[shim]], pose, copy=False)
        return _support_path(moving, cache[keys[key]], axis, start, end, gap)

    for solution in solutions:
        poses = solution["poses"]
        boxes = {p.id: _box(bounds[p.id], poses[p.id], p.growth_mm)
                 for p in study.parts if p.role != "shim"}
        seats = [r for r in solution["access_checks"] if r["kind"] == "seat"]
        fixtures = []
        for seat in seats:
            pose = poses[seat["plate"]]
            turn = [(1, 0), (0, 1), (-1, 0), (0, -1)].index((pose[0][0], pose[1][0]))
            xyz = tuple(seat["origin_mm"])
            placed = _pose(turn, center, xyz[:2], xyz[2]-high)
            fixtures.append((turn, xyz, _box(bounds[shim], placed, (0.,)*4)))
        all_boxes = [*boxes.values(), *(f[2] for f in fixtures)]
        outer = [(min(b[i][0] for b in all_boxes), max(b[i][1] for b in all_boxes)) for i in range(3)]
        counts = Counter()
        for index, (seat, (turn, xyz, initial)) in enumerate(zip(seats, fixtures, strict=True)):
            routes = []
            def searches():
                yield from _entry_vectors(initial, outer, req)
                if not any(row["status"] == "candidate" for row in routes):
                    yield from _bypasses(initial, outer, req)

            for label, vectors in searches():
                box, origin = initial, xyz
                points = [xyz]
                issues = []
                for leg, delta in enumerate(vectors):
                    axis = next(i for i, d in enumerate(delta) if d)
                    swept = _swept_box(box, delta)
                    for key, other in boxes.items():
                        if key == seat["plate"]:
                            # Only the final planar touch is intended. The lateral
                            # leg is below the plate by the specified drop.
                            if abs(initial[2][1]-other[2][0]) <= EPS and swept[2][1] <= other[2][0]+EPS:
                                continue
                        if _distance(swept, other) > gap+EPS:
                            continue
                        if key not in supports:
                            issues.append(dict(obstacle=key, status="box_review", leg=leg))
                            continue
                        a, b = _clip(box, other, axis, delta[axis], gap)
                        if a > b:
                            continue
                        hit = narrow(key, turn, origin, axis, a, b)
                        if hit["status"] != "separated":
                            issue = dict(obstacle=key, leg=leg, **hit)
                            if "offset_mm" in hit:
                                point = list(origin)
                                point[axis] += hit["offset_mm"]
                                issue["witness_mm"] = point
                                issue.pop("offset_mm")
                            issues.append(issue)
                    for j, (_, _, other) in enumerate(fixtures):
                        if j != index and _distance(swept, other) <= gap+EPS:
                            issues.append(dict(other_shim=j, status="box_review", leg=leg))
                    box = _move(box, delta)
                    origin = tuple(x+d for x, d in zip(origin, delta))
                    points.append(origin)
                for issue in issues:
                    issue["leg"] = len(vectors)-1-issue["leg"]
                status = "blocked" if any(i["status"] == "blocked" for i in issues) else (
                    "review" if issues else "candidate")
                routes.append(dict(entry=label, status=status, insertion_points_mm=points[::-1],
                                   travel_mm=sum(math.hypot(*v) for v in vectors), issues=issues))
                counts[label, status] += 1
            seat["shim_index"] = index
            seat["routes"] = routes
        solution["summary"]["shim_entry"] = {
            label: {status: counts[label, status] for status in ("candidate", "review", "blocked")}
            for label in sorted({k for k, _ in counts})}
        solution["summary"]["shim_sites"] = [
            dict(shim_index=row["shim_index"], plate=row["plate"],
                 candidates=[p["entry"] for p in row["routes"] if p["status"] == "candidate"])
            for row in seats]
