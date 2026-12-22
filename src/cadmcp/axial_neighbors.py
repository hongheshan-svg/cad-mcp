"""Screen stepped axial probes against occurrence boxes in assembly millimetres."""
from fractions import Fraction
from itertools import product
from math import isqrt
from typing import Annotated

from pydantic import Field, model_validator

from .approach import validate_boxes
from .ir.common import Strict
from .stepped_joint import _rigid_matrix

_Coord = Annotated[float, Field(strict=True, ge=-1e9, le=1e9, allow_inf_nan=False)]
_Box = Annotated[list[_Coord], Field(min_length=6, max_length=6)]


_Row = tuple[_Coord, _Coord, _Coord, _Coord]


class AxialNeighbors(Strict):
    basis: str = Field(min_length=1, max_length=1024, description="姿态、来源、覆盖实例及排除项")
    boxes_mm: dict[str, _Box] = Field(min_length=1, description="各邻件的 xmin,xmax,ymin,ymax,zmin,zmax，默认装配坐标")
    local_to_assembly_mm: dict[str, tuple[_Row, _Row, _Row, _Row]] = Field(
        default_factory=dict, description="有矩阵的实例使用零件局部外廓，按行填写到装配坐标的刚体变换")

    @model_validator(mode="after")
    def bounds(self):
        if not self.basis.strip():
            raise ValueError("identify the pose and source of the neighboring boxes")
        validate_boxes(self.boxes_mm)
        if self.local_to_assembly_mm.keys() - self.boxes_mm.keys():
            raise ValueError("transform without an occurrence box")
        for matrix in self.local_to_assembly_mm.values():
            _rigid_matrix(matrix)
        return self


def _mm(value):
    return Fraction(str(value))


def _dot(a, b):
    return sum(x*y for x, y in zip(a, b))


def _corners(box, matrix):
    vertices = list(product(box[:2], box[2:4], box[4:]))
    if not matrix:
        return vertices
    rows = [tuple(map(_mm, row)) for row in matrix[:3]]
    return [tuple(_dot(row, (*point, 1)) for row in rows) for point in vertices]


def _distance2(points, drop):
    """Minimum squared distance to a convex polygon in the radial plane."""
    # Dropping the largest normal coordinate preserves convexity. Use the
    # projected pair only for hull orientation, keeping 3D distances.
    u, v = [i for i in range(3) if i != drop]

    def turn(p, q, r):
        return (q[u]-p[u])*(r[v]-p[v]) - (q[v]-p[v])*(r[u]-p[u])

    def chain(sequence):
        result = []
        for point in sequence:
            while len(result) > 1 and turn(result[-2], result[-1], point) <= 0:
                result.pop()
            result.append(point)
        return result[:-1]

    pts = sorted(set(points), key=lambda p: (p[u], p[v]))
    if len(pts) == 1:
        return _dot(pts[0], pts[0])
    hull = chain(pts) + chain(reversed(pts))
    edges = list(zip(hull, hull[1:]+hull[:1]))
    if len(hull) > 2 and all(turn(p, q, (0, 0, 0)) >= 0 for p, q in edges):
        return 0

    def edge_distance2(p, q):
        delta = [b-a for a, b in zip(p, q)]
        t = min(1, max(0, -_dot(p, delta)/_dot(delta, delta)))
        nearest = [a+t*b for a, b in zip(p, delta)]
        return _dot(nearest, nearest)
    return min(edge_distance2(p, q) for p, q in edges)


def _probe_frame(site, bands):
    # Work with the dot product relative to the joint plane. Bound the
    # axis length outwards when a rounded oblique unit vector is supplied.
    axis = tuple(-_mm(n) for n in site.inward)
    norm2 = _dot(axis, axis)
    scale = 10**18
    lower = Fraction(isqrt(int(norm2*scale**2)), scale)
    upper = lower if lower**2 == norm2 else lower + Fraction(1, scale)
    drop = max(range(3), key=lambda i: abs(axis[i]))
    entry = tuple(map(_mm, site.entry_mm))
    web = _mm(site.web_mm)
    # The world bounds are a rejection test only. AABB overlap alone must
    # not discard a driver when the rotated neighbor misses the probe.
    first = web + min(start for start, _, _ in bands)
    last = web + max(end for _, end, _ in bands)
    radius = max(r for _, _, r in bands)
    bounds = []
    for origin, direction in zip(entry, axis):
        a, b = sorted((direction*first, direction*last))
        bounds.append((origin + a/(lower if a < 0 else upper) - radius,
                       origin + b/(upper if b < 0 else lower) + radius))
    return axis, norm2, lower, upper, drop, entry, web, bounds


def _oriented(vertices, frame, bands):
    axis, norm2, lower, upper, drop, entry, web, _ = frame
    offsets = [tuple(x-y for x, y in zip(vertex, entry)) for vertex in vertices]
    depths = [_dot(point, axis) for point in offsets]
    near, far = min(depths), max(depths)
    radial = None
    for band, (start, end, radius) in enumerate(bands):
        lo, hi = max(near, (web+start)*lower), min(far, (web+end)*upper)
        if lo > hi:
            continue
        if radial is None:
            radial = [tuple(x-n*d/norm2 for x, n in zip(point, axis)) for point, d in zip(offsets, depths)]
        # Clipping by two parallel end planes leaves original corners and
        # intersections of those planes with the twelve original edges.
        points = [p for p, d in zip(radial, depths) if lo <= d <= hi]
        for i in range(8):
            for bit in (1, 2, 4):
                if i & bit:
                    continue
                j = i | bit
                a, b = depths[i], depths[j]
                for cut in (lo, hi):
                    if min(a, b) < cut < max(a, b):
                        t = (cut-a)/(b-a)
                        points.append(tuple(x+t*(y-x) for x, y in zip(radial[i], radial[j])))
        distance2 = _distance2(points, drop)
        if distance2 <= radius**2:
            yield dict(band=band, span_mm=[float(max(start, lo/upper-web)), float(min(end, hi/lower-web))],
                       span_basis="axial_projection", diameter_mm=float(2*radius),
                       contact_only=lo == hi or distance2 == radius**2)


def check_neighbors(neighbors, sites, spans):
    """Each span is (start, end, diameter) measured outward from the shoulder."""
    boxes = validate_boxes(neighbors.boxes_mm)
    bands = [(_mm(a), _mm(b), _mm(d) / 2) for a, b, d in spans]
    if not bands or any(not 0 <= a < b or r <= 0 for a, b, r in bands):
        raise ValueError("invalid axial probe span")
    hits = []
    poses = neighbors.local_to_assembly_mm
    corners = {}
    for index, site in enumerate(sites):
        direction = site.inward
        cardinal = direction.count(0) == 2 and max(map(abs, direction)) == 1
        if cardinal:
            axis = next(i for i, n in enumerate(direction) if n)
            sign = -int(direction[axis])
            center = list(map(_mm, site.entry_mm))
            origin = center[axis] + sign * _mm(site.web_mm)
        if not cardinal or poses:
            frame = _probe_frame(site, bands)
        for name, box in boxes.items():
            if not cardinal or name in poses:
                if name not in corners:
                    vertices = _corners(box, poses.get(name))
                    corners[name] = vertices, [(min(values), max(values)) for values in zip(*vertices)]
                vertices, bounds = corners[name]
                if any(a > hi or b < lo for (a, b), (lo, hi) in zip(bounds, frame[-1])):
                    continue
                witness = None
                for item in _oriented(vertices, frame, bands):
                    witness = dict(site_index=index, owner=name, **item)
                    if not item["contact_only"]:
                        break
                if witness is not None:
                    hits.append(witness)
                continue
            near, far = sorted(sign * (x - origin) for x in box[2*axis:2*axis+2])
            # Compare squared distances to avoid losing tangency at a box corner.
            radial2 = sum(max(0, box[2*i] - c, c - box[2*i+1])**2
                          for i, c in enumerate(center) if i != axis)
            witness = None
            for band, (start, end, radius) in enumerate(bands):
                lo, hi = max(start, near), min(end, far)
                if lo <= hi and radial2 <= radius*radius:
                    witness = dict(site_index=index, owner=name, band=band,
                                   span_mm=[float(lo), float(hi)], diameter_mm=float(2*radius),
                                   contact_only=lo == hi or radial2 == radius*radius)
                    # A later diameter can penetrate even if this shoulder only touches.
                    if not witness["contact_only"]:
                        break
            if witness is not None:
                hits.append(witness)
    return dict(basis=neighbors.basis, box_count=len(boxes), site_count=len(sites),
                status="hold" if hits else "clear_for_supplied_boxes",
                candidates=hits, native_interference_verified=False, production_release=False)
