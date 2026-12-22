"""Read flat seats at both ends of straight bores in a single STEP solid."""
import hashlib
import math

from .fastener_step import _cross, _dot, _sub, _walk
from .step_pair import _bounds, _mounted, _read

_EPS = 1e-5  # numerical tolerance, never a manufacturing allowance


def _distance(a, b):
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape

    query = BRepExtrema_DistShapeShape(a, b)
    if not query.IsDone() or not math.isfinite(query.Value()):
        raise ValueError("could not measure seat clearance")
    return query.Value()


def _surfaces(solid):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepTools import BRepTools
    from OCP.GeomAbs import GeomAbs_Cylinder, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_REVERSED, TopAbs_WIRE
    from OCP.TopoDS import TopoDS
    from .locator_walls import _profile

    ids = {}

    def key(edge):
        code = hash(edge)
        bucket = ids.setdefault(code, [])
        for index, other in enumerate(bucket):
            if other.IsSame(edge):
                return code, index
        bucket.append(edge)
        return code, len(bucket)-1

    rings, walls, owners = [], {}, {}
    for i, obj in enumerate(_walk(solid, TopAbs_FACE)):
        face = TopoDS.Face(obj)
        surf = BRepAdaptor_Surface(face)
        reverse = face.Orientation() == TopAbs_REVERSED
        if surf.GetType() == GeomAbs_Cylinder:
            cyl = surf.Cylinder()
            if reverse == cyl.Direct():  # inward-facing cylindrical surface
                walls[i] = face, cyl
                for e in _walk(face, TopAbs_EDGE):
                    owners[key(e)] = i
        elif surf.GetType() == GeomAbs_Plane:
            outer = BRepTools.OuterWire_s(face)
            wires = list(_walk(face, TopAbs_WIRE))
            if outer.IsNull() or len(wires) > 256:
                raise ValueError("unbounded seat or too many planar cutouts")
            for w in wires:
                if w.IsSame(outer):
                    continue
                profile = _profile(TopoDS.Wire(w))
                if profile and profile["kind"] == "round":
                    center, radius = profile["center_mm"], profile["width_mm"]/2
                    n = surf.Plane().Axis().Direction().Coord()
                    sign = -1 if reverse == surf.Plane().Direct() else 1
                    rings.append((center, radius, [sign*v for v in n], [key(e) for e in _walk(w, TopAbs_EDGE)],
                                  [(t, "outer" if t.IsSame(outer) else "cutout") for t in wires if not t.IsSame(w)]))
                    if len(rings) > 512:
                        raise ValueError("too many candidate seat rings")
    return rings, walls, owners


def _bore(solid, ends, faces, extents):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeVertex
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from ..jaw_pickup import _face_area
    from .step_axial_stock import _local_frame

    (a, r, na, _, _), (b, s, nb, _, _) = ends
    grip = math.dist(a, b)
    if grip <= _EPS or r <= _EPS or abs(r-s) > _EPS:
        return
    axis = [v/grip for v in _sub(b, a)]
    if math.dist(nb, axis) > 1e-7 or math.dist(na, [-v for v in axis]) > 1e-7:
        return
    for _, cyl in faces:
        if (abs(cyl.Radius()-r) > _EPS or math.hypot(*_cross(axis, cyl.Axis().Direction().Coord())) > 1e-7
                or math.hypot(*_cross(axis, _sub(cyl.Location().Coord(), a))) > _EPS):
            return
    # Split walls are common. A cross-drill or interrupted land cannot be
    # credited with a full bearing length.
    if not math.isclose(sum(_face_area(f) for f, _ in faces), math.tau*r*grip, rel_tol=1e-7):
        return
    direction = tuple(axis)
    if direction not in extents:
        frame = _local_frame(gp_Ax2(gp_Pnt(0., 0., 0.), gp_Dir(*axis)))
        extents[direction] = [p[2] for p in _bounds(_mounted(solid, frame))]
    lo, hi = extents[direction]
    start = _dot(a, axis)
    line = BRepBuilderAPI_MakeEdge(*[gp_Pnt(*(x+(v-start)*d for x, d in zip(a, axis)))
                                    for v in (lo-1., hi+1.)]).Edge()
    if _distance(line, solid) < r-_EPS:
        return
    seats = []
    for (center, _, normal, _, other), inset in zip(ends, (start-lo, hi-start-grip), strict=True):
        vertex = BRepBuilderAPI_MakeVertex(gp_Pnt(*center)).Vertex()
        # Every other boundary matters, including neighbouring holes and cutouts.
        reach, boundary = min((_distance(vertex, w), kind) for w, kind in other)
        if reach <= r+_EPS:
            return
        seats.append(dict(center_mm=center, outward=normal, land_diameter_mm=2*reach,
                          radial_band_mm=reach-r, inset_from_extent_mm=max(0., inset), limiting_boundary=boundary))
    return dict(bore_mm=2*r, grip_mm=grip, axial_extent_mm=hi-lo, ends=seats, wall_faces=len(faces))


def measure_mounting_seats(data, *, access=None, load=None):
    solid = _read(data)
    report = _measure(solid, hashlib.sha256(data).hexdigest())
    if access:
        from .seat_access import check_access

        report["access"] = check_access(solid, report, access, load)
    return report


def measure_device(data):
    from .seat_access import device_probe

    solid = _read(data)
    return _measure(solid, hashlib.sha256(data).hexdigest()), device_probe(solid)


def _measure(solid, digest):
    rings, walls, owners = _surfaces(solid)
    groups = {}
    for ring in rings:
        ids = frozenset(owners.get(e) for e in ring[3])
        if ids and None not in ids:
            groups.setdefault(ids, []).append(ring)
    rows, extents = [], {}
    for ids, ends in groups.items():
        if len(ends) == 2 and (row := _bore(solid, ends, [walls[i] for i in ids], extents)):
            rows.append(row)
    rows.sort(key=lambda b: (b["bore_mm"], b["ends"][0]["center_mm"]))
    report = dict(status="hold", sha256=digest, bores=rows,
                  planar_inner_rings=len(rings), unpaired_rings=len(rings)-2*len(rows),
                  production_release=False, purchase_authorized=False, motion_authorized=False,
                  pending=["physical_part_identity", "threads_and_tolerances", "bearing_strength",
                           "contact_and_tool_access", "unmeasured_features"])
    return report
