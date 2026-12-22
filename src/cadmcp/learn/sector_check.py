"""Independent integral and planar-section checks for a finite negative-X revolution."""
import math

from ..ir.profile_clearance import segment_distance
from .locator_walls import _items
from .pad_support import _area
from .step_pair import _bounds, _require_solid

_EPS = 1e-5


def _sides(points):
    return list(zip(points, points[1:]+points[:1]))


def _profile(outline, radius, degrees):
    def finite(v):
        return type(v) in (int, float) and -1e7 <= v <= 1e7

    if (not finite(degrees) or not 0 < degrees <= 90 or not finite(radius) or radius <= 0
            or not isinstance(outline, (list, tuple)) or not 3 <= len(outline) <= 256
            or any(not isinstance(p, (list, tuple)) or len(p) != 2 or not all(map(finite, p))
                   or radius+p[1] <= 0 for p in outline)):
        raise ValueError("invalid sector parameters")
    points = [tuple(p) for p in outline]
    edges = _sides(points)
    for i, (a, b) in enumerate(edges):
        if math.dist(a, b) < _EPS:
            raise ValueError("degenerate profile edge")
        for j in range(i+2, len(edges)):
            if not i and j == len(edges)-1:
                continue
            if segment_distance(a, b, *edges[j]) < _EPS:
                raise ValueError("non-simple profile")
    return points


def _expected(points, r, angle):
    # Signed triangles about a local origin avoid cancellation in offset
    # profiles. Their first and second moments integrate the Jacobian r+y.
    x0, y0 = points[0]
    local = [(x-x0, y-y0) for x, y in points]
    triangles = [(x, y, u, v, x*v-y*u) for (x, y), (u, v) in _sides(local)]
    area = math.fsum(c for x, y, u, v, c in triangles)/2
    if abs(area) < _EPS**2:
        raise ValueError("zero profile area")
    mx = math.fsum((x+u)*c for x, y, u, v, c in triangles)/6
    my = math.fsum((y+v)*c for x, y, u, v, c in triangles)/6
    mxy = math.fsum((2*x*y+x*v+u*y+2*u*v)*c for x, y, u, v, c in triangles)/24
    myy = math.fsum((y*y+y*v+v*v)*c for x, y, u, v, c in triangles)/12
    radius = r+y0
    radial = radius*area+my
    radial2 = radius**2*area+2*radius*my+myy
    volume = abs(radial)*angle
    centroid = [x0+(radius*mx+mxy)/radial, radial2/radial*math.sin(angle)/angle-r,
                -radial2/radial*2*math.sin(angle/2)**2/angle]
    xs, ys = zip(*points)
    bounds = [[min(xs), (r+min(ys))*math.cos(angle)-r, -(r+max(ys))*math.sin(angle)],
              [max(xs), max(ys), 0.]]
    walls = math.fsum(math.dist(a, b)*(r+(a[1]+b[1])/2) for a, b in _sides(points))
    return dict(volume_mm3=volume, centroid_mm=centroid, first_moment_mm4=[v*volume for v in centroid],
                bounds_mm=bounds, section_area_mm2=abs(area), surface_mm2=2*abs(area)+walls*angle)


def _measure(shape):
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(shape, props, 1e-10, True, False)
    volume, center = props.Mass(), list(props.CentreOfMass().Coord())
    bounds = [list(pt) for pt in _bounds(shape)]
    first = [v*volume for v in center]
    if volume <= 0 or not all(map(math.isfinite, [volume, *center, *first, *bounds[0], *bounds[1]])):
        raise ValueError("invalid solid properties")
    return dict(volume_mm3=volume, centroid_mm=center, first_moment_mm4=first,
                bounds_mm=bounds, surface_mm2=_area(shape))


def _corners(points):
    # Accept collinear edge splits, but retain every turn and its adjacency.
    return [p for i, p in enumerate(points)
            if segment_distance(p, p, points[i-1], points[(i+1) % len(points)]) > 1e-7]


def _same_loop(points, actual):
    expected, found = _corners(points), _corners(actual)
    if len(expected) < 3 or len(expected) != len(found):
        return False
    start = min(range(len(found)), key=lambda i: math.dist(expected[0], found[i]))
    return any(all(math.dist(p, found[(start+sign*i) % len(found)]) <= _EPS
                   for i, p in enumerate(expected)) for sign in (1, -1))


def _section(shape, points, r, angle, expected_area):
    from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
    from OCP.BRepTools import BRepTools_WireExplorer
    from OCP.GeomAbs import GeomAbs_Line, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_REVERSED, TopAbs_WIRE

    c, s = math.cos(angle), math.sin(angle)
    outward = (0., -s, -c) if angle else (0., 0., 1.)
    faces = []
    for face in _items(shape, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Plane:
            continue
        plane = surface.Plane()
        sign = -1 if face.Orientation() == TopAbs_REVERSED else 1
        normal = [sign*v for v in plane.Axis().Direction().Coord()]
        _, y, z = plane.Location().Coord()
        if math.dist(normal, outward) <= 1e-7 and abs((y+r)*s+z*c) <= _EPS:
            faces.append(face)
    row = dict(matched=False, face_count=len(faces))
    if len(faces) != 1:
        return row
    face, = faces
    row["area_mm2"] = _area(face)
    wires = list(_items(face, TopAbs_WIRE, "Wire"))
    if len(wires) != 1:
        return row
    walk = BRepTools_WireExplorer(wires[0], face)
    loop = []
    while walk.More():
        edge = walk.Current()
        curve = BRepAdaptor_Curve(edge)
        if curve.GetType() != GeomAbs_Line:
            return row
        u = curve.LastParameter() if edge.Orientation() == TopAbs_REVERSED else curve.FirstParameter()
        x, y, z = curve.Value(u).Coord()
        if abs((y+r)*s+z*c) > _EPS:
            return row
        loop.append((x, (y+r)*c-z*s-r))
        walk.Next()
    row.update(outline_mm=loop, matched=(
        len(loop) == sum(1 for _ in _items(face, TopAbs_EDGE, "Edge")) and _same_loop(points, loop)
        and math.isclose(row["area_mm2"], expected_area, rel_tol=1e-8, abs_tol=_EPS)))
    return row


def check_sector(shape, outline, radius_mm, angle_deg):
    """Verify one solid against an open XY vertex list swept toward negative Z."""
    issues = []
    report = dict(passed=False, issues=issues, ends={}, production_release=False)
    try:
        points = _profile(outline, radius_mm, angle_deg)
        angle = math.radians(angle_deg)
        expected = report["expected"] = _expected(points, radius_mm, angle)
    except (ValueError, ArithmeticError):
        issues.append("invalid_profile")
        return report
    try:
        solid = _require_solid(shape)
        measured = report["measured"] = _measure(solid)
        for key in ("volume_mm3", "surface_mm2"):
            if not math.isclose(expected[key], measured[key], rel_tol=1e-8, abs_tol=_EPS):
                issues.append(key)
        if math.dist(expected["centroid_mm"], measured["centroid_mm"]) > _EPS:
            issues.append("centroid_mm")
        if math.dist(expected["first_moment_mm4"], measured["first_moment_mm4"]) > _EPS*expected["volume_mm3"]:
            issues.append("first_moment_mm4")
        if any(math.dist(a, b) > _EPS for a, b in zip(expected["bounds_mm"], measured["bounds_mm"])):
            issues.append("bounds_mm")
        for label, position in (("start", 0.), ("end", angle)):
            end = report["ends"][label] = _section(solid, points, radius_mm, position, expected["section_area_mm2"])
            if not end["matched"]:
                issues.append(label+"_profile")
    except (ValueError, RuntimeError, AttributeError):
        issues.append("invalid_solid")
    report["passed"] = not issues
    return report
