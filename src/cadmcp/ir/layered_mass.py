"""Plate volumes with paired face reliefs or an open rounded notch."""
from __future__ import annotations

from itertools import pairwise
from math import fsum, hypot, isclose, pi

from .prismatic_mass import _clipped_area
from .resolve import SIDE_AXIS, Box, ResolvedHole, ResolvedProfile, dist_to_outline


def rounded_notch_overtravel(profile: ResolvedProfile, pocket: dict, holes: list[ResolvedHole],
                             finishes: list[dict]) -> float | None:
    """Restore only the portion of a through cutter entirely outside the plate.

    One stock edge must cross both straight flanks between the two pairs of
    arcs. Hole and exterior chamfer removals are already counted separately.
    """
    cut = pocket["profile"]
    if (profile.shape != "rect" or profile.data["corner_radius"] or cut.shape != "rect"
            or pocket["face"] not in {"top", "bottom"} or not pocket["through"] or pocket["at"] is not None):
        return None
    radius = cut.data["corner_radius"]
    if radius <= 0 or len(finishes) > 1:
        return None
    corner = 0.
    if finishes:
        edge, = finishes
        if edge["type"] != "chamfer" or edge["edges"] != "outer_vertical":
            return None
        corner = edge["size"]
    left, right, bottom, top = profile.bbox2d
    x0, x1, y0, y1 = cut.bbox2d
    width = overrun = None
    for lo, hi, a, b in ((left, right, x0, x1), (bottom, top, y0, y1)):
        if hi-lo <= 2*corner or b-a <= 2*radius:
            return None
        if lo+corner < a and b < hi-corner:
            width = b-a
        elif lo-a >= radius and lo+radius <= b < hi:
            overrun = lo-a
        elif b-hi >= radius and lo < a <= hi-radius:
            overrun = b-hi
        else:
            return None
    if width is None or overrun is None:
        return None
    disks = []
    for hole in holes:
        if (hole.face not in {"top", "bottom"} or hole.at is not None or not hole.through
                or hole.csink or hole.slot or hole.drill_point_depth):
            return None
        r = max(hole.max_dia, hole.nominal)/2
        for instance in hole.instances:
            x, y = instance.uv
            if (min(x-left, right-x, y-bottom, top-y) <= r+corner
                    or hypot(max(x0-x, x-x1, 0.), max(y0-y, y-y1, 0.)) <= r
                    or any(hypot(x-u, y-v) <= r+s for u, v, s in disks)):
                return None
            disks.append((x, y, r))
    return (width*overrun - 2*(1-pi/4)*radius**2)*pocket["depth"]


def _simple_outline(points):
    """Reject crossings and ambiguous touching edges before using signed areas."""
    def turn(a, b, c):
        return (b[0]-a[0])*(c[1]-a[1]) - (b[1]-a[1])*(c[0]-a[0])

    edges = list(pairwise(points + points[:1]))
    for i, (a, b) in enumerate(edges):
        if a == b:
            return False
        for j in range(i-1):
            if j == 0 and i == len(edges)-1:
                continue
            c, d = edges[j]
            if any(max(a[k], b[k]) < min(c[k], d[k]) or max(c[k], d[k]) < min(a[k], b[k]) for k in (0, 1)):
                continue
            if turn(a, b, c)*turn(a, b, d) <= 0 and turn(c, d, a)*turn(c, d, b) <= 0:
                return False
    return True


def _milled_volume(profile, cuts):
    # In each cell the two faces lose the deepest applicable cut, once.
    x0, x1, y0, y1 = profile.bbox2d
    xs = sorted({x0, x1} | {x for bounds, _ in cuts for x in bounds[:2] if x0 < x < x1})
    ys = sorted({y0, y1} | {y for bounds, _ in cuts for y in bounds[2:] if y0 < y < y1})
    removed = []
    for left, right in pairwise(xs):
        for low, high in pairwise(ys):
            depth = max((d for (a, b, c, e), d in cuts if a <= left and right <= b and c <= low and high <= e),
                        default=0.)
            if depth:
                removed.append(2*depth*_clipped_area(profile.outline, (left, right), (low, high)))
    return fsum(removed)


def _vertical_span(profile, thickness, cuts, center, radius, face):
    x, y, z = center
    if dist_to_outline((x, y), profile.outline) < radius:
        return None
    depth = 0.
    for (a, b, c, d), relief in cuts:
        if a+radius <= x <= b-radius and c+radius <= y <= d-radius:
            depth = max(depth, relief)
        elif hypot(max(a-x, x-b, 0.), max(c-y, y-d, 0.)) < radius:
            return None  # a step crosses the bore
    if (face == "top" and z < thickness-depth) or (face == "bottom" and z > depth):
        return None
    return thickness-2*depth


def _side_clear(profile, thickness, cuts, center, radius, axis, bounds):
    # A full rectangular strip of stock must contain the whole side bore.
    area = _clipped_area(profile.outline, *bounds[:2])
    expected = 2*radius*(bounds[axis][1]-bounds[axis][0])
    if not isclose(area, expected, rel_tol=1e-12):
        return False
    u, z = center[1-axis], center[2]
    if min(z, thickness-z) < radius:
        return False
    for rect, depth in cuts:
        low, high = rect[2:] if axis == 0 else rect[:2]
        # A rectangular cut can overlap the bounding box yet clear the circle.
        if hypot(max(low-u, u-high, 0.), max(0., min(z, thickness-z)-depth)) < radius:
            return False
    return True


def symmetric_pocket_volume(profile: ResolvedProfile, box: Box, holes: list[ResolvedHole],
                            pockets: list[dict]) -> float | None:
    """Return net volume for paired rectangular reliefs and separated through holes.

    Only for plain extrusions without edge finishes, bosses or gear teeth.
    Return None on ambiguous clipping so the caller retains its prior estimate.
    """
    if profile.shape not in ("rect", "polygon") or profile.data.get("corner_radius"):
        return None
    thickness = box.zmax
    sides = {"top": [], "bottom": []}
    for pocket in pockets:
        cut, depth, face = pocket["profile"], pocket["depth"], pocket["face"]
        if (face not in sides or pocket["at"] is not None or cut.shape != "rect"
                or cut.data["corner_radius"] or not 0 < depth < thickness/2):
            return None
        sides[face].append((cut.bbox2d, depth))
    cuts = sides["top"]
    if not cuts or sorted(cuts) != sorted(sides["bottom"]):
        return None
    # Bound the cost of the rectangular subdivision and pairwise hole checks.
    if len(cuts) > 32 or len(profile.outline) > 256 or sum(len(h.instances) for h in holes) > 256:
        return None
    if profile.shape == "polygon" and not _simple_outline(profile.outline):
        return None
    extents = [(box.xmin, box.xmax), (box.ymin, box.ymax), (0., thickness)]
    removed = [_milled_volume(profile, cuts)]
    occupied = []
    for h in holes:
        if not h.through or h.csink or h.slot or h.drill_point_depth or h.drill <= 0:
            return None
        axis = SIDE_AXIS[h.face][0] if h.face in SIDE_AXIS else 2
        radius = h.max_dia/2
        for instance in h.instances:
            center = instance.xyz
            bounds = [(v-radius, v+radius) for v in center]
            bounds[axis] = extents[axis]
            if any(all(a < d and c < b for (a, b), (c, d) in zip(bounds, other)) for other in occupied):
                return None
            occupied.append(bounds)
            if axis == 2:
                if h.cbore:
                    return None
                span = _vertical_span(profile, thickness, cuts, center, radius, h.face)
                if span is None:
                    return None
            else:
                span = box.size[axis]
                if (h.at is not None or not isclose(span, h.depth, rel_tol=1e-12)
                        or not _side_clear(profile, thickness, cuts, center, radius, axis, bounds)):
                    return None
                if h.cbore:
                    diameter, depth = h.cbore
                    if not 0 < depth < span:
                        return None
                    removed.append(pi/4*(diameter**2-h.drill**2)*depth)
            removed.append(pi/4*h.drill**2*span)
    return profile.area*thickness-fsum(removed)
