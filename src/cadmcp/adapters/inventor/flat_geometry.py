"""Compare developed rectangular geometry across Inventor, IDW and DXF coordinate frames."""
from __future__ import annotations

import math
from dataclasses import dataclass

from ...errors import NATIVE_ERROR, CadError


Point = tuple[float, float]
Bounds = tuple[Point, Point]  # (xmin, xmax), (ymin, ymax)
Hole = tuple[float, float, float]
Bend = tuple[str, Point, Point]
_QUARTER_TURNS = ((1, 0), (0, 1), (-1, 0), (0, -1))


@dataclass(frozen=True)
class DevelopedBlank:
    bounds: Bounds
    holes: tuple[Hole, ...] = ()
    bends: tuple[Bend, ...] = ()

    @property
    def size(self) -> Point:
        (xmin, xmax), (ymin, ymax) = self.bounds
        return xmax - xmin, ymax - ymin

    @property
    def center(self) -> Point:
        (xmin, xmax), (ymin, ymax) = self.bounds
        return (xmin + xmax) / 2, (ymin + ymax) / 2

    def aligned_to(self, target: DevelopedBlank, tolerance: float, *, rotate: bool = True) -> DevelopedBlank | None:
        """Return measured geometry in the target frame, allowing translation and proper quarter-turns."""
        if len(self.holes) != len(target.holes) or len(self.bends) != len(target.bends):
            return None
        sx, sy = self.center
        tx, ty = target.center
        width, height = self.size
        for cos, sin in (_QUARTER_TURNS if rotate else _QUARTER_TURNS[:1]):
            w, h = (height, width) if sin else (width, height)
            if math.dist((w, h), target.size) > tolerance:
                continue

            def project(point):
                x, y = point[0] - sx, point[1] - sy
                return tx + cos * x - sin * y, ty + sin * x + cos * y

            holes = [(*project(row), row[2]) for row in self.holes]
            bends = [(direction, *sorted((project(a), project(b)))) for direction, a, b in self.bends]
            ordered_holes = _in_target_order(holes, target.holes, lambda a, b: math.dist(a, b), tolerance)
            ordered_bends = _in_target_order(bends, target.bends, bend_distance, tolerance)
            if ordered_holes is not None and ordered_bends is not None:
                return DevelopedBlank(((tx - w / 2, tx + w / 2), (ty - h / 2, ty + h / 2)),
                                      ordered_holes, ordered_bends)
        return None

    def report(self):
        return {
            "bounds_mm": [list(pair) for pair in self.bounds],
            "holes": [{"center_mm": [x, y], "diameter_mm": diameter} for x, y, diameter in self.holes],
            "bends": [{"direction": direction, "ends_mm": [list(a), list(b)]} for direction, a, b in self.bends],
        }


def bend_distance(a, b):
    if a[0] != b[0]:
        return math.inf
    return min(max(math.dist(a[1], b[1]), math.dist(a[2], b[2])),
               max(math.dist(a[1], b[2]), math.dist(a[2], b[1])))


def _in_target_order(items, targets, distance, tolerance):
    ordered = []
    for target in targets:
        index = min(range(len(items)), key=lambda i: distance(items[i], target))
        if not distance(items[index], target) <= tolerance:
            return None
        ordered.append(items.pop(index))
    return tuple(ordered)


def rectangle_bounds(segments: list[tuple[Point, Point]], tolerance: float) -> Bounds:
    """Read a single rectangular perimeter, permitting extra collinear vertices on its edges."""
    points = [point for segment in segments for point in segment]
    if len(segments) < 4 or not all(math.isfinite(v) for point in points for v in point):
        raise CadError(NATIVE_ERROR, "Developed outline must be a finite closed rectangle")
    xmin, xmax = min(p[0] for p in points), max(p[0] for p in points)
    ymin, ymax = min(p[1] for p in points), max(p[1] for p in points)
    bounds = ((xmin, xmax), (ymin, ymax))
    spans = {(axis, side): [] for axis in (0, 1) for side in (0, 1)}
    for a, b in segments:
        candidates = [(axis, side) for axis, limits in enumerate(bounds) for side, bound in enumerate(limits)
                      if abs(a[axis] - bound) <= tolerance and abs(b[axis] - bound) <= tolerance]
        if len(candidates) != 1:
            raise CadError(NATIVE_ERROR, "Developed outline contains an edge away from its rectangular perimeter")
        axis, side = candidates[0]
        spans[axis, side].append(tuple(sorted((a[1 - axis], b[1 - axis]))))
    for (axis, _), lengths in spans.items():
        start, end = bounds[1 - axis]
        for lo, hi in sorted(lengths):
            if abs(lo - start) > tolerance or hi - lo <= tolerance:
                raise CadError(NATIVE_ERROR, "Developed outline has a gap, duplicate or degenerate edge")
            start = hi
        if abs(start - end) > tolerance:
            raise CadError(NATIVE_ERROR, "Developed outline is missing part of a rectangular side")
    return bounds
