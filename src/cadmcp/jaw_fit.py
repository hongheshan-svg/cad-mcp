"""Derive mirrored trial jaws from the actual two-hole seats of a three-body gripper."""
import math
from typing import Annotated

from pydantic import Field

from .learn.step_pair import _bounds, _common
from .geom.brep import (
    each as _each,
)

Size = Annotated[float, Field(strict=True, ge=.001, le=10000, allow_inf_nan=False)]
EPS = 1e-6


def _mouths(face, diameter):
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.BRepTools import BRepTools
    from OCP.GeomAbs import GeomAbs_Circle
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_WIRE
    from OCP.TopoDS import TopoDS

    outer = BRepTools.OuterWire_s(face)
    for wire in _each(face, TopAbs_WIRE):
        if wire.IsSame(outer):
            continue
        center, angle = None, 0.
        for edge in _each(wire, TopAbs_EDGE):
            curve = BRepAdaptor_Curve(TopoDS.Edge(edge))
            if curve.GetType() != GeomAbs_Circle or abs(2*curve.Circle().Radius()-diameter) > EPS:
                break
            point = curve.Circle().Location().Coord()
            if center is not None and math.dist(center, point) > EPS:
                break
            center = point
            angle += curve.LastParameter()-curve.FirstParameter()
        else:
            if center is not None and abs(angle-math.tau) < EPS:
                yield center


def _seats(shape, sign, diameter):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from OCP.TopoDS import TopoDS

    for item in _each(shape, TopAbs_FACE):
        face = TopoDS.Face(item)
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Plane:
            continue
        normal = surface.Plane().Axis().Direction().Coord()
        direction = -sign if face.Orientation() == TopAbs_REVERSED else sign
        if math.dist(normal, (0, direction, 0)) > 1e-8:
            continue
        rims = sorted(_mouths(face, diameter))
        if len(rims) == 2 and abs(rims[0][2]-rims[1][2]) < EPS and rims[1][0]-rims[0][0] > diameter:
            yield face, rims


def _interface(solids, diameter):
    pair = []
    for sign in (-1, 1):
        # A through hole may expose identical rings on both sides of its
        # slider. Only an outward seat on a slider wholly on its side counts.
        options = [(i, face, rims) for i, s in enumerate(solids)
                   if min(sign*v[1] for v in _bounds(s)) >= -EPS
                   for face, rims in _seats(s, sign, diameter)]
        if len(options) != 1:
            raise ValueError("expected one unambiguous outward two-hole seat per slider")
        pair.append(options[0])
    (i, _, a), (j, _, b) = pair
    if i == j or any(math.dist((x, -y, z), point) > EPS for (x, y, z), point in zip(a, b)):
        raise ValueError("opposed slider holes must mirror about Y=0")
    tips = [_bounds(solids[k])[0][0] for k in (i, j)]
    if abs(tips[0]-tips[1]) > EPS or tips[0] >= a[0][0]:
        raise ValueError("expected aligned slider tips facing -X")
    return pair, round(tips[0], 6)


def _area(first, second):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    common = BRepAlgoAPI_Common(first, second)
    if not common.IsDone() or common.Shape().IsNull():
        raise ValueError("cannot measure common seat area")
    props = GProp_GProps()
    BRepGProp.SurfaceProperties_s(common.Shape(), props)
    area = props.Mass()
    if not math.isfinite(area) or area < 0:
        raise ValueError("invalid seat area")
    return area


def _audit(req, solids, pair, fingers):
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape

    rows = []
    for sign, (index, face, rims), finger in zip((-1, 1), pair, fingers, strict=True):
        nearest = BRepExtrema_DistShapeShape(finger, solids[index])
        if not nearest.IsDone() or not nearest.NbSolution():
            raise ValueError("cannot measure slider clearance")
        common = [_common(finger, solid) for solid in solids]
        issues = ["interference"] if any(common) else []
        seats = list(_seats(finger, -sign, req.clearance_mm))
        row = dict(issues=issues, side=sign, nearest_mm=nearest.Value(), overlap_mm3=common)
        if len(seats) != 1:
            issues.append("ambiguous_finger_seat")
        else:
            pad, holes = seats[0]
            error = max(math.hypot(u-x, w-z) for (x, _, z), (u, _, w) in zip(rims, holes))
            gap = sign*(holes[0][1]-rims[0][1])
            area = _area(face, pad) if abs(gap) <= EPS else 0.
            row.update(axis_error_mm=error, face_gap_mm=gap, shared_face_mm2=area)
            if error > EPS:
                issues.append("hole_alignment")
            if abs(gap) > EPS:
                issues.append("seat_gap")
            if area < req.support_mm2:
                issues.append("support_area")
        rows.append(row)
    overlap = _common(*fingers)
    return dict(sides=rows, finger_overlap_mm3=overlap,
                seated=not overlap and not any(r["issues"] for r in rows))
