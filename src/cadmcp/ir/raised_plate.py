"""Boundary of a polygonal plate with a rectangular raised end on its narrow arm."""
from __future__ import annotations

import math


def raised_geometry(profile, t, bosses, holes, finishes):
    """Return planar loops and cut volume only for proven, disjoint geometry."""
    from .resolve import dist_to_outline

    if len(bosses) != 1 or profile.shape != "polygon":
        return None
    boss, = bosses
    pad = boss["profile"]
    h = boss["height"]
    if pad.shape != "rect" or pad.data["corner_radius"] or boss["z0"] != t or min(t, h) <= 0:
        return None
    pts = list(profile.outline)
    corners = [tuple(p) for p in pad.outline]
    if len(corners) != 4 or len(pts) < 6 or len(pts) > 256:
        return None

    def on_corner(point):
        return any(math.dist(point, c) < 1e-7 for c in corners)

    ends = [i for i, p in enumerate(pts) if on_corner(p) and on_corner(pts[i-1])]
    if len(ends) != 1:
        return None
    i, = ends
    start = (i-1) % len(pts)
    pts = pts[start:]+pts[:start]
    a, b = pts[:2]
    axis = int(a[0] != b[0])
    far = a[axis]
    near = 2*pad.data["center"][axis]-far
    sign = 1 if far > near else -1
    if (b[axis] != far or far == near or pts[-1][1-axis] != a[1-axis]
            or pts[2][1-axis] != b[1-axis] or any((near-p[axis])*sign <= 0 for p in pts[2:])):
        return None
    length, width = abs(far-near), math.dist(a, b)
    top = t+h
    midpoint = (a[1-axis]+b[1-axis])/2

    def point(across, along, z):
        return (across, along, z) if axis else (along, across, z)

    locations = [point(midpoint, along, z) for along, z in ((far, 0), (far, top), (near, top))]
    sizes = [0., 0., 0.]
    for finish in finishes:
        if finish["type"] != "chamfer" or finish["edges"] != "points" or finish.get("arc_count"):
            return None
        for p in finish["edge_points"]:
            hits = [k for k, loc in enumerate(locations) if math.dist(p, loc) < 1e-7]
            if len(hits) != 1 or sizes[hits[0]]:
                return None
            sizes[hits[0]] = finish["size"]
    lower, upper, root = sizes
    if lower >= min(length, t) or max(root, upper) >= h or root+upper >= length:
        return None
    for hole in holes:
        if (hole.face != "bottom" or not hole.through or not hole.cbore or hole.at is not None
                or hole.cbore[1] >= t or any(
                    (near-inst.uv[axis])*sign <= hole.max_dia/2 or
                    dist_to_outline(inst.uv, pts) <= hole.max_dia/2 for inst in hole.instances)):
            return None

    # Walk the exposed end section from the lower edge to the shoulder.
    path = [(far-sign*lower, 0.)]
    if lower:
        path.append((far, lower))
    path.append((far, top-upper))
    if upper:
        path.append((far-sign*upper, top))
    path.append((near+sign*root, top))
    if root:
        path.append((near, top-root))
    path.append((near, t))
    rails = [[point(p[1-axis], y, z) for y, z in path] for p in (a, b)]
    faces = [[rails[0][k], rails[1][k], rails[1][k+1], rails[0][k+1]] for k in range(len(path)-1)]
    for rail, p in zip(rails, (pts[-1], pts[2])):
        faces.append([(*p, 0.), *rail, (*p, t)])
    for k, z in ((0, 0.), (-1, t)):
        faces.append([rails[0][k], rails[1][k], *((*p, z) for p in pts[2:])])
    for p, q in zip(pts[2:], pts[3:]):
        faces.append([(*p, 0.), (*q, 0.), (*q, t), (*p, t)])
    return faces, width*sum(c*c for c in sizes)/2
