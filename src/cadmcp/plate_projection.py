"""Project verified planar plate faces, clipping each edge against nearer faces."""
import math

from .ir.resolve import point_in_polygon


class _ChannelFaces(list):
    """Faceted round walls occlude geometry without drawing their tessellation seams."""

    def __init__(self):
        super().__init__()
        self.seams = set()


def _channel_faces(part):
    from .ir.end_channel import channel_sections
    from .ir.profile_clearance import rounded_geometry
    from .rules import _finished_root_radius

    pocket, = part.pockets
    t = part.thickness
    if not channel_sections(part.profile, t, pocket, part.holes, part.finishes):
        return None
    r = _finished_root_radius(part, pocket, symmetric=True)
    if not r or sum(len(f["edge_points"]) for f in part.finishes if f["type"] == "fillet") != 2:
        return None
    outer = [f for f in part.finishes if f["type"] == "chamfer"]
    geometry = rounded_geometry(part.profile, t, outer)
    if not geometry:
        return None
    segments, _, _ = geometry
    floor = t-pocket["depth"]
    faces = _ChannelFaces()
    faces.append([(*a, 0.) for a, _ in segments])
    top = []
    for a, b in segments:
        top.append((*a, t))
        wall = [(*a, 0.), (*a, t)]
        for j in (0, 1):
            if abs(a[j]-b[j]) > 1e-7:
                continue
            ends = [pt for pt in pocket["profile"].outline if abs(pt[j]-a[j]) < 1e-7]
            if len(ends) != 2:
                continue
            start, end = sorted(ends, key=lambda pt: math.dist(a, pt))
            depth = next(pt[j] for pt in pocket["profile"].outline if abs(pt[j]-a[j]) > 1e-7)
            sign = 1 if a[j] > depth else -1
            across = 1 if end[1-j] > start[1-j] else -1
            path = [start]
            for corner, side in ((start, across), (end, -across)):
                arc = []
                for k in range(25):
                    u = k*math.pi/48
                    x = depth + sign*r*(1-math.sin(u))
                    y = corner[1-j] + side*r*(1-math.cos(u))
                    arc.append((x, y) if j == 0 else (y, x))
                path.extend(arc if corner == start else reversed(arc))
            path.append(end)
            top.extend((*pt, t) for pt in path)
            faces.append([(*pt, floor) for pt in path])
            for p, q in zip(path, path[1:]):
                faces.append([(*p, floor), (*p, t), (*q, t), (*q, floor)])
            faces.seams.update(((*p, floor), (*p, t)) for p in path[1:-1])
            wall.extend([(*start, t), (*start, floor), (*end, floor), (*end, t)])
        faces.append([*wall, (*b, t), (*b, 0.)])
    faces.append(top)
    return faces if faces.seams else None


def plate_faces(part):
    """Only replace the stock approximation for fully described exterior loops."""
    if not part or part.base_type != "extrude" or not part.profile:
        return None
    if (not part.gear and not part.bosses and len(part.pockets) == 1 and part.profile.shape == "rect"
            and part.finishes and all(not h.slot and not h.csink for h in part.holes)):
        return _channel_faces(part)
    if (part.gear or any(not h.through or h.slot or h.csink or h.type not in ("simple", "counterbore")
                         for h in part.holes)):
        return None
    if part.profile.shape == "polygon":
        if part.bosses and not part.pockets:
            from .ir.raised_plate import raised_geometry

            result = raised_geometry(part.profile, part.thickness, part.bosses, part.holes, part.finishes)
            return result[0] if result else None
        if len(part.pockets) == 1 and not part.bosses:
            from .ir.arm_plate import arm_geometry
            from .ir.end_step import resolved_step

            try:
                if part.finishes:
                    return arm_geometry(part.profile, part.thickness, part.pockets, part.holes, part.finishes)[0]
                return resolved_step(part)[0]
            except ValueError:
                return None
    if (part.profile.shape == "rect" and not part.profile.data["corner_radius"] and not part.bosses
            and not part.pockets and len(part.finishes) == 1):
        from .ir.box_chamfers import box_chamfers, edge_keys

        f, = part.finishes
        if (f["type"] == "chamfer" and f["edges"] == "points" and not f.get("arc_count")
                and len(f["edge_points"]) >= 11):
            b = part.bbox
            limits = [(b.xmin, b.xmax), (b.ymin, b.ymax), (b.zmin, b.zmax)]
            try:
                faces, _ = box_chamfers(limits, edge_keys(limits, f["edge_points"]), f["size"])
                return list(faces.values())
            except ValueError:
                return None
    return None


def _plane(points):
    """Solve projected depth = a*x + b*y + c. Edge-on faces do not occlude."""
    x, y, z = points[0]
    for p, q in zip(points[1:], points[2:]):
        dx, dy, dz = p[0]-x, p[1]-y, p[2]-z
        u, v, w = q[0]-x, q[1]-y, q[2]-z
        det = dx*v-dy*u
        if abs(det) > 1e-9:
            a, b = (dz*v-dy*w)/det, (dx*w-dz*u)/det
            return a, b, z-a*x-b*y
    return None


def clip_convex(a, b, poly):
    """线段 ab 裁剪到凸多边形 poly 内（Cyrus–Beck），无交返回 None。"""
    n = len(poly)
    area = sum(poly[i][0] * poly[(i + 1) % n][1] - poly[(i + 1) % n][0] * poly[i][1] for i in range(n))
    sg = 1.0 if area > 0 else -1.0
    t0, t1 = 0.0, 1.0
    dx, dy = b[0] - a[0], b[1] - a[1]
    for i in range(n):
        p, q = poly[i], poly[(i + 1) % n]
        nx, ny = -(q[1] - p[1]) * sg, (q[0] - p[0]) * sg  # 内法向
        num = nx * (a[0] - p[0]) + ny * (a[1] - p[1])
        den = nx * dx + ny * dy
        if abs(den) < 1e-12:
            if num < -1e-9:
                return None
            continue
        t = -num / den
        if den > 0:
            t0 = max(t0, t)
        else:
            t1 = min(t1, t)
        if t0 > t1 - 1e-9:
            return None
    return (a[0] + t0 * dx, a[1] + t0 * dy), (a[0] + t1 * dx, a[1] + t1 * dy)


def _counterbore_edges(center, axis, rim, drill, depth):
    """Project each shoulder edge along the isometric ray onto the open mouth.

    The mouth plane has the same projection as the visible shoulder. Using
    that plane avoids hiding the inner edges behind the unperforated stock
    face while nearer steps and other faces still occlude them.
    """
    u, v = (axis+1)%3, (axis+2)%3
    view = (-1, -1, 1)
    mouth = [(pt[u], pt[v]) for pt in rim]

    def lift(point):
        xyz = center.copy()
        xyz[u], xyz[v] = point
        return tuple(xyz)

    for radius in (math.dist(center, rim[0]), drill/2):
        circle = [(center[u]+view[u]*depth+radius*math.cos(j*math.pi/18),
                   center[v]+view[v]*depth+radius*math.sin(j*math.pi/18)) for j in range(36)]
        for a, b in zip(circle, circle[1:]+circle[:1]):
            if clipped := clip_convex(a, b, mouth):
                yield lift(clipped[0]), lift(clipped[1])


def _rim_edges(part):
    """Visible opening on the -X, -Y or +Z side of the isometric plate."""
    for hole in part.holes:
        for inst in hole.instances:
            axis = next(i for i, n in enumerate(inst.normal) if n)
            entry = inst.normal[axis] == (-1, -1, 1)[axis]
            if not (entry or hole.through):
                continue
            center = list(inst.xyz)
            if not entry:
                center[axis] -= inst.normal[axis]*hole.depth
            radius = (hole.max_dia if entry else hole.drill)/2
            ring = []
            for j in range(36):
                p = center.copy()
                p[(axis+1)%3] += radius*math.cos(j*math.pi/18)
                p[(axis+2)%3] += radius*math.sin(j*math.pi/18)
                ring.append(tuple(p))
            yield from zip(ring, ring[1:]+ring[:1])
            if entry and hole.cbore:
                yield from _counterbore_edges(center, axis, ring, hole.drill, hole.cbore[1])


def visible_edges(faces, project, direction, *, iso_part=None):
    """Split at projected face boundaries. Depth order cannot swap inside a solid face."""
    def transform(p):
        return (*project(p), sum(x*n for x, n in zip(p, direction)))

    planes, edges = [], set()
    for loop in faces:
        pts = [transform(p) for p in loop]
        if equation := _plane(pts):
            planes.append(([p[:2] for p in pts], equation))
        for a, b in zip(pts, pts[1:]+pts[:1]):
            if math.dist(a[:2], b[:2]) > 1e-7:
                edges.add(tuple(sorted((a, b))))
    # Use the same ordering in all projections for reproducible SVG paths.
    edges = sorted(edges)
    seams = {tuple(sorted((transform(p), transform(q)))) for p, q in getattr(faces, "seams", ())}
    candidates = [edge for edge in edges if edge not in seams]
    if iso_part is not None:
        candidates.extend((transform(a), transform(b)) for a, b in _rim_edges(iso_part))
    emitted = set()
    for a, b in candidates:
        dx, dy, dz = (y-x for x, y in zip(a, b))
        cuts = {0., 1.}
        for p, q in edges:
            u, v = q[0]-p[0], q[1]-p[1]
            det = dx*v-dy*u
            if abs(det) < 1e-9:
                continue
            x, y = p[0]-a[0], p[1]-a[1]
            t, s = (x*v-y*u)/det, (x*dy-y*dx)/det
            if 0 < t < 1 and -1e-7 <= s <= 1+1e-7:
                cuts.add(t)
        ordered = sorted(cuts)
        for lo, hi in zip(ordered, ordered[1:]):
            if hi-lo < 1e-7:
                continue
            t = (lo+hi)/2
            x, y, depth = a[0]+dx*t, a[1]+dy*t, a[2]+dz*t
            if any(k*x+m*y+c > depth+1e-6 and point_in_polygon((x, y), poly)
                   for poly, (k, m, c) in planes):
                continue
            segment = tuple((round(a[0]+dx*s, 7), round(a[1]+dy*s, 7)) for s in (lo, hi))
            if segment not in emitted:
                emitted.add(segment)
                yield segment
