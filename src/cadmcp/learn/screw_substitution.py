"""Trial replacement on the measured bearing planes of a saved assembly."""
import math


from ..stepped_joint import _dot
from .step_pair import _bounds, _cross, _mounted
from .step_scene import EPS


def _area(shape):
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    props = GProp_GProps()
    BRepGProp.SurfaceProperties_s(shape, props)
    area = props.Mass()
    if not math.isfinite(area) or area < 0:
        raise ValueError("invalid surface area")
    return area


def _datum(solid):
    """A full planar annulus with two concentric rims. The outward normal points to the tip."""
    from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Circle, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_REVERSED
    from .locator_walls import _items

    options = []
    for face in _items(solid, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Plane:
            continue
        curves = [BRepAdaptor_Curve(e) for e in _items(face, TopAbs_EDGE, "Edge")]
        if not curves or any(c.GetType() != GeomAbs_Circle for c in curves):
            continue
        center = curves[0].Circle().Location().Coord()
        if any(math.dist(center, c.Circle().Location().Coord()) > EPS for c in curves):
            continue
        small, large = min(c.Circle().Radius() for c in curves), max(c.Circle().Radius() for c in curves)
        if small <= EPS or large-small <= EPS or abs(_area(face)-math.pi*(large**2-small**2)) > EPS:
            continue
        if any(min(abs(c.Circle().Radius()-r) for r in (small, large)) > EPS for c in curves):
            continue
        if any(abs(sum(c.LastParameter()-c.FirstParameter() for c in curves
                       if abs(c.Circle().Radius()-r) < EPS)-math.tau) > EPS for r in (small, large)):
            continue
        normal = surface.Plane().Axis().Direction().Coord()
        if face.Orientation() == TopAbs_REVERSED:
            normal = tuple(-v for v in normal)
        ref = min(range(3), key=lambda k: abs(normal[k]))
        direction = [float(i == ref)-normal[ref]*normal[i] for i in range(3)]
        x = [v/math.hypot(*direction) for v in direction]
        frame = [[*a, -_dot(a, center)] for a in (x, _cross(normal, x), normal)]
        options.append((frame, small, large, face))
    if len(options) != 1:
        raise ValueError("expected one complete annular bearing face")
    return options[0]


def _bands(shape, internal):
    """Join split coaxial cylindrical patches only for a complete, unbroken wall."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from .locator_walls import _items

    groups = {}
    for face in _items(shape, TopAbs_FACE, "Face"):
        surf = BRepAdaptor_Surface(face)
        if surf.GetType() != GeomAbs_Cylinder or (face.Orientation() == TopAbs_REVERSED) != internal:
            continue
        cyl = surf.Cylinder()
        if (math.hypot(*cyl.Location().Coord()[:2]) > EPS
                or math.hypot(*cyl.Axis().Direction().Coord()[:2]) > 1e-8):
            continue
        low, high = _bounds(face)
        key = tuple(round(t, 6) for t in (cyl.Radius(), low[2], high[2]))
        groups[key] = groups.get(key, 0.) + _area(face)
    complete = sorted((a, b, r) for (r, a, b), area in groups.items()
                      if abs(area-math.tau*r*(b-a)) <= EPS and b-a > EPS)
    # A second cut can leave a seam at the old depth. Both sides must
    # independently cover the full circumference before joining the intervals.
    joined = []
    for a, b, r in complete:
        if joined and joined[-1][1:] == (a, r):
            joined[-1] = (joined[-1][0], b, r)
        else:
            joined.append((a, b, r))
    return joined


def _measure(shape):
    frame, inner, outer, face = _datum(shape)
    local = _mounted(shape, frame)
    lo, hi = _bounds(local)
    bands = _bands(local, False)
    if len(bands) != 2:
        raise ValueError("expected cylindrical head and shank")
    (start, shoulder, head), (root, end, rod) = bands
    if (abs(head-outer) > EPS or abs(shoulder) > EPS or root < -EPS or rod > inner+EPS
            or max(abs(abs(v)-outer) for v in (*lo[:2], *hi[:2])) > EPS
            or not (lo[2] <= start+EPS < 0 and end <= hi[2]+EPS)):
        raise ValueError("inconsistent screw axis or bearing plane")
    return frame, face, dict(head_diameter_mm=2*head, head_height_mm=-lo[2], root_mm=2*inner,
                             shank_mm=2*rod, length_mm=hi[2], straight_mm=[root, end])


def _align(source, target):
    """Compose inverse(target) with source, both world-to-seat rigid transforms."""
    return [[sum(target[k][i]*(source[k][j]-(target[k][3] if j == 3 else 0.)) for k in range(3))
             for j in range(4)] for i in range(3)]
