"""Test a projected linear dimension against two tangents of a measured circular fillet."""
import math


def compare_virtual_sharp(first, second, center, radius, *, bounds, axis, side, printed, decimals):
    """Lines start at arc endpoints and extend away from the virtual sharp, in view mm.

    The caller establishes projection, arc adjacency and the opposite witness.
    Numerical thresholds are for geometric readback, not manufacturing acceptance.
    """
    if (axis not in (0, 1) or side not in (-1, 1) or type(decimals) is not int or not 0 <= decimals <= 6
            or any(len(p) != 2 for p in (*first, *second, center, bounds))
            or not all(math.isfinite(v) for p in (*first, *second, center, bounds) for v in p)
            or not math.isfinite(radius) or radius <= 0 or not math.isfinite(printed) or printed <= 0
            or not bounds[0] < bounds[1]):
        raise ValueError("expected finite positive dimensions and two projected bounds")

    def cross(a, b):
        return a[0]*b[1]-a[1]*b[0]

    def tangent(start, end):
        length = math.dist(start, end)
        if length < 1e-6:
            raise ValueError("degenerate tangent")
        d = tuple((x-y)/length for x, y in zip(start, end))
        if (abs(math.dist(start, center)-radius) > 1e-5
                or abs(sum((x-y)*k for x, y, k in zip(start, center, d))) > 1e-5):
            raise ValueError("edge is not tangent at the arc endpoint")
        return d

    a, b = first
    c, d = second
    u, v = tangent(a, b), tangent(c, d)
    det = cross(u, v)
    if abs(det) < 1e-7:
        raise ValueError("parallel tangent lines")
    delta = (c[0]-a[0], c[1]-a[1])
    t, s = cross(delta, v)/det, cross(delta, u)/det
    if min(t, s) <= 0 or abs(t-s) > 1e-4:
        raise ValueError("edges do not approach a common external sharp")
    point = [x+t*k for x, k in zip(a, u)]
    low, high = bounds
    extra = side*(point[axis]-(high if side == 1 else low))
    if extra <= 1e-6 or any(not low-1e-5 <= p[axis] <= high+1e-5 for p in (a, b, c, d)):
        raise ValueError("virtual sharp must extend beyond the specified envelope side")
    span = high-low
    precision = .5*10**(-decimals)
    return dict(virtual_point_mm=point, extension_mm=extra, envelope_mm=span, virtual_span_mm=span+extra,
                envelope_matches=abs(printed-span) <= precision, virtual_matches=abs(printed-span-extra) <= precision,
                witness_verified=False, production_release=False)
