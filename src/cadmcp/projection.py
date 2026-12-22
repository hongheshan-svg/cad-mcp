"""Orthographic plate outlines and visible annotation targets."""
from __future__ import annotations

import math
from dataclasses import dataclass
from itertools import product

from .ir.assembly_resolve import apply, invert_rigid


def _side(start, end, point):
    return ((end[0] - start[0]) * (point[1] - start[1])
            - (end[1] - start[1]) * (point[0] - start[0]))


def convex_hull(points):
    points = sorted({(round(x, 4), round(y, 4)) for x, y in points})
    if len(points) < 3:
        return points

    def half(sequence):
        result = []
        for point in sequence:
            while len(result) >= 2 and _side(*result[-2:], point) <= 0:
                result.pop()
            result.append(point)
        return result

    return half(points)[:-1] + half(reversed(points))[:-1]


@dataclass
class PlateProjection:
    instance: str
    bounds: list[float]
    inverse: list[list[float]]
    outline: list[tuple[float, float]]


def project_plates(leaves, horizontal, vertical):
    """Use local stock bounds so that rotated plates keep their actual silhouette."""
    projections = []
    for row in leaves:
        bounds = row.get("local_bounds_mm")
        if bounds is None:
            continue
        transform = row["transform"]
        corners = (apply(transform, corner) for corner in product(bounds[:2], bounds[2:4], bounds[4:]))
        outline = convex_hull(tuple(math.fsum(component * coord for component, coord in zip(axis, point, strict=True))
                                    for axis in (horizontal, vertical)) for point in corners)
        projections.append(PlateProjection(row["instance"], bounds, invert_rigid(transform), outline))
    return projections


def _depth(plate, point, horizontal, vertical):
    normal = (
        horizontal[1] * vertical[2] - horizontal[2] * vertical[1],
        horizontal[2] * vertical[0] - horizontal[0] * vertical[2],
        horizontal[0] * vertical[1] - horizontal[1] * vertical[0],
    )
    world = tuple(point[0] * h + point[1] * v for h, v in zip(horizontal, vertical, strict=True))
    xyz = apply(plate.inverse, world)
    direction = [math.fsum(x * y for x, y in zip(row[:3], normal, strict=True)) for row in plate.inverse[:3]]
    first, last = -math.inf, math.inf
    for index, (at, speed) in enumerate(zip(xyz, direction, strict=True)):
        lo, hi = plate.bounds[2 * index:2 * index + 2]
        if abs(speed) < 1e-8:
            if at < lo - .001 or at > hi + .001:
                return None
        else:
            entry, exit_ = sorted(((lo - at) / speed, (hi - at) / speed))
            first, last = max(first, entry), min(last, exit_)
    return last if first <= last + .001 else None


def outline_edges(outline):
    return zip(outline, outline[1:] + outline[:1], strict=True)


def _enters_outline(start, end, outline, tolerance):
    """Clip a leader to the open silhouette. A tangent does not obscure a component."""
    first, last = 0., 1.
    for a, b in outline_edges(outline):
        length = math.dist(a, b)
        at = _side(a, b, start) / length - tolerance
        rate = _side(a, b, end) / length - tolerance - at
        if abs(rate) < 1e-8:
            if at <= 0:
                return False
        elif rate > 0:
            first = max(first, -at / rate)
        else:
            last = min(last, -at / rate)
        if first >= last:
            return False
    return first < last


def visible_plate_anchor(plates, horizontal, vertical, tip, text, tolerance):
    hits = sorted(((z, plate) for plate in plates
                   if (z := _depth(plate, tip, horizontal, vertical)) is not None),
                  key=lambda item: item[0], reverse=True)
    if not hits or (len(hits) > 1 and hits[0][0] - hits[1][0] < .001):
        return None
    plate = hits[0][1]
    if not any(abs(_side(start, end, tip)) <= tolerance * math.dist(start, end)
               for start, end in outline_edges(plate.outline)):
        return None
    if any(_enters_outline(tip, text, item.outline, tolerance) for item in plates):
        return None
    return plate.instance
