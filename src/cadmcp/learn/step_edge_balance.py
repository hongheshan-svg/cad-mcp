"""Check mixed STEP differences using shared 3D trims instead of separate surface p-curves."""
import math
from functools import lru_cache

from .locator_walls import _items
from .step_pair import _bounds, _volume


@lru_cache(maxsize=2)
def _rule(order):
    from OCP.math import math as quadrature, math_Vector

    p, w = math_Vector(1, order), math_Vector(1, order)
    quadrature.GaussPoints_s(order, p)
    quadrature.GaussWeights_s(order, w)
    return tuple((p.Value(i), w.Value(i)) for i in range(1, order + 1))


def _flux(face, origin, reach):
    """Boundary primitive for the flux of (point - origin), before division by three."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane, GeomAbs_Cylinder, GeomAbs_Cone
    from OCP.gp import gp_Vec

    surface = BRepAdaptor_Surface(face)
    kind = surface.GetType()
    if kind == GeomAbs_Plane:
        plane = surface.Plane()
        normal = gp_Vec(plane.Axis().Direction())
        h = normal.Dot(gp_Vec(origin, plane.Location()))
        return lambda p, v: .5 * h * normal.DotCross(gp_Vec(origin, p), v)
    if kind == GeomAbs_Cylinder:
        obj = surface.Cylinder()
        slope, radius = 0., obj.Radius()
    elif kind == GeomAbs_Cone:
        obj = surface.Cone()
        slope, radius = math.tan(obj.SemiAngle()), obj.RefRadius()
    else:
        raise ValueError("unsupported surface for STEP edge balance")

    axis = gp_Vec(obj.Axis().Direction())
    base = obj.Location()
    offset = axis.Dot(gp_Vec(base, origin))
    # Use the apex for a cone meeting the axis, otherwise a nearby common
    # reference avoids subtracting large terms for almost cylindrical faces.
    if slope and abs(radius + slope * offset) <= reach * abs(slope):
        base = obj.Apex()
        radius = 0.
    else:
        base = base.Translated(axis.Multiplied(offset))
        radius += slope * offset
    delta = gp_Vec(origin, base)
    constant = radius - slope * axis.Dot(delta)

    def integrand(point, tangent):
        # Radius r(t) = radius + slope*t. The oriented area element is
        # r(t)*(unit_radial - slope*axis) dθ dt. Integrate in t first,
        # then apply Green's theorem along the actual oriented 3D edges.
        radial = gp_Vec(base, point)
        t = radial.Dot(axis)
        radial.Subtract(axis.Multiplied(t))
        r = radial.Magnitude()
        if not r:
            raise ValueError("singular STEP trim")
        turn = axis.DotCross(radial, tangent) / (r*r)
        return -turn * (radius + .5*slope*t) * t * (constant + radial.Dot(delta)/r)

    return integrand


def _mass(shape, origin, reach, budget):
    from OCP.BRep import BRep_Tool
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.GeomAbs import GeomAbs_BSplineCurve
    from OCP.TopAbs import TopAbs_FACE, TopAbs_EDGE, TopAbs_FORWARD, TopAbs_REVERSED
    from OCP.gp import gp_Pnt, gp_Vec

    point, tangent = gp_Pnt(), gp_Vec()
    contributions = []
    for face in _items(shape, TopAbs_FACE, "Face"):
        flux = _flux(face, origin, reach)
        for edge in _items(face, TopAbs_EDGE, "Edge"):
            if BRep_Tool.Degenerated_s(edge):
                continue
            if edge.Orientation() not in (TopAbs_FORWARD, TopAbs_REVERSED):
                raise ValueError("unoriented STEP trim")
            sign = -1 if edge.Orientation() == TopAbs_REVERSED else 1
            curve = BRepAdaptor_Curve(edge)
            low, high = curve.FirstParameter(), curve.LastParameter()
            knots = [low]
            if curve.GetType() == GeomAbs_BSplineCurve:
                spline = curve.BSpline()
                for i in range(1, spline.NbKnots()+1):
                    knot = spline.Knot(i)
                    if low < knot < high:
                        knots.append(knot)
            knots.append(high)
            for start, end in zip(knots, knots[1:]):
                budget[0] -= 1
                if budget[0] < 0:
                    raise ValueError("STEP edge integration budget exceeded")
                half = (end-start)/2
                estimates = []
                for order in (16, 32):
                    values = []
                    for x, weight in _rule(order):
                        curve.D1(start + half*(1+x), point, tangent)
                        values.append(weight * flux(point, tangent))
                    estimates.append(sign * half * math.fsum(values)/3)
                contributions.append(estimates)
    mass = math.fsum(pair[1] for pair in contributions)
    error = math.fsum(abs(a-b) for a, b in contributions)
    if not (math.isfinite(mass) and mass > 0 and error <= max(1e-5, 1e-8*mass)):
        raise ValueError("uncertain STEP edge integral")
    return mass


def mixed_balance(before, after, common, removed, added, projected_mass):
    """Recover measurements of nonempty differences only. Never prove equivalence."""
    from OCP.gp import gp_Pnt, gp_Dir, gp_Pln

    if not removed or not added:
        raise ValueError("expected mixed STEP differences")
    low, high = _bounds(before)
    origin = gp_Pnt(*(sum(pair)/2 for pair in zip(low, high)))
    reach = math.dist(low, high)/2
    budget = [60_000]

    def mass(shape):
        return _mass(shape, origin, reach, budget)

    left, right, shared = map(mass, (before, after, common))
    losses, gains = list(map(mass, removed)), list(map(mass, added))
    loss, gain = math.fsum(losses), math.fsum(gains)
    for total, part in ((left, loss), (right, gain)):
        if not math.isclose(total, shared+part, rel_tol=1e-8, abs_tol=1e-5):
            raise ValueError("inconsistent STEP edge partition")
    # Local booleans may split already approximate surface trims. Independently
    # check the net change on both unsplit inputs using all three projections.
    checks = {}
    for i, axis in enumerate("XYZ"):
        plane = gp_Pln(origin, gp_Dir(*(int(i == j) for j in range(3))))
        checks[axis] = projected_mass(after, plane) - projected_mass(before, plane)
    values = [right-left, gain-loss, *checks.values()]
    if not math.isclose(min(values), max(values), rel_tol=1e-8, abs_tol=1e-5):
        raise ValueError("inconsistent STEP mixed material change")
    proof = dict(method="shared_3d_edges", center_mm=origin.Coord(), projected_delta_mm3=checks,
                 before_mm3=left, after_mm3=right, before_error_mm3=left-shared-loss,
                 after_error_mm3=right-shared-gain, spread_mm3=max(values)-min(values),
                 independent_totals_delta_mm3=_volume(after)-_volume(before))
    return shared, losses, gains, proof
