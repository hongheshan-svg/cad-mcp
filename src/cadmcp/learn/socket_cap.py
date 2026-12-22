"""Read a simplified sharp-shoulder socket cap. The physical fillet remains unknown."""
import math

from ..stepped_joint import _dot
from .screw_substitution import _bands
from .step_pair import _bounds, _cross, _mounted


def _frame(body):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from .locator_walls import _items

    # Some translators write the rim as splines. Use the actual cylinder
    # surfaces and their trims, then check both complete walls in this frame.
    spans = {}
    for face in _items(body, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Cylinder or face.Orientation() == TopAbs_REVERSED:
            continue
        cylinder = surface.Cylinder()
        center = cylinder.Location().Coord()
        axis = cylinder.Axis().Direction().Coord()
        ends = [tuple(a+t*b for a, b in zip(center, axis)) for t in
                (surface.FirstVParameter(), surface.LastVParameter())]
        spans.setdefault(round(cylinder.Radius(), 6), []).extend(ends)
    if len(spans) != 2:
        raise ValueError("expected two external cylinder radii")
    rod, head = sorted(spans)
    direction = [b-a for a, b in zip(*spans[rod][:2])]

    # Only the axial extremes can meet at the shoulder. Avoid pairing all
    # patches when an exporter splits both cylinders into many strips.
    def extremes(points):
        def project(point):
            return _dot(point, direction)
        return min(points, key=project), max(points, key=project)

    head_ends, rod_ends = extremes(spans[head]), extremes(spans[rod])
    origin, gap = min(((a, math.dist(a, b)) for a in head_ends for b in rod_ends),
                      key=lambda v: v[1])
    end = max(spans[rod], key=lambda b: math.dist(origin, b))
    length = math.dist(origin, end)
    if gap > 1e-6 or length <= 1e-6:
        raise ValueError("expected a continuous sharp shoulder")
    z = [(b-a)/length for a, b in zip(origin, end)]
    ref = min(range(3), key=lambda i: abs(z[i]))
    x = [int(i == ref)-z[ref]*v for i, v in enumerate(z)]
    x = [v/math.hypot(*x) for v in x]
    return [[*axis, -_dot(axis, origin)] for axis in (x, _cross(z, x), z)]


def _check_rims(face, rod, head):
    # The exported trim can be a spline even when the wall is an exact cylinder.
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.TopAbs import TopAbs_EDGE
    from .locator_walls import _items

    radii = set()
    for edge in _items(face, TopAbs_EDGE, "Edge"):
        c = BRepAdaptor_Curve(edge)
        start, end = c.FirstParameter(), c.LastParameter()
        samples = [math.hypot(*c.Value(start+(end-start)*i/64).Coord()[:2]) for i in range(65)]
        radius = min((rod, head), key=lambda r: abs(samples[0]-r))
        if any(abs(r-radius) > 1e-5 for r in samples):
            raise ValueError("unexpected shoulder boundary")
        radii.add(radius)
    if radii != {rod, head}:
        raise ValueError("incomplete shoulder rims")


def measure_socket_cap(body):
    """Bound the full hex interval between the entry and bottom cones."""
    from OCP.BRep import BRep_Tool
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps
    from OCP.GeomAbs import GeomAbs_Cone, GeomAbs_Cylinder, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_REVERSED
    from .locator_walls import _items

    frame = _frame(body)
    local = _mounted(body, frame)
    # A fitted spline can end slightly short of its analytic conic. Charge
    # that uncertainty to both ends of the usable interval; never extend it.
    error = max(1e-6, max(BRep_Tool.Tolerance_s(e) for e in _items(local, TopAbs_EDGE, "Edge")))
    if not math.isfinite(error) or error > .001:
        raise ValueError("socket trim uncertainty exceeds supported precision")
    (start, shoulder, head), (root, end, rod) = _bands(local, False)
    lo, hi = _bounds(local)
    top, tip = round(lo[2], 6), round(hi[2], 6)
    if (abs(shoulder) > 1e-6 or abs(root) > 1e-6 or not top < start < 0 < end < tip
            or not 0 < rod < head or max(abs(abs(v)-head) for v in (*lo[:2], *hi[:2])) > 1e-6):
        raise ValueError("invalid cap and shank extents")
    walls, floors, cones = [], {}, set()
    for face in _items(local, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        kind = surface.GetType()
        if kind == GeomAbs_Cylinder and face.Orientation() != TopAbs_REVERSED:
            continue
        a, b = _bounds(face)
        if kind == GeomAbs_Cone:
            cone = surface.Cone()
            apex = cone.Apex().Coord()
            if math.hypot(*apex[:2]) > 1e-6 or math.hypot(*cone.Axis().Direction().Coord()[:2]) > 1e-8:
                raise ValueError("off-axis cone")
            if face.Orientation() == TopAbs_REVERSED:
                cones.add((round(apex[2]-top, 8), round(abs(cone.SemiAngle()), 10)))
            elif not (b[2] <= start+1e-6 or a[2] >= end-1e-6):
                raise ValueError("unexpected external bevel")
            continue
        if kind != GeomAbs_Plane:
            raise ValueError("unexpected cap surface")
        plane = surface.Plane()
        n = plane.Axis().Direction().Coord()
        if abs(n[2]) > 1-1e-10:
            level = round(plane.Location().Z(), 6)
            if level == 0:
                _check_rims(face, rod, head)
            props = GProp_GProps()
            BRepGProp.SurfaceProperties_s(face, props, 1e-9)
            floors[level] = floors.get(level, 0.) + props.Mass()
        elif abs(n[2]) < 1e-8:
            distance = _dot(n, plane.Location().Coord())
            angle = math.atan2(n[1]*distance, n[0]*distance)
            walls.append((angle, abs(distance), a[2]-top, b[2]-top))
        else:
            raise ValueError("inclined socket wall")
    ledges = set(floors)-{top, 0., tip}
    if (len(walls) != 6 or not {top, 0., tip} <= set(floors) or len(ledges) > 1 or len(cones) != 2
            or abs(floors[0.] - math.pi*(head**2-rod**2)) > math.tau*(head+rod)*1e-5):
        raise ValueError("expected six socket walls, two socket cones and a full shoulder")
    walls.sort()
    flat = walls[0][1]
    for i, (angle, distance, a, b) in enumerate(walls):
        if (abs(distance-flat) > 1e-6 or abs(angle-walls[0][0]-i*math.pi/3) > 1e-6
                or abs(a) > 1e-6 or b >= -top):
            raise ValueError("irregular or interrupted internal hex")
    (entry, alpha), (bottom, beta) = sorted(cones)
    corner = 2*flat/math.sqrt(3)
    first = entry-flat/math.tan(alpha)
    last = bottom-corner/math.tan(beta)
    if ledges:
        # A conical drill point can meet the hex at its corners, leaving a
        # planar crescent beyond each flat. Verify both the axial and area evidence.
        level, = ledges
        area = (math.pi-3*math.sqrt(3)/2)*corner**2
        if (abs(level-top-last) > error+1e-6 or
                abs(floors[level]-area) > math.tau*corner*(error+1e-6)):
            raise ValueError("unverified socket floor ledges")
    wall_end = last if ledges else bottom-flat/math.tan(beta)
    if (not 0 < first < last < bottom < -top or not 0 < corner < head
            or abs(entry*math.tan(alpha)-corner) > 1e-6
            or any(abs(b-wall_end) > error+1e-6 for _, _, _, b in walls)
            or first+2*error >= last):
        raise ValueError("socket cones differ from hex transitions")
    return dict(head_diameter_mm=2*head, head_height_mm=-top, length_mm=tip,
                shank_mm=2*rod, tip_chamfer_mm=round(tip-end, 6),
                socket_flats_mm=round(2*flat, 6), straight_start_mm=math.ceil((first+error)*1e6)/1e6,
                straight_end_mm=math.floor((last-error)*1e6)/1e6, frame=frame, trim_error_mm=error,
                hex_normal_rad=walls[0][0], floor_ledges=bool(ledges),
                root_mm=None, thread_verified=False, simplified=True)
