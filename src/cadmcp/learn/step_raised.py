"""Recover an end pad only when every planar boundary matches the proposed cuts."""
from collections import defaultdict
import math

from ..ir.raised_plate import raised_geometry
from ..ir.profile_clearance import segment_distance
from .step_shoulders import _vector

_EPS = 1e-5


def end_pad(rows, faces, caps, holes):
    from .step_plate import _cap, _polygon

    low, ledge, high = sorted(caps)
    openings = {z: [] for z in caps}
    groups = defaultdict(list)
    for hole in holes:
        for z, key, size in ((low, "entries_mm", "seat_diameter_mm"), (ledge, "exits_mm", "bore_diameter_mm")):
            point, = hole[key]
            center = tuple(point[i] for i in rows.axes)
            if abs(center[2]-z) > _EPS:
                raise ValueError("hole does not span base to shoulder")
            openings[z].append((center, hole[size]))
        dims = hole["bore_diameter_mm"], hole["seat_diameter_mm"], hole["observed_depths_mm"][0]
        groups[("bottom", *(round(d, 6) for d in dims))].append(tuple(round(x, 6) for x in center[:2]))
    base, shoulder, roof = [_cap(rows, caps[z], z, openings[z]) for z in (low, ledge, high)]
    outside, inside = set(base)-set(shoulder), set(shoulder)-set(base)
    if (len(outside) != 2 or len(inside) != 2 or len(roof) != 4 or not 6 <= len(base) <= 128
            or len(set(base)) != len(base) or len(shoulder) != len(base)):
        raise ValueError("expected one narrow rectangular end pad")
    a, b = sorted(outside)
    axis = int(a[0] != b[0])
    across = 1-axis
    near = min(inside)[axis]
    if (a[axis] != b[axis] or near == a[axis] or
            {(p[axis], p[across]) for p in inside} != {(near, a[across]), (near, b[across])}):
        raise ValueError("end pad is not aligned with arm")
    if len(faces) > len(base)+7:
        raise ValueError("too many end pad faces")
    actual = []
    for face in faces:
        *bounds, surface = rows[face][1]
        if face in caps.values():
            z, = [z for z in caps if caps[z] == face]
            loop = [(*p, z) for p in {low: base, ledge: shoulder, high: roof}[z]]
        else:
            bound, = bounds
            loop = _polygon(rows, rows[rows[bound][1][0]][1])
        if len(loop) > 128:
            raise ValueError("complex pad boundary")
        origin, normal, _ = rows[rows[surface][1][0]][1]
        n = _vector(rows, normal, b"DIRECTION")
        o = _vector(rows, origin, b"CARTESIAN_POINT")
        if abs(math.hypot(*n)-1) > 1e-7 or any(
                abs(sum((x-y)*v for x, y, v in zip(p, o, n))) > _EPS for p in loop):
            raise ValueError("inconsistent end pad plane")
        actual.append([(x, y, z-low) for x, y, z in loop])

    sign = 1 if a[axis] > near else -1
    far = round(sign*max(sign*p[axis] for loop in actual for p in loop), 6)
    lower = (far-a[axis])*sign
    levels = [p[axis]*sign for p in roof]
    start, end = min(levels), max(levels)
    upper, root = sign*far-end, start-sign*near
    if min(lower, upper, root) < -_EPS:
        raise ValueError("invalid end pad setback")

    def uv(u, v):
        return (u, v) if axis else (v, u)

    points = [uv(p[across], far) if p in outside else p for p in base]
    segments = list(zip(points, points[1:]+points[:1]))
    for i, (u, v) in enumerate(segments):
        for x, y in segments[i+2:]:
            if u != y and segment_distance(u, v, x, y) < _EPS:
                raise ValueError("intersecting end pad outline")
    if sum(u[0]*v[1]-v[0]*u[1] for u, v in segments) < 0:
        points.reverse()
    i = points.index(min(points))
    points = points[i:]+points[:i]
    mid = (a[across]+b[across])/2
    w, h = uv(b[across]-a[across], abs(near-far))
    profile = dict(shape="rect", width=w, height=h, center=uv(mid, (near+far)/2))
    height = round(high-ledge, 6)
    features = [dict(feature="boss", name="EndPad", face="top", profile=profile, height="PadHeight")]
    cuts = defaultdict(list)
    for size, location, z in ((lower, far, 0.), (upper, far, high-low), (root, near, high-low)):
        if size > _EPS:
            cuts[round(size, 6)].append((*uv(mid, location), "Thickness+PadHeight" if z else 0.))
    for i, (size, pts) in enumerate(sorted(cuts.items()), 1):
        features.append(dict(feature="chamfer", name=f"EndBreak{i}", size=size, edges="points", points=pts))
    return points, low, ledge, groups, dict(height=height, features=features, faces=actual)


def verify_pad(part, actual):
    geometry = raised_geometry(part.profile, part.thickness, part.bosses, part.holes, part.finishes)
    if geometry is None:
        raise ValueError("unsupported raised arm geometry")
    verify_planes(geometry[0], actual)


def verify_planes(expected, actual):
    remaining = list(actual)
    for loop in expected:
        matches = [i for i, poly in enumerate(remaining) if len(loop) == len(poly)
                   and any(all(math.dist(p, poly[(offset+j*step) % len(poly)]) < _EPS
                               for j, p in enumerate(loop))
                           for offset in range(len(poly)) for step in (-1, 1))]
        if len(matches) != 1:
            raise ValueError("end pad perimeter mismatch")
        remaining.pop(matches[0])
    if remaining:
        raise ValueError("unmodelled end pad faces")


def arm_stock(rows, top, floor, sides, bevels, low, level, planes):
    from ..ir.end_step import perimeter
    from .step_plate import _polygon

    if len(bevels) != 4 or len(floor) != 4:
        raise ValueError("expected four longitudinal arm bevels")
    l, r = sorted(sides)
    head = perimeter(top)
    root = max(y for _, y in head)
    end = max(y for _, y in floor)
    size = round(min(x for x, _ in floor)-l, 6)
    for normal, origin, loop in bevels:
        poly = _polygon(rows, loop)
        if len(poly) != 4 or abs(math.hypot(*normal)-1) > 1e-7 or any(
                abs(sum((x-y)*v for x, y, v in zip(p, origin, normal))) > _EPS for p in poly):
            raise ValueError("misaligned arm bevel")
        planes.append(poly)
    i, = [j for j, p in enumerate(head) if p[1] == root and head[j-1][1] == root]
    points = head[i:]+head[:i]+[(r, root), (r, end), (l, end), (l, root)]
    mid = (root+end)/2
    cut = dict(feature="pocket", name="ArmStep", face="top", depth="Thickness-ArmHeight",
               profile=dict(shape="rect", width=r-l, height=end-root, center=((l+r)/2, mid)))
    finish = dict(feature="chamfer", name="ArmBreak", edges="points", size=size,
                  points=[(x, mid, z) for x in (l, r) for z in (0., "ArmHeight")])
    return points, dict(arm=round(level-low, 6), left=l, cut=cut, finish=finish,
                        faces=[[(x, y, z-low) for x, y, z in loop] for loop in planes])
