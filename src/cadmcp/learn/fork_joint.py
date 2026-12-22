"""Recover one semicircular slot bottom and screen the neck's straight side exit."""
import math
from itertools import product

from ..fork_joint import axial_fit
from .locator_walls import _items
from .pad_support import _area
from .step_pair import _bounds, _common, _cross
from .step_scene import EPS
from .translation import _gap


def _relative(point, origin):
    return [a-b for a, b in zip(point, origin, strict=True)]


def _root(shape, q):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED

    matches = []
    for face in _items(shape, TopAbs_FACE, "Face"):
        ad = BRepAdaptor_Surface(face)
        if ad.GetType() != GeomAbs_Cylinder or face.Orientation() != TopAbs_REVERSED:
            continue
        cyl = ad.Cylinder()
        radius = cyl.Radius()
        axis = cyl.Axis().Direction().Coord()
        if (abs(2*radius-q.slot_width_mm) > EPS
                or min(math.dist(axis, [s*n for n in q.axis]) for s in (-1, 1)) > 1e-9):
            continue
        u, v = ad.FirstUParameter(), ad.LastUParameter()
        lo, hi = ad.FirstVParameter(), ad.LastVParameter()
        if (abs(v-u-math.pi) > 1e-8 or hi-lo <= EPS
                or not math.isclose(_area(face), math.pi*radius*(hi-lo), rel_tol=1e-9, abs_tol=1e-6)):
            continue
        mid = (lo+hi)/2
        center = [(a+b)/2 for a, b in zip(ad.Value(u, mid).Coord(), ad.Value(v, mid).Coord())]
        opening = [x/radius for x in _relative(center, ad.Value((u+v)/2, mid).Coord())]
        if math.dist(opening, q.opening) > 1e-8:
            continue
        along = math.sumprod(_relative(center, q.origin_mm), q.axis)
        matches.append((center, (along-(hi-lo)/2, along+(hi-lo)/2)))
    if len(matches) != 1:
        raise ValueError("require one complete, oriented semicylindrical fork root")
    return matches[0]


def _between_flanks(shape, q, center, along):
    """At mid-thickness require both inward-facing flats at the neck station."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeVertex
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from OCP.gp import gp_Pnt

    side = _cross(q.axis, q.opening)
    hits = set()
    for face in _items(shape, TopAbs_FACE, "Face"):
        ad = BRepAdaptor_Surface(face)
        if ad.GetType() != GeomAbs_Plane:
            continue
        sense = -1 if face.Orientation() == TopAbs_REVERSED else 1
        outward = [sense*x for x in ad.Plane().Axis().Direction().Coord()]
        for sign in (-1, 1):
            if math.dist(outward, [-sign*x for x in side]) > 1e-8:
                continue
            point = gp_Pnt(*(x+max(0., along)*u+sign*v*q.slot_width_mm/2
                             for x, u, v in zip(center, q.opening, side)))
            if _gap(BRepBuilderAPI_MakeVertex(point).Vertex(), face) <= EPS:
                hits.add(sign)
    return len(hits) == 2


def _side_sweep(shape, q, span):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.gp import gp_Pnt

    # The rectangle contains every centerline throughout withdrawal. Its
    # distance to the solid bounds the radius of a neck with rounded ends.
    extent = max(math.sumprod(_relative(pt, q.origin_mm), q.opening)
                 for pt in product(*zip(*_bounds(shape))))
    if extent <= EPS:
        raise ValueError("joint axis outside the fork opening")
    travel = extent + q.neck_diameter_mm/2 + q.radial_loss_mm
    poly = BRepBuilderAPI_MakePolygon()
    for t, d in ((span[0], 0.), (span[1], 0.), (span[1], travel), (span[0], travel)):
        poly.Add(gp_Pnt(*(x+t*n+d*u for x, n, u in zip(q.origin_mm, q.axis, q.opening))))
    poly.Close()
    face = BRepBuilderAPI_MakeFace(poly.Wire()).Face()
    return travel, _gap(face, shape)


def check_fork(shape, q, mount, *, neighbors=None):
    from .step_access import _cylinder

    center, span = _root(shape, q)
    delta = _relative(q.origin_mm, center)
    opening = math.sumprod(delta, q.opening)
    side = math.sumprod(delta, _cross(q.axis, q.opening))
    flanks = _between_flanks(shape, q, center, opening)
    radius = q.neck_diameter_mm/2
    stroke, limit = _side_sweep(shape, q, span)
    overlap = _common(shape, _cylinder(q.origin_mm, q.axis, radius, *span))
    margin = limit-radius-q.radial_loss_mm
    fit = axial_fit(q, span, mount, EPS)
    failures = []
    if not flanks:
        failures.append("fork_flanks_unconfirmed")
    if overlap:
        failures.append("fork_neck_penetration")
    if margin <= EPS:
        failures.append("fork_neck_access")
    if not fit["fits"]:
        failures.append("fork_axial_window")
    result = dict(scope="fork_only_fixed_axis_neck_gauge", root_midpoint_mm=center,
                toward_opening_mm=opening, transverse_mm=side, midplane_flanks=flanks, withdrawal_mm=stroke,
                sweep_radius_limit_mm=limit, radial_margin_mm=margin, neck_overlap_mm3=overlap,
                axial=fit, identity=q.identity.review() if q.identity else None, failures=failures,
                shoulder_capture_verified=False, full_travel_verified=False,
                purchase_authorized=False, production_release=False)
    if q.shoulders:
        from .fork_shoulders import check_shoulders

        detail = check_shoulders(shape, q, span, opening, side, neighbors or {})
        result.update(scope="fork_and_registered_bodies_detached_gauge", shoulders=detail)
        failures.extend(detail["failures"])
    return result
