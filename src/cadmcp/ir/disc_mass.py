"""Finish volumes on round plates with isolated milled pockets and axial bores."""
import math

from .profile_clearance import rounded_geometry, segment_distance
from .resolve import point_in_polygon

EPS = 1e-7


def stepped_rim_volume(profile, height, holes, finishes):
    """Five 45° rims of a counterbored disc. Leave intersecting cuts unestimated."""
    if len(finishes) != 1 or not holes:
        return None
    finish, = finishes
    pts = finish.get("edge_points", [])
    if finish["type"] != "chamfer" or finish.get("arc_count") != 5 or len(pts) != 5:
        return None
    c = finish["size"]
    center, outer = profile.data["center"], profile.data["diameter"]/2
    seats, other = [], []
    for h in holes:
        if (h.type != "counterbore" or not h.through or h.at is not None or h.intermediate_recesses
                or h.face not in ("top", "bottom") or not h.cbore):
            return None
        for inst in h.instances:
            xy = inst.xyz[:2]
            if math.dist(xy, center) < EPS:
                seats.append(h)
            else:
                other.append((xy, h.max_dia/2, h))
    if len(seats) != 1:
        return None
    seat, = seats
    pilot, recess, depth = seat.drill/2, seat.cbore[0]/2, seat.cbore[1]
    if min(depth-c, height-depth-2*c, recess-pilot-c, outer-recess-2*c) <= EPS:
        return None
    for i, (xy, radius, hole) in enumerate(other):
        dist = math.dist(xy, center)
        if (dist+radius+c >= outer-EPS or dist <= recess+radius+EPS
                or any(math.dist(xy, a) <= radius+r+EPS for a, r, _ in other[:i])):
            return None
        # The mouth chamfer enlarges only the last c mm on the recess side.
        at_mouth = radius if hole.face == seat.face or hole.cbore[1]+c >= height-EPS else hole.drill/2
        if dist <= recess+c+at_mouth+EPS:
            return None
    entry, end = (height, 0.) if seat.face == "top" else (0., height)
    floor = height-depth if seat.face == "top" else depth
    expected = [(outer, 0.), (outer, height), (recess, entry), (pilot, end), (pilot, floor)]
    radii = [(math.dist((x, y), center), z) for x, y, z in pts]
    if not all(sum(math.dist(a, b) < EPS for b in radii) == 1 for a in expected):
        return None
    return math.pi*c*c*(2*(outer-c/3) + 2*(pilot+c/3) + recess+c/3)


def _edges(points):
    return list(zip(points, points[1:] + points[:1], strict=True))


def _convex(points):
    # Every other vertex must be strictly on the same side of each edge.
    signs = {(b[0]-a[0])*(c[1]-a[1]) - (b[1]-a[1])*(c[0]-a[0])
             for a, b in _edges(points) for c in points if c != a and c != b}
    return bool(signs) and (min(signs) > EPS or max(signs) < -EPS)


def _separate(points, other):
    return (not point_in_polygon(points[0], other) and not point_in_polygon(other[0], points)
            and all(segment_distance(a, b, c, d) > EPS for a, b in _edges(points) for c, d in _edges(other)))


def disc_finish_delta(profile, thickness, pockets, holes, finishes):
    """Signed material change relative to sharp pockets, holes and stock.

    Reject incomplete selections, non-convex outlines and overlapping footprints.
    For a 45 degree break integrate annular strips up to the selected size:
    the inner radius grows on a bore and the outer radius shrinks on the stock.
    """
    if profile.shape != "circle" or not pockets or not finishes:
        return None
    center = profile.data["center"]
    radius = profile.data["diameter"]/2
    outlines = []
    for pocket in pockets:
        if (pocket["face"] not in ("top", "bottom") or pocket["profile"].shape != "polygon"
                or pocket["at"] is not None or not 0 < pocket["depth"] <= thickness):
            return None
        points = pocket["profile"].outline
        if not _convex(points) or any(not _separate(points, other) for other in outlines):
            return None
        outlines.append(points)

    # Only the complete, plain central bore can carry the inner edge breaks.
    circles = []
    bore = None
    for h in holes:
        if h.face not in ("top", "bottom") or h.at is not None or h.slot:
            return None
        for inst in h.instances:
            point = inst.xyz[:2]
            if math.dist(point, center) <= EPS and h.type == "simple" and h.through:
                if bore is not None:
                    return None
                bore = h.drill/2
            else:
                circles.append((point, h.max_dia/2))

    corners = [[] for _ in pockets]
    breaks = {"outer": [0., 0.], "inner": [0., 0.]}
    for finish in finishes:
        if finish["edges"] != "points":
            return None
        size = finish["size"]
        points = finish["edge_points"]
        if finish["type"] == "fillet" and not finish.get("arc_count"):
            for x, y, z in points:
                matches = []
                for i, pocket in enumerate(pockets):
                    mid = pocket["depth"]/2
                    if pocket["face"] == "top":
                        mid = thickness-mid
                    if abs(z-mid) <= EPS and any(math.dist((x, y), v) <= EPS for v in outlines[i]):
                        matches.append(i)
                if len(matches) != 1:
                    return None
                idx = matches[0]
                corners[idx].append(dict(finish, edge_points=[(x, y, pockets[idx]["depth"]/2)]))
        elif finish["type"] == "chamfer" and finish.get("arc_count") == len(points):
            for x, y, z in points:
                side = int(z > thickness/2)
                r = math.dist((x, y), center)
                if abs(z-side*thickness) > EPS:
                    return None
                if abs(r-radius) <= EPS:
                    edge = "outer"
                elif bore and abs(r-bore) <= EPS:
                    edge = "inner"
                else:
                    return None
                if breaks[edge][side]:
                    return None
                breaks[edge][side] = size
        else:
            return None

    if any(sum(pair) >= thickness-EPS for pair in breaks.values()):
        return None
    limit = radius-max(breaks["outer"])
    if bore is not None:
        circles.append((center, bore+max(breaks["inner"])))
    for i, (point, r) in enumerate(circles):
        if (math.dist(point, center)+r >= limit-EPS
                or any(math.dist(point, q) <= r+s+EPS for q, s in circles[:i])):
            return None
        for polygon in outlines:
            if (point_in_polygon(point, polygon)
                    or any(segment_distance(point, point, a, b) <= r+EPS for a, b in _edges(polygon))):
                return None

    delta = 0.
    for pocket, polygon, local in zip(pockets, outlines, corners, strict=True):
        if any(math.dist(v, center) >= limit-EPS for v in polygon):
            return None
        if local:
            rounded = rounded_geometry(pocket["profile"], pocket["depth"], local)
            if rounded is None:
                return None
            # A convex pocket's corner rounds reduce the removed area.
            delta -= rounded[2]*pocket["depth"]
    delta -= math.pi*sum(c*c*(radius-c/3) for c in breaks["outer"])
    if bore:
        delta -= math.pi*sum(c*c*(bore+c/3) for c in breaks["inner"])
    return delta
