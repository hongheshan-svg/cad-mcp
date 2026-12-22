"""In-plane clearance of a drilled or slotted opening to the extrusion perimeter."""
from __future__ import annotations

import math
from dataclasses import dataclass

from .resolve import ResolvedPart, point_in_polygon, polygon_fillet_geometry

Point = tuple[float, float]


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1]


def _sub(a, b):
    return a[0] - b[0], a[1] - b[1]


def _at(a, direction, t):
    return a[0] + t * direction[0], a[1] + t * direction[1]


def _projection(p, a, b):
    d = _sub(b, a)
    t = _dot(_sub(p, a), d) / (_dot(d, d) or 1)
    return _at(a, d, max(0., min(1., t)))


def segment_distance(a, b, c, d):
    """Minimum over both whole segments, including crossings and collinear overlaps."""
    def side(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    if side(a, b, c) * side(a, b, d) < 0 and side(c, d, a) * side(c, d, b) < 0:
        return 0.
    return min(math.dist(p, _projection(p, s, t)) for p, s, t in
               ((a, c, d), (b, c, d), (c, a, b), (d, a, b)))


@dataclass(frozen=True)
class _Arc:
    center: Point
    radius: float
    normal: Point  # Unit vector from center toward arc midpoint.
    chord_offset: float
    convex: bool
    before: Point
    after: Point

    @property
    def sweep(self):
        a, b = _sub(self.before, self.center), _sub(self.after, self.center)
        return math.atan2(a[0]*b[1]-a[1]*b[0], _dot(a, b))

    def distance(self, a, b):
        # Endpoints of the arc already belong to the two trimmed straight edges.
        # Interior minima are radial projections of the segment endpoints or
        # the perpendicular foot, or an actual circle/segment intersection.
        foot = _projection(self.center, a, b)
        best = math.inf
        for point in (a, b, foot):
            v = _sub(point, self.center)
            length = math.hypot(*v)
            if _dot(v, self.normal) * self.radius >= self.chord_offset * length - 1e-9:
                best = min(best, abs(length - self.radius))
        direction = _sub(b, a)
        length2 = _dot(direction, direction)
        if length2 and math.dist(self.center, foot) < self.radius:
            t = _dot(_sub(self.center, a), direction) / length2
            h = math.dist(_at(a, direction, t), self.center)
            dt = math.sqrt(max(0., self.radius ** 2 - h ** 2) / length2)
            for root in (t - dt, t + dt):
                if 0 <= root <= 1 and _dot(_sub(_at(a, direction, root), self.center), self.normal) >= self.chord_offset - 1e-9:
                    return 0.
        return best

    def in_cap(self, point):
        vector = _sub(point, self.center)
        return _dot(vector, self.normal) >= self.chord_offset - 1e-9 and math.hypot(*vector) <= self.radius


def rounded_geometry(profile, thickness, finishes):
    """Straight segments, tangent arcs and signed area change for the finished plate."""
    points = profile.outline
    corners = {}
    if radius := profile.data.get("corner_radius"):
        corners = dict.fromkeys(points, radius)
    chamfers = set()
    for f in finishes:
        if f["type"] == "chamfer":
            if f["edges"] != "points" or f.get("arc_count"):
                return None
        elif f["type"] != "fillet":
            return None
        if f["edges"] == "outer_vertical" and profile.shape == "rect" and not corners:
            corners = dict.fromkeys(points, f["size"])
        elif f["edges"] == "points":
            for x, y, z in f["edge_points"]:
                middle = thickness / 2
                key = next((p for p in points if math.dist(p, (x, y)) < 1e-7), None)
                if key is None or key in corners or abs(z - middle) > 1e-7:
                    return None
                corners[key] = f["size"]
                if f["type"] == "chamfer":
                    chamfers.add(key)
        else:
            return None
    edges = list(zip(points, points[1:] + points[:1], strict=True))
    orientation = sum(x * v - y * u for (x, y), (u, v) in edges)
    starts, ends, arcs = list(points), list(points[1:] + points[:1]), []
    area_delta = 0.
    for i, (corner, following) in enumerate(edges):
        if corner not in corners:
            continue
        radius = corners[corner]
        geometry = polygon_fillet_geometry(points, corner, radius)
        if not geometry:
            return None
        mid, (before, after) = geometry
        if corner in chamfers:
            # A 45-degree equal setback replaces only a convex right corner.
            u, v = _sub(corner, points[i - 1]), _sub(following, corner)
            if (orientation * (u[0]*v[1] - u[1]*v[0]) <= 0
                    or abs(_dot(u, v)) > 1e-9 * math.hypot(*u) * math.hypot(*v)):
                return None
            area_delta -= radius**2 / 2
            ends[i - 1], starts[i] = before, after
            continue
        direction = _sub(corner, mid)
        length = math.hypot(*direction)
        if length < 1e-10:
            return None
        normal = tuple(x / length for x in direction)
        center = _at(mid, normal, -radius)
        u, v = _sub(corner, points[i - 1]), _sub(following, corner)
        convex = orientation * (u[0] * v[1] - u[1] * v[0]) > 0
        # Two right triangles less the circular sector. Inside fillets add material.
        run = math.dist(before, corner)
        area_delta += (-1 if convex else 1) * radius * (run - radius * math.atan2(run, radius))
        arcs.append(_Arc(center, radius, normal, _dot(_sub(before, center), normal), convex, before, after))
        ends[i - 1], starts[i] = before, after
    segments = list(zip(starts, ends, strict=True))
    if any(_dot(_sub(b, a), _sub(d, c)) < -1e-8 for (a, b), (c, d) in zip(edges, segments, strict=True)):
        return None  # Adjacent tangent runs overlap.
    # Keep bevels in perimeter order for both inside tests and wall measurements.
    if chamfers:
        trimmed = []
        for i, segment in enumerate(segments):
            if points[i] in chamfers:
                trimmed.append((ends[i - 1], starts[i]))
            trimmed.append(segment)
        segments = trimmed
    return segments, arcs, area_delta


def rounded_boundary(profile, thickness, finishes):
    """Return the clearance function and signed area change from sharp vertices."""
    geometry = rounded_geometry(profile, thickness, finishes)
    if geometry is None:
        return None
    segments, arcs, area_delta = geometry
    chord_polygon = [point for segment in segments for point in segment]

    def measure(a, b):
        distance = min(segment_distance(a, b, c, d) for c, d in segments)
        feature = "line"
        inside = point_in_polygon(a, chord_polygon)
        for arc in arcs:
            if arc.in_cap(a):
                inside = arc.convex
            if (gap := arc.distance(a, b)) < distance:
                distance, feature = gap, "arc"
        return distance if inside else -distance, feature

    return measure, area_delta


def plate_clearances(part: ResolvedPart) -> list[dict]:
    """Nominal planar opening-to-perimeter walls. No claims about fasteners or strength."""
    profile = part.profile
    if (part.base_type != "extrude" or not profile or not part.holes or part.bosses or part.pockets
            or not part.thickness or any(h.face not in ("top", "bottom") or h.plate_box or h.at is not None
                                         for h in part.holes)):
        return []
    if profile.shape in ("polygon", "rect"):
        boundary = rounded_boundary(profile, part.thickness, part.finishes)
        if boundary is None:
            return []
        measure, _ = boundary
    elif profile.shape in ("circle", "slot") and not part.finishes:
        data = profile.data
        x, y = data["center"]
        angle = math.radians(data.get("angle", 0))
        radius = (data["width"] if profile.shape == "slot" else data["diameter"]) / 2
        half = data.get("length", 2 * radius) / 2 - radius
        unit = math.cos(angle), math.sin(angle)
        left, right = _at((x, y), unit, -half), _at((x, y), unit, half)

        def measure(a, b):
            # Distance to a convex spine attains its maximum at an endpoint.
            return radius - max(math.dist(p, _projection(p, left, right)) for p in (a, b)), profile.shape
    else:
        return []

    rows = []
    for hole in part.holes:
        for inst in hole.instances:
            a, b, opening_radius = hole.capsule(inst)
            distance, edge = measure(a, b)
            rows.append({"target": f"{hole.name}[{inst.index}]", "face": hole.face, "center_uv_mm": list(inst.uv),
                         "edge": edge, "wall_mm": distance - opening_radius})
    return rows
