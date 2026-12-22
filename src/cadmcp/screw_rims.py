"""Reconstruct complete coaxial screw rims from trimmed circular face edges (mm)."""
import math
from collections import defaultdict
from dataclasses import dataclass

_EPS = 1e-7


@dataclass(frozen=True)
class Arc:
    center: tuple
    normal: tuple
    radius: float
    length: float
    samples: tuple  # start, midpoint and end, in traversal order


def _dot(a, b):
    return math.fsum(x*y for x, y in zip(a, b, strict=True))


def _cross(a, b):
    return tuple(a[i-2]*b[i-1] - a[i-1]*b[i-2] for i in range(3))


def _basis(axis):
    ref = min(range(3), key=lambda i: abs(axis[i]))
    vector = _cross(axis, [float(i == ref) for i in range(3)])
    x = tuple(v/math.hypot(*vector) for v in vector)
    return x, _cross(axis, x)


def _sector(arc, basis):
    if (not all(map(math.isfinite, (*arc.center, *arc.normal, arc.radius, arc.length)))
            or arc.radius <= 0 or arc.length <= 0 or abs(math.hypot(*arc.normal)-1) > 1e-8):
        raise ValueError("invalid screw arc")
    span = arc.length / arc.radius
    if span > math.tau+_EPS or span < _EPS:
        raise ValueError("invalid circular sweep")
    angles = []
    for point in arc.samples:
        delta = tuple((x-y)/arc.radius for x, y in zip(point, arc.center, strict=True))
        if (not all(map(math.isfinite, delta)) or abs(math.hypot(*delta)-1) > _EPS
                or abs(_dot(delta, arc.normal)) > _EPS):
            raise ValueError("sample off circular edge")
        angles.append(math.atan2(_dot(delta, basis[1]), _dot(delta, basis[0])))
    start, middle, end = angles
    for a, b in ((start, end), (end, start)):
        if (abs(math.remainder(middle-a-span/2, math.tau)) <= _EPS
                and abs(math.remainder(b-a-span, math.tau)) <= _EPS):
            return a % math.tau, span
    raise ValueError("arc length disagrees with its trimmed endpoints or midpoint")


def _complete(sectors):
    ordered = sorted(sectors)
    # Test every junction, including the wrap. Equal missing and duplicated
    # sectors can otherwise add up to exactly one revolution.
    wrapped = (ordered[0][0] + math.tau, 0)
    if any(abs(start+span-following[0]) > _EPS
           for (start, span), following in zip(ordered, ordered[1:] + [wrapped])):
        raise ValueError("gap or overlap in circular screw rim")


def _check_meridian(arc, rims, axis):
    """A torus split along its meridian also has two off-axis quarter arcs."""
    if len(rims) != 2:
        raise ValueError("missing torus rims")
    a, b = rims
    radius = abs(a[3]-b[3])

    def on_rim(point, rim):
        delta = [x-y for x, y in zip(point, rim[:3])]
        return abs(_dot(delta, axis)) <= _EPS and abs(math.hypot(*delta)-rim[3]) <= _EPS

    first, _, last = arc.samples
    if (abs(arc.radius-radius) > _EPS or abs(arc.length-arc.radius*math.pi/2) > _EPS
            or not any(on_rim(first, x) and on_rim(last, y) for x, y in ((a, b), (b, a)))):
        raise ValueError("inconsistent torus seam")
    _sector(arc, _basis(arc.normal))


def reconstruct_faces(patches):
    """Join split surfaces only when each bounding rim covers a full turn once."""
    circles = [arc for _, _, arcs in patches for arc in arcs]
    if not circles or len(circles) > 512:
        raise ValueError("missing or excessive screw arcs")
    axis = max(circles, key=lambda arc: arc.radius).normal
    if not math.isfinite(math.hypot(*axis)) or abs(math.hypot(*axis)-1) > 1e-8:
        raise ValueError("invalid screw axis")
    basis = _basis(axis)
    groups = {}
    for kind, area, arcs in patches:
        if kind not in ("plane", "cone", "torus", "cylinder") or not math.isfinite(area) or area <= 0:
            raise ValueError("unsupported screw surface")
        sectors = defaultdict(list)
        seams = []
        for arc in arcs:
            if math.hypot(*_cross(axis, arc.normal)) > _EPS:
                if kind != "torus" or abs(_dot(axis, arc.normal)) > _EPS:
                    raise ValueError("tilted circular screw edge")
                seams.append(arc)
                continue
            key = tuple(round(v, 8) for v in (*arc.center, arc.radius))
            sectors[key].append(_sector(arc, basis))
        rims = tuple(sorted(sectors))
        if not 1 <= len(rims) <= 2:
            raise ValueError("unsupported circular screw profile")
        for seam in seams:
            _check_meridian(seam, rims, axis)
        group = groups.setdefault((kind, rims), ([], defaultdict(list)))
        group[0].append(area)
        for rim, segments in sectors.items():
            group[1][rim].extend(segments)
    if len(groups) != 8:
        raise ValueError("expected eight complete screw surfaces")
    rows = []
    for (kind, rims), (areas, sectors) in groups.items():
        for segments in sectors.values():
            _complete(segments)
        rows.append(dict(kind=kind, mm2=math.fsum(areas), rims=list(rims)))
    centers = [r[:3] for row in rows for r in row["rims"]]
    origin = centers[0]
    if any(math.hypot(*_cross(axis, [a-b for a, b in zip(c, origin)])) > 1e-6 for c in centers):
        raise ValueError("noncoaxial circular screw edges")
    return rows
