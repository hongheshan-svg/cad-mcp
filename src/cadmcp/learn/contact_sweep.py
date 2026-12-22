"""Nominal interference during rigid linear translation, including sliding contact."""
import math

from ..ir.assembly_resolve import translate
from .step_pair import _bounds, _common, _mounted, _require_solid, _volume

# Numerical tolerance in mm. This check does not certify any positive clearance.
TOL = 1e-7


class PrismMismatch(ValueError):
    """The auxiliary prism failed its independent area-times-travel check."""


def _advancement(face, motion):
    """Upper bound on outward normal travel across a trimmed face."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FORWARD, TopAbs_REVERSED

    surface = BRepAdaptor_Surface(face)
    if face.Orientation() not in (TopAbs_FORWARD, TopAbs_REVERSED):
        return None, False
    sign = -1 if face.Orientation() == TopAbs_REVERSED else 1

    def dot(axis):
        return sign * sum(x*y for x, y in zip(axis.Direction().Coord(), motion))

    if surface.GetType() == GeomAbs_Plane:
        plane = surface.Plane()
        if not plane.Direct():
            sign = -sign
        return dot(plane.Axis()), True
    if surface.GetType() == GeomAbs_Cylinder:
        cylinder = surface.Cylinder()
        if not cylinder.Direct():
            sign = -sign
        a, b = dot(cylinder.XAxis()), dot(cylinder.YAxis())
        lo, hi = surface.FirstUParameter(), surface.LastUParameter()
        if not (math.isfinite(lo) and math.isfinite(hi) and lo <= hi):
            return None, False
        # Maximise a*cos(u)+b*sin(u) on the entire angular interval,
        # including a possible interior maximum across the periodic seam.
        peak = math.atan2(b, a)
        if (peak-lo) % math.tau <= hi-lo:
            return math.hypot(a, b), False
        return max(a*math.cos(u)+b*math.sin(u) for u in (lo, hi)), False
    return None, False


def _face_sweep(face, motion, planar, depth, bounds):
    from OCP.BRepGProp import BRepGProp
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakePrism
    from OCP.GProp import GProp_GProps
    from OCP.gp import gp_Pnt, gp_Vec

    if not planar:
        lo, hi = bounds
        return _require_solid(BRepPrimAPI_MakeBox(gp_Pnt(*lo), gp_Pnt(*hi)).Shape())
    prism = _require_solid(BRepPrimAPI_MakePrism(face, gp_Vec(*motion)).Shape())
    props = GProp_GProps()
    BRepGProp.SurfaceProperties_s(face, props)
    expected = props.Mass()*depth
    if expected <= 0 or not math.isclose(_volume(prism), expected, rel_tol=1e-6, abs_tol=1e-10):
        raise PrismMismatch("inconsistent swept face volume")
    return prism


def swept_bounds(bounds, delta):
    lo, hi = bounds
    return ([x+min(0., d) for x, d in zip(lo, delta)],
            [x+max(0., d) for x, d in zip(hi, delta)])


def box_separation(a, b):
    return max(max(u-y, x-v) for x, y, u, v in zip(*a, *b))


def _curve_clear(face, fixed, motion, budget):
    """A midpoint gap greater than the half-travel separates the entire interval."""
    from .translation import _box_gap, _gap

    box, other = _bounds(face), _bounds(fixed)
    pending = [((0., 0., 0.), motion)]
    checks = 0
    bound = math.inf
    while pending:
        a, b = pending.pop()
        lower = _box_gap(box, other, a, b)
        if lower <= 1e-6:
            if checks >= budget:
                return checks, None
            mid = tuple((u+v)/2 for u, v in zip(a, b))
            gap = _gap(_mounted(face, translate(*mid)[:3], copy=False), fixed)
            checks += 1
            radius = math.dist(a, b)/2
            lower = gap-radius
            if lower <= 1e-6:
                if gap <= 1e-6 or radius <= 1e-6:
                    return checks, None
                pending.extend(((mid, b), (a, mid)))
                continue
        bound = min(bound, lower-1e-6)
    return checks, bound


def contact_sweep(moving, fixed, motion, *, face_limit=2048, curve_budget=0):
    """A newly occupied point must enter through an advancing boundary.

    Planar faces give exact prisms. Curved faces use outer boxes, so a box
    hit alone never proves a clash. Endpoints are checked independently.
    """
    from OCP.TopAbs import TopAbs_FACE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    if len(motion) != 3 or not all(math.isfinite(x) for x in motion):
        raise ValueError("expected a finite relative translation")
    report = dict(relative_mm=list(motion), tolerance_mm=TOL, planar_prisms=0, curved_boxes=0,
                  unresolved_faces=[], clearance_verified=False)
    if curve_budget:
        report.update(curve_checks=0, separated_curves=[])
    other = _bounds(fixed)
    gap = box_separation(swept_bounds(_bounds(moving), motion), other)
    if gap > TOL:
        return dict(report, status="box_separated", lower_mm=gap)
    start = _common(moving, fixed)
    if start:
        return dict(report, status="overlap", at="start", overlap_mm3=start)
    if not any(motion):
        return dict(report, status="no_nominal_overlap")
    end = _common(_mounted(moving, translate(*motion)[:3], copy=False), fixed)
    if end:
        return dict(report, status="overlap", at="end", overlap_mm3=end)
    iterator = TopExp_Explorer(moving, TopAbs_FACE)
    count = 0
    while iterator.More():
        count += 1
        if count > face_limit:
            return dict(report, status="unresolved", reason="face_limit")
        face = TopoDS.Face(iterator.Current())
        iterator.Next()
        bounds = swept_bounds(_bounds(face), motion)
        if box_separation(bounds, other) >= -TOL:
            continue
        depth, planar = _advancement(face, motion)
        if depth is not None and depth <= TOL:
            continue
        tool = _face_sweep(face, motion, planar, depth, bounds)
        report["planar_prisms" if planar else "curved_boxes"] += 1
        hit = _common(tool, fixed)
        if hit and planar:
            return dict(report, status="overlap", at="sweep", face_index=count,
                        prism_intersection_mm3=hit)
        if hit and curve_budget:
            checks, lower = _curve_clear(face, fixed, motion, curve_budget-report["curve_checks"])
            report["curve_checks"] += checks
            if lower is not None:
                report["separated_curves"].append(dict(face_index=count, lower_mm=lower))
                continue
        if hit:
            report["unresolved_faces"].append(count)
    if not count or report["unresolved_faces"]:
        return dict(report, status="unresolved")
    return dict(report, status="no_nominal_overlap")
