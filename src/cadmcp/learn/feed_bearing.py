"""Static, unilateral support from coplanar opposing faces in a drive frame (+X up)."""
import math

from ..stepped_joint import _numbers
from ..support_envelope import _hull, _point
from .channel_export import _solid
from .locator_walls import _items
from .pad_support import _area, _boolean
from .step_pair import _bounds, _common, _volume_center
from .translation import _gap


_PLANE = 1e-9
_GUARD = 1e-6


def _faces(body, sign):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_FORWARD, TopAbs_REVERSED

    for face in _items(body, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Plane or face.Orientation() not in (TopAbs_FORWARD, TopAbs_REVERSED):
            continue
        plane = surface.Plane()
        normal = -sign if (face.Orientation() == TopAbs_REVERSED) == plane.Direct() else sign
        if math.dist(plane.Axis().Direction().Coord(), (normal, 0., 0.)) <= 1e-12:
            yield plane.Location().X(), face


def _patches(product, support):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.TopAbs import TopAbs_FACE

    pads = list(_faces(support, 1))
    for level, bottom in _faces(product, -1):
        for x, pad in pads:
            if abs(x-level) > _PLANE:
                continue
            common = _boolean(BRepAlgoAPI_Common(bottom, pad))
            for patch in _items(common, TopAbs_FACE, "Face"):
                area = _area(patch)
                if area > _GUARD**2:
                    yield level, patch, area


def _boundary(face):
    """Samples are on the outer wire, so the polygon hull is an inner bound."""
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.BRepTools import BRepTools
    from OCP.GeomAbs import GeomAbs_Circle, GeomAbs_Line
    from OCP.TopAbs import TopAbs_EDGE

    wire = BRepTools.OuterWire_s(face)
    if wire.IsNull():
        return None
    points, error = [], 0.
    for edge in _items(wire, TopAbs_EDGE, "Edge"):
        curve = BRepAdaptor_Curve(edge)
        a, b = curve.FirstParameter(), curve.LastParameter()
        if curve.GetType() == GeomAbs_Line:
            count = 1
        elif curve.GetType() == GeomAbs_Circle:
            count = max(1, math.ceil(abs(b-a)*256/math.tau))
            sagitta = curve.Circle().Radius()*(1-math.cos((b-a)/(2*count)))
            error = max(error, sagitta)
        else:
            return None
        points.extend(curve.Value(a+(b-a)*i/count).Coord()[1:] for i in range(count+1))
    return (points, error) if points else None


def _margin(hull, center, errors):
    """Minimise the inward signed distance on the entire rectangular error set."""
    rows = []
    for a, b in zip(hull, hull[1:]+hull[:1]):
        dy, dz = b[0]-a[0], b[1]-a[1]
        length = math.hypot(dy, dz)
        ny, nz = -dz/length, dy/length
        low = [p-math.copysign(e, n) for p, e, n in zip(center, errors, (ny, nz), strict=True)]
        distance = math.fsum((ny*(low[0]-a[0]), nz*(low[1]-a[1])))
        rows.append((distance, [a, b], low))
    return min(rows, key=lambda row: row[0])


def inspect_bearing(product, support, center_mm, error_yz_mm) -> dict:
    """Test gravity projection only. No credit for friction, curved seats or edge contact."""
    center = list(_numbers(center_mm, 3)[1:])
    errors = list(_numbers(error_yz_mm, 2))
    if min(errors) < 0:
        raise ValueError("expected nonnegative Y and Z center uncertainties")
    product, support = _solid(product), _solid(support)
    for body in (product, support):
        _volume_center(body)
    overlap = max(_common(product, support), _common(support, product))
    result = dict(status="unresolved", supported=False, reason=None, overlap_mm3=overlap,
                  center_yz_mm=center, error_yz_mm=errors, area_mm2=0., patches=[], hull_yz_mm=[],
                  margin_mm=None, limiting_edge_yz_mm=None, numerical_guard_mm=_GUARD,
                  scope="static_gravity_projection_only", production_release=False, motion_authorized=False)
    if overlap:
        return dict(result, status="blocked", reason="penetration")
    distance = _gap(product, support)
    result["gap_mm"] = distance
    if distance > _PLANE:
        return dict(result, status="blocked", reason="separated")
    vertices, levels, error = set(), [], 0.
    for x, patch, area in _patches(product, support):
        result["patches"].append(dict(x_mm=x, area_mm2=area, bounds_mm=_bounds(patch)))
        result["area_mm2"] += area
        levels.append(x)
        boundary = _boundary(patch)
        if not boundary:
            return dict(result, reason="unsupported_patch_boundary")
        points, sagitta = boundary
        error = max(error, sagitta)
        vertices.update(points)
    if not levels:
        return dict(result, reason="no_planar_contact")
    if max(levels)-min(levels) > _PLANE:
        return dict(result, reason="multiple_contact_levels")
    if len(vertices) < 3:
        return dict(result, reason="degenerate_contact")
    hull = _hull({p: _point(p) for p in vertices})
    if len(hull) < 3:
        return dict(result, reason="degenerate_contact")
    margin, edge, corner = _margin(hull, center, errors)
    result.update(hull_yz_mm=hull, margin_mm=margin, limiting_edge_yz_mm=edge,
                  limiting_center_yz_mm=corner, chord_error_mm=error)
    if margin < -error-_GUARD:
        return dict(result, status="blocked", reason="outside_support_hull")
    if margin <= _GUARD:
        return dict(result, reason="support_boundary")
    return dict(result, status="supported", supported=True)
