"""Outer planes of a convex prism with one full-width end step."""
import math

_EPS = 1e-5


def perimeter(points):
    pts = [tuple(p) for p in points]
    if not 3 <= len(pts) <= 128 or len(set(pts)) != len(pts):
        raise ValueError("invalid step perimeter")
    if sum(a[0]*b[1]-b[0]*a[1] for a, b in zip(pts, pts[1:]+pts[:1])) < 0:
        pts.reverse()
    for a, b in zip(pts, pts[1:]+pts[:1]):
        if any((b[0]-a[0])*(p[1]-a[1])-(b[1]-a[1])*(p[0]-a[0]) <= _EPS
               for p in pts if p not in (a, b)):
            raise ValueError("end step needs strictly convex outlines")
    start = pts.index(min(pts))
    return pts[start:]+pts[:start]


def step_faces(base, floor, thickness, depth):
    """Return exterior loops, cut axis, retained top and ledge height."""
    base, floor = perimeter(base), perimeter(floor)
    a, b = sorted(set(floor)-set(base))
    axis = int(a[0] != b[0])
    cut = a[axis]
    level = thickness-depth
    if a[axis] != b[axis] or not _EPS < level < thickness-_EPS:
        raise ValueError("invalid step cut")
    common = set(floor) & set(base)
    if not common:
        raise ValueError("detached end step")
    sign = math.copysign(1, min(common)[axis]-cut)
    heights = {}
    for p in base:
        d = sign*(p[axis]-cut)
        if abs(d) <= _EPS or (d > 0) != (p in floor):
            raise ValueError("step does not partition stock")
        heights[p] = level if d > 0 else thickness
    top, crossings, walls = [], [], []
    for p, q in zip(base, base[1:]+base[:1]):
        h, k = heights[p], heights[q]
        if p not in floor:
            top.append(p)
        wall = [(*p, 0.), (*q, 0.), (*q, k)]
        if h != k:
            t = (cut-p[axis])/(q[axis]-p[axis])
            cross = tuple(x+t*(y-x) for x, y in zip(p, q))
            crossings.append(cross)
            top.append(cross)
            wall.extend([(*cross, k), (*cross, h)])
        walls.append(wall+[(*p, h)])
    crossings.sort(key=lambda p: p[1-axis])
    if len(crossings) != 2 or any(math.dist(x, y) > _EPS for x, y in zip(crossings, (a, b))):
        raise ValueError("step ends miss stock")
    top = perimeter(top)
    faces = [[(*p, h) for p in pts] for pts, h in ((base, 0.), (floor, level), (top, thickness))]
    faces.append([(*a, level), (*b, level), (*b, thickness), (*a, thickness)])
    return faces+walls, axis, top, level


def resolved_step(part):
    from .resolve import dist_to_outline
    pocket, = part.pockets
    if (part.bosses or part.finishes or part.profile.shape != "polygon" or pocket["face"] != "top"
            or pocket["profile"].shape != "polygon" or pocket["through"] or pocket.get("at") is not None):
        raise ValueError("unsupported end step")
    faces, axis, top, level = step_faces(part.profile.outline, pocket["profile"].outline,
                                         part.thickness, pocket["depth"])
    for group in part.holes:
        for site in group.instances:
            if group.face in ("top", "bottom"):
                gap = dist_to_outline(site.uv, top)
                if any((b[0]-a[0])*(site.uv[1]-a[1]) <= (b[1]-a[1])*(site.uv[0]-a[0])
                       for a, b in zip(top, top[1:]+top[:1])):
                    raise ValueError("hole outside raised land")
            elif group.face == ("left", "front")[axis]:
                gap = level-site.uv[1]
            else:
                raise ValueError("unexpected step drilling direction")
            if gap <= group.max_dia/2+_EPS:
                raise ValueError("drill intersects step")
    return faces, level
