"""Check an eccentric half-round groove exiting one side of a bore.

All measurements are in part coordinates (mm). Only a single three-edge
wall is supported. Split faces or missing adjacency need separate evidence.
"""
import math

from .stepped_joint import _dot, _numbers, _unit


_EPS = 1e-5  # Nominal geometry comparison, not a machining allowance.


class _Mismatch(Exception):
    pass


def _require(condition, reason):
    if not condition:
        raise _Mismatch(reason)


def _scalar(value):
    return _numbers([value], 1)[0]


def _parallel(axis, target):
    axis = _unit(axis)
    return min(math.dist(axis, target), math.dist(axis, [-v for v in target])) <= 1e-7


def _profile(R, r, a, web):
    """Ideal wall area and length of the common edge of the cylinders.

    x is measured towards the groove, y into the rail, z along the groove.
    y² = r²-(a-x)², z² = R²-x². Integrate both branches with
    x = (a-r) + (R-a+r) sin²(t) to cancel endpoint singularities.
    """
    d, e = a - r, a + r
    _require(min(r, d, R - a, e - R, web - r) > _EPS, "profile")

    def integrate(n):
        loss = length = 0.
        for i in range(n):
            x = d + (R - d) * math.sin((i + .5) * math.pi / (2 * n))**2
            loss += R * (x - d) * math.sqrt((e - x) / (R + x))
            length += math.sqrt(r*r * (R - x) / (e - x) + x*x * (x - d) / (R + x))
        return math.tau * loss / n, math.tau * length / n

    coarse = integrate(64)
    loss, length = integrate(128)
    _require(math.dist(coarse, (loss, length)) < 1e-9, "integration")
    return math.tau * R * web - loss, length


def _angles(points):
    return [math.atan2(z, x) for x, _, z in points]


def _check_circle(points, height, sweep):
    _require(all(abs(y - height) <= _EPS for x, y, z in points), "circle_plane")
    angles = _angles(points)
    steps = [math.remainder(b-a, math.tau) for a, b in zip(angles, angles[1:])]
    _require(all(0 < abs(v) < math.pi / 2 and steps[0]*v > 0 for v in steps)
             and abs(abs(sum(steps)) - sweep) < 1e-6, "circle_sweep")


def _trim_bounds(points, R, r, a):
    """Enclose removed area using the actual sampled azimuth intervals.

    y(theta) has extrema only at theta=0 or R*cos(theta)=a in the
    interrupted arc. Include those extrema even when no sample hits them.
    """
    angles = _angles(points)
    if angles[0] > angles[-1]:
        angles.reverse()
    _require(all(y >= -_EPS and x >= a-r-_EPS and abs(math.hypot(x-a, y)-r) <= _EPS
                 for x, y, _ in points), "intersection")
    special = [0.]
    if a < R:
        special.extend([math.acos(a/R), -math.acos(a/R)])
    low = high = 0.
    for left, right in zip(angles, angles[1:]):
        _require(0 < right-left <= (angles[-1]-angles[0])/8, "curve_sweep")
        samples = [left, right, *(t for t in special if left < t < right)]
        heights = [math.sqrt(max(0., r*r - (a - R*math.cos(t))**2)) for t in samples]
        low += R * (right-left) * min(heights)
        high += R * (right-left) * max(heights)
    return low, high


def _verify(wall, center, inward, offset, r, R, web):
    center, inward, offset = _numbers(center, 3), _unit(inward), _numbers(offset, 3)
    r, R, web = _numbers([r, R, web], 3)
    a = math.hypot(*offset)
    area, length = _profile(R, r, a, web)
    _require(abs(_dot(offset, inward)) < 1e-8, "offset")
    u = [v/a for v in offset]
    v = [-x for x in inward]
    w = _unit([u[i-2]*v[i-1] - u[i-1]*v[i-2] for i in range(3)])

    def project(point):
        delta = [p-c for p, c in zip(_numbers(point, 3), center)]
        return _numbers([_dot(axis, delta) for axis in (u, v, w)], 3)

    def bore(item):
        return (_parallel(item["axis"], inward)
                and abs(_scalar(item["radius_mm"])-R) <= _EPS/2)

    rims = wall["circular_rims"]
    _require(bore(wall) and len(rims) == 2 and all(bore(m) for m in rims), "bore")
    centers = sorted((project(m["center_mm"]) for m in rims), key=lambda p: p[1])
    _require(math.dist(centers[0], (0, 0, 0)) <= _EPS
             and math.dist(centers[1], (0, web, 0)) <= _EPS, "rims")
    boundary = wall.get("boundary")
    _require(isinstance(boundary, list) and len(boundary) == 3, "boundary")
    edges = {(edge["kind"], edge["closed"]): edge for edge in boundary}
    _require(all(type(edge["closed"]) is bool for edge in boundary)
             and set(edges) == {("circle", True), ("circle", False), ("curve", False)}, "topology")
    d = a-r
    dz = math.sqrt(R*R-d*d)
    alpha = math.acos(d/R)
    ends = [(d, 0, -dz), (d, 0, dz)]
    trim_ends = []
    for (kind, closed), edge in edges.items():
        adjacent = edge["neighbors"]
        _require(isinstance(adjacent, list) and len(adjacent) == 2, "adjacency")
        owners = [m for m in adjacent if m["kind"] == "cylinder" and m["internal"] is True and bore(m)]
        _require(len(owners) == 1, "bore_adjacency")
        px, _, pz = project(owners[0]["point_mm"])
        _require(math.hypot(px, pz) <= _EPS, "bore_axis")
        other = adjacent[1] if owners[0] is adjacent[0] else adjacent[0]
        samples = edge["points_mm"]
        _require(isinstance(samples, list) and len(samples) == 33, "samples")
        points = [project(p) for p in samples]
        _require(all(abs(math.hypot(x, z)-R) <= _EPS for x, y, z in points), "bore_points")
        if closed:
            _require(math.dist(points[0], points[-1]) <= _EPS, "closure")
        else:
            pair = sorted([points[0], points[-1]], key=lambda p: p[2])
            _require(all(math.dist(p, q) <= _EPS for p, q in zip(pair, ends)), "endpoints")
            trim_ends.append(pair)
        if kind == "circle":
            normal = v if closed else inward
            _require(other["kind"] == "plane" and math.dist(_unit(other["normal"]), normal) <= 1e-7,
                     "plane_neighbor")
            sweep = math.tau if closed else math.tau - 2*alpha
            _check_circle(points, web if closed else 0., sweep)
            expected = R*sweep
        else:
            _require(other["kind"] == "cylinder" and other["internal"] is True
                     and _parallel(other["axis"], w), "groove_neighbor")
            x, y, _ = project(other["point_mm"])
            measured_r = _scalar(other["radius_mm"])
            _require(math.hypot(x-a, y) <= _EPS and abs(measured_r-r) <= _EPS/2, "groove_position")
            measured_area, _ = _profile(wall["radius_mm"], measured_r, x, math.dist(*centers))
            _require(math.isclose(measured_area, area, rel_tol=1e-6), "profile_area")
            low, high = _trim_bounds(points, R, r, a)
            expected = length
        _require(abs(_scalar(edge["length_mm"])-expected) <= _EPS, "edge_length")
    _require(all(math.dist(p, q) <= _EPS for p, q in zip(*trim_ends)), "closure")
    # GetArea on a trimmed surface is a separate consistency check. Do not
    # apply the complete-cylinder area criterion to the interrupted wall.
    removed = math.tau * R * web - _scalar(wall["area_mm2"])
    _require(0 < low <= removed <= high, "wall_area")


def verify_grooved_wall(wall, *, center, inward, offset, radius, bore_radius, web):
    """Return None for a consistent local wall or a diagnostic string.

    inward points from the joint into the mating part. The shoulder is
    center - web*inward. offset points from center towards the groove axis.
    The caller checks occurrence, unique wall selection and the shoulder.
    """
    try:
        _verify(wall, center, inward, offset, radius, bore_radius, web)
    except _Mismatch as exc:
        return str(exc)
    except (AttributeError, ArithmeticError, KeyError, TypeError, ValueError):
        return "invalid_evidence"
    return None
