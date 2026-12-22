"""Transverse rectangular machining cuts at a counterbore entrance or exit."""
from __future__ import annotations

import math

from .common import FACE_NORMAL
from .resolve import face_point

_EPS = 1e-7


def _disk_area(radius, bounds):
    """Area inside a disk and an axis-aligned rectangle, by signed quadrants."""
    def quadrant(x, y):
        u, v = min(abs(x), radius), min(abs(y), radius)
        flat = min(u, math.sqrt(max(0., radius**2 - v**2)))

        def integral(t):
            return (t * math.sqrt(max(0., radius**2 - t**2)) + radius**2 * math.asin(t / radius)) / 2

        return math.copysign(flat * v + integral(u) - integral(flat), x * y)

    (a, b), (c, d) = bounds
    return quadrant(b, d) - quadrant(a, d) - quadrant(b, c) + quadrant(a, c)


def _rim_fraction(radius, bounds):
    """Split the circle at each rectangle edge and classify each open arc."""
    (a, b), (c, d) = bounds
    angles = {0., math.tau}
    for edge in (a, b):
        if abs(edge) <= radius:
            angle = math.acos(edge / radius)
            angles.update((angle, math.tau - angle))
    for edge in (c, d):
        if abs(edge) <= radius:
            angle = math.asin(edge / radius)
            angles.update((angle % math.tau, math.pi - angle))
    ordered = sorted(angles)
    arcs = []
    for lo, hi in zip(ordered, ordered[1:]):
        mid = (lo + hi) / 2
        if a <= radius * math.cos(mid) <= b and c <= radius * math.sin(mid) <= d:
            arcs.append(hi - lo)
    return math.fsum(arcs) / math.tau


def _channel_span(part, pocket, inst):
    """Return the axial interval and nearest/farthest projected radii about the hole."""
    face = pocket["face"]
    profile = pocket["profile"]
    direction = FACE_NORMAL[face]
    if (profile.shape != "rect" or profile.data.get("corner_radius")
            or any(a*b for a, b in zip(direction, inst.normal, strict=True))):
        return None
    u0, u1, v0, v1 = profile.bbox2d
    start = face_point(face, (u0, v0), part.bbox, pocket["at"])
    far = face_point(face, (u1, v1), part.bbox, pocket["at"])
    end = [x - n*pocket["depth"] for x, n in zip(far, direction, strict=True)]
    nearest, farthest, margins, bounds = [], [], [], []
    for a, b, x, n in zip(start, end, inst.xyz, inst.normal, strict=True):
        if n:
            lo, hi = sorted(((x-a)*n, (x-b)*n))
        else:
            left, right = min(a, b)-x, max(a, b)-x
            bounds.append((left, right))
            nearest.append(max(0., left, -right))
            farthest.append(max(abs(left), abs(right)))
            margins.append(min(-left, right))
    return lo, hi, math.hypot(*nearest), math.hypot(*farthest), min(margins), bounds


def side_channel_exit(part, pocket, inst, depth, radius):
    """A transverse rectangular channel can remove the entire exit rim."""
    span = _channel_span(part, pocket, inst)
    if span:
        lo, hi, _, _, margin, _ = span
        if margin >= radius-_EPS and 0 < lo < depth <= hi+_EPS:
            return lo
    return depth


def counterbore_channels(part):
    """Report each cut separately. Do not infer clamping capacity from a nominal depth."""
    for hole in part.holes:
        if not hole.cbore:
            continue
        diameter, depth = hole.cbore
        for inst in hole.instances:
            for pocket in part.pockets:
                span = _channel_span(part, pocket, inst)
                if not span:
                    continue
                lo, hi, nearest, farthest, margin, bounds = span
                if hi <= _EPS or nearest >= diameter/2-_EPS or farthest <= hole.drill/2+_EPS:
                    continue
                reaches_seat = lo <= depth+_EPS and hi >= depth-_EPS
                opens_rim = lo <= _EPS and farthest > diameter/2+_EPS
                if not (opens_rim or reaches_seat):
                    continue
                full = margin >= diameter/2-_EPS
                levels = []
                if opens_rim and hi < depth-_EPS:
                    levels.append(depth-hi)
                if not opens_rim or not full:
                    levels.append(depth)
                outer, inner = diameter / 2, hole.drill / 2
                area = math.pi * (outer**2 - inner**2)
                # A cut ending exactly at the seating plane leaves its floor
                # but still requires review. Only count material cut below it.
                removed = 0.
                if reaches_seat and lo <= depth < hi:
                    overlap = _disk_area(outer, bounds) - _disk_area(inner, bounds)
                    removed = min(area, max(0., overlap))
                yield dict(group=hole.name, instance=inst.index, pocket=pocket["name"],
                           face=hole.face, diameter_mm=diameter, depth_mm=depth, at=hole.at,
                           opens_rim=opens_rim, full=full, reaches_seat=reaches_seat,
                           mouth_drop_mm=hi if opens_rim else 0.,
                           rim_fraction=_rim_fraction(outer, bounds) if opens_rim else 0.,
                           nominal_annulus_mm2=area, seat_removed_mm2=removed,
                           wall_levels_mm=levels)
