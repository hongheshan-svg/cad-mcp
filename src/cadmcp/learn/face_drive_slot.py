"""Measure a straight, diametral driver slot opening through the +X face."""
import math

from ..jaw_contact import _patch
from .locator_walls import _items
from .pad_support import _area
from .slot_bridge import _box
from .step_pair import _bounds, _common, _mounted, _require_solid

_EPS = 1e-5


def _planes(solid, direction):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED

    for face in _items(solid, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Plane:
            continue
        plane = surface.Plane()
        sign = -1 if plane.Direct() == (face.Orientation() == TopAbs_REVERSED) else 1
        if math.dist(direction, [v*sign for v in plane.Axis().Direction().Coord()]) <= 1e-8:
            yield face, plane.Location().Coord()


def _lines(face):
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.GeomAbs import GeomAbs_Line
    from OCP.TopAbs import TopAbs_EDGE

    for edge in _items(face, TopAbs_EDGE, "Edge"):
        c = BRepAdaptor_Curve(edge)
        if c.GetType() == GeomAbs_Line:
            yield edge, c.Value(c.FirstParameter()).Coord(), c.Value(c.LastParameter()).Coord()


def _floor(face, x, pilot):
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.GeomAbs import GeomAbs_Circle, GeomAbs_Line
    from OCP.TopAbs import TopAbs_EDGE

    radii = []
    for edge in _items(face, TopAbs_EDGE, "Edge"):
        curve = BRepAdaptor_Curve(edge)
        if curve.GetType() == GeomAbs_Line:
            continue
        if curve.GetType() != GeomAbs_Circle or math.dist(curve.Circle().Location().Coord(), (x, 0., 0.)) > _EPS:
            raise ValueError("expected coaxial circular slot floor edges")
        radii.append(curve.Circle().Radius())
    if not radii or abs(min(radii)-pilot) > _EPS or max(radii) <= pilot+_EPS:
        raise ValueError("slot does not extend from the registered pilot to the outer rim")
    radius = max(radii)
    lines = list(_lines(face))
    if len(lines) != 2:
        raise ValueError("expected two straight edges of slot floor")
    half = abs(lines[0][1][2])
    if not _EPS < half < pilot-_EPS:
        raise ValueError("expected positive slot narrower than pilot")
    sign = 1 if lines[0][1][1] > 0 else -1
    start, end = (math.sqrt(r*r-half*half) for r in (pilot, radius))
    edges = {}
    for edge, a, b in lines:
        side = 1 if a[2] > 0 else -1
        if (side in edges or max(abs(p[2]-side*half) for p in (a, b)) > _EPS
                or math.dist(sorted([sign*a[1], sign*b[1]]), [start, end]) > _EPS):
            raise ValueError("off-center or interrupted slot floor")
        edges[side] = edge

    def strip(r):
        return half*math.sqrt(r*r-half*half)+r*r*math.asin(half/r)

    if not math.isclose(_area(face), strip(radius)-strip(pilot), rel_tol=1e-6, abs_tol=1e-6):
        raise ValueError("incomplete slot floor")
    return sign, half, start, end, edges


def _side(solid, ends, edge, sign, side, start, end):
    """Require the same wall to share a floor edge and an actual end-face edge."""
    from OCP.TopAbs import TopAbs_EDGE

    for face, _ in _planes(solid, (0., 0., -side)):
        if not any(e.IsSame(edge) for e in _items(face, TopAbs_EDGE, "Edge")):
            continue
        for line, a, b in _lines(face):
            if max(abs(a[0]-end), abs(b[0]-end)) > _EPS:
                continue
            near, far = sorted((sign*a[1], sign*b[1]))
            if (abs(near-start) <= _EPS and far > start
                    and any(line.IsSame(e) for f in ends for e in _items(f, TopAbs_EDGE, "Edge"))):
                return face, far
    raise ValueError("missing full-depth slot side or open end")


def _support(face, sign, side, half, lo, hi, floor, end):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.gp import gp_Pnt

    polygon = BRepBuilderAPI_MakePolygon()
    for x, r in [(floor, lo), (end, lo), (end, hi), (floor, hi)]:
        polygon.Add(gp_Pnt(x, sign*r, side*half))
    polygon.Close()
    rectangle = BRepBuilderAPI_MakeFace(polygon.Wire()).Face()
    measured = _patch([face], [rectangle])["area_mm2"]
    if not math.isclose(measured, (end-floor)*(hi-lo), rel_tol=1e-7, abs_tol=1e-6):
        raise ValueError("interrupted slot side contact")


def measure_face_slot(nut, axis_mm, pilot_mm=6.8):
    """Return full-width radial reaches, before shaft/tool and tolerance allowances."""
    from .step_access import _cylinder

    _require_solid(nut)
    if (not isinstance(axis_mm, (list, tuple)) or len(axis_mm) != 2
            or not all(type(v) in (int, float) and math.isfinite(v) for v in (*axis_mm, pilot_mm))
            or pilot_mm <= 0):
        raise ValueError("expected a finite YZ axis and positive pilot diameter")
    y, z = axis_mm
    pilot = pilot_mm/2
    end = max(x for _, (x, _, _) in _planes(nut, (1., 0., 0.)))
    floors = [(f, x) for f, (x, _, _) in _planes(nut, (1., 0., 0.)) if x < end-_EPS]
    if len(floors) != 2 or abs(floors[0][1]-floors[1][1]) > _EPS or abs(_bounds(nut)[1][0]-end) > _EPS:
        raise ValueError("expected two open slot floors at the same depth")
    first, floor = floors[0]
    lines = list(_lines(first))
    if not lines:
        raise ValueError("missing slot edges")
    _, a, b = lines[0]
    angle = math.degrees(math.atan2(b[2]-a[2], b[1]-a[1])) % 180.
    if 180.-angle < 1e-9:
        angle = 0.
    c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    local = _mounted(nut, [[1, 0, 0, 0], [0, c, s, -c*y-s*z], [0, -s, c, s*y-c*z]], copy=False)
    planes = list(_planes(local, (1., 0., 0.)))
    ends = [f for f, (x, _, _) in planes if abs(x-end) <= _EPS]
    rows = [_floor(f, floor, pilot) for f, (x, _, _) in planes if abs(x-floor) <= _EPS]
    if sorted(r[0] for r in rows) != [-1, 1] or abs(rows[0][1]-rows[1][1]) > _EPS:
        raise ValueError("expected opposite collinear slots of the same width")
    arms = []
    for sign, half, start, far, edges in sorted(rows):
        walls = {k: _side(local, ends, edge, sign, k, start, end) for k, edge in edges.items()}
        reach = min(far, *(v[1] for v in walls.values()))
        if reach <= pilot+_EPS:
            raise ValueError("no usable radial reach")
        for k, (face, _) in walls.items():
            _support(face, sign, k, half, pilot, reach, floor, end)
        arms.append(dict(sign=sign, radius_mm=[pilot, reach], floor_radius_mm=[pilot, far]))
    half = min(r[1] for r in rows)
    lo, hi = _bounds(local)
    if (_common(local, _box(floor, end+1., lo[1]-1., hi[1]+1., -half, half))
            or _common(local, _cylinder((0., 0., 0.), (1., 0., 0.), pilot, lo[0]-1., end+1.))):
        raise ValueError("obstructed slot or pilot")
    return dict(width_mm=2*half, end_x_mm=end, floor_x_mm=floor, depth_mm=end-floor, angle_deg=angle,
                axis_mm=list(axis_mm), pilot_mm=pilot_mm, arms=arms,
                usable_radius_mm=[pilot, min(a["radius_mm"][1] for a in arms)])
