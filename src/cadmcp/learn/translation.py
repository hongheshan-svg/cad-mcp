"""Bound the separation of rigidly translated solids from fixed solids in mm."""
from collections import deque
from itertools import chain
import math

from ..ir.assembly_resolve import translate
from .step_pair import _bounds, _common, _mounted

_EPS = 1e-6


def _box_gap(moving, fixed, start, end):
    """Distance between the enclosing swept box and the fixed box."""
    return math.hypot(*(max(0., a + min(x, y) - d, c - b - max(x, y))
                        for a, b, c, d, x, y in zip(*moving, *fixed, start, end, strict=True)))


def _gap(shape, obstacle):
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape

    d = BRepExtrema_DistShapeShape(shape, obstacle)
    if not d.IsDone() or not d.NbSolution() or not math.isfinite(d.Value()) or d.Value() < 0:
        raise ValueError("indeterminate translation clearance")
    if not d.InnerSolution():
        return d.Value()
    from OCP.TopAbs import TopAbs_SHELL, TopAbs_SOLID
    if shape.ShapeType() != TopAbs_SOLID or obstacle.ShapeType() != TopAbs_SOLID:
        return 0.
    # The kernel can report containment for disjoint solids after rotation.
    # Only disjoint enclosing boxes rule containment out. Measure all shells
    # again, without the solid classifier, before accepting any positive gap.
    lower = _box_gap(_bounds(shape), _bounds(obstacle), (0.,)*3, (0.,)*3)
    if lower <= _EPS:
        return 0.
    from .locator_walls import _items
    shells = [list(_items(obj, TopAbs_SHELL, "Shell")) for obj in (shape, obstacle)]
    measured = min((_gap(a, b) for a in shells[0] for b in shells[1]), default=0.)
    if measured+_EPS < lower:
        raise ValueError("shell distance contradicts disjoint solid bounds")
    return measured


def _distance(solid, obstacle, offset):
    from OCP.TopAbs import TopAbs_COMPOUND, TopAbs_COMPSOLID, TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    def members(obj):
        it = TopExp_Explorer(obj, TopAbs_SOLID)
        while it.More():
            yield it.Current()
            it.Next()

    shape = _mounted(solid, translate(*offset)[:3], copy=False)
    gap = _gap(shape, obstacle)
    # A Boolean cut can wrap even a single solid in a compound. The
    # compound distance may only see boundary separation for a nested
    # solid. Keep that lower bound for any loose faces, but check each
    # solid pair for containment before accepting a positive distance.
    if gap > 0 and any(obj.ShapeType() in (TopAbs_COMPOUND, TopAbs_COMPSOLID) for obj in (shape, obstacle)):
        fixed = list(members(obstacle))
        for one in members(shape):
            for other in fixed:
                gap = min(gap, _gap(one, other))
                if not gap:
                    break
            if not gap:
                break
    overlap = _common(shape, obstacle) if gap <= _EPS else 0.
    return gap, overlap


def check_translation(moving, fixed, points, required, budget):
    """Check all waypoints and entire segments. A budget limit never implies clearance."""
    if not moving or not fixed or len(points) < 2 or not math.isfinite(required) or required <= 0:
        raise ValueError("expected two solid groups, a path and positive clearance")
    bodies = {name: _bounds(s) for name, s in moving.items()}
    obstacles = {name: _bounds(s) for name, s in fixed.items()}
    corners = chain.from_iterable(chain(bodies.values(), obstacles.values()))
    if any(len(p) != 3 or not all(map(math.isfinite, p)) for p in chain(points, corners)):
        raise ValueError("expected finite path coordinates and solid bounds")
    samples = {}
    limiting = None

    def blocked(where, gap, volume):
        # A first hit on the workpiece can hide both jaws hitting at the same pose.
        # Inspect the other pairs at that pose within the original distance budget.
        mid = where["offset_mm"]
        hits = []
        complete = True
        for key, box in bodies.items():
            for name, obstacle in obstacles.items():
                pair = (key, name, mid)
                if pair not in samples:
                    if _box_gap(box, obstacle, mid, mid) > required + _EPS:
                        continue
                    if len(samples) >= budget:
                        complete = False
                        continue
                    samples[pair] = _distance(moving[key], fixed[name], mid)
                distance, overlap = samples[pair]
                if distance <= required:
                    hits.append(dict(moving=key, obstacle=name, gap_mm=distance, overlap_mm3=overlap))
        return dict(status="blocked", witness=dict(where, gap_mm=gap, overlap_mm3=volume),
                    violations_at_offset=hits, offset_scan_complete=complete)

    def examine(start, end, *, waypoint=None, segment=None):
        nonlocal limiting
        queue = deque([(start, end)])
        while queue:
            a, b = queue.popleft()
            mid = tuple((x+y)/2 for x, y in zip(a, b, strict=True))
            radius = math.dist(a, b)/2
            bound, limiting_pair = math.inf, None
            split = False
            for key, box in bodies.items():
                for name, obstacle in obstacles.items():
                    lower = _box_gap(box, obstacle, a, b) - _EPS
                    if not math.isfinite(lower):
                        raise ValueError("invalid swept bounding box")
                    if lower <= required:
                        pair = (key, name, mid)
                        where = dict(moving=key, obstacle=name, offset_mm=mid, interval_mm=[a, b],
                                     waypoint=waypoint, segment=segment)
                        if pair not in samples:
                            if len(samples) >= budget:
                                return dict(status="unresolved", reason="budget", witness=where)
                            samples[pair] = _distance(moving[key], fixed[name], mid)
                        gap, volume = samples[pair]
                        if gap <= required:
                            return blocked(where, gap, volume)
                        # Translating by at most r reduces solid distance by at most r.
                        lower = gap - radius - _EPS
                        if lower <= required:
                            if radius <= _EPS:
                                return dict(status="unresolved", reason="precision", witness=where)
                            split = True
                    if lower < bound:
                        bound, limiting_pair = lower, (key, name)
            if split:
                queue.extend(((a, mid), (mid, b)))
            elif limiting is None or bound < limiting["gap_lower_mm"]:
                limiting = dict(gap_lower_mm=bound, moving=limiting_pair[0], obstacle=limiting_pair[1],
                                interval_mm=[a, b], waypoint=waypoint, segment=segment)
        return None

    result = dict(points_mm=points, length_mm=sum(math.dist(a, b) for a, b in zip(points, points[1:])),
                  waypoints_clear=False)
    for i, p in enumerate(points):
        if issue := examine(p, p, waypoint=i):
            return dict(result, **issue, distance_checks=len(samples))
    result["waypoints_clear"] = True
    for i, (a, b) in enumerate(zip(points, points[1:])):
        if issue := examine(a, b, segment=i):
            return dict(result, **issue, distance_checks=len(samples))
    return dict(result, status="clear", limiting_bound=limiting, distance_checks=len(samples))
