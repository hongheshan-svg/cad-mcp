"""Plate perimeter recovery and independent through-cut reconstruction."""
import base64
import hashlib
import math

from ..ir.stepped_plate import stepped_geometry
from ..stepped_joint import _rigid_matrix
from .bench_export import _roundtrip
from .channel_export import _solid
from .locator_walls import _items
from .slot_bridge import _box
from .step_access import _cylinder
from .step_change import _cut_shape, _difference
from .step_pair import _bounds, _mounted, _read, _volume
from .trial_plate import _slot_tool


def perimeter(board):
    """Read the unstepped planar face at Z=0 and one common rear milling level."""
    from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
    from OCP.BRepTools import BRepTools, BRepTools_WireExplorer
    from OCP.GeomAbs import GeomAbs_Circle, GeomAbs_Line, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED

    bottom, steps = [], []
    zmax = _bounds(board)[1][2]
    for face in _items(board, TopAbs_FACE, "Face"):
        if BRepAdaptor_Surface(face).GetType() != GeomAbs_Plane:
            continue
        lo, hi = _bounds(face)
        if hi[2]-lo[2] > 1e-6:
            continue
        if abs(lo[2]) < 1e-6:
            bottom.append(face)
        elif lo[2] < zmax-1e-6:
            steps.append((round(lo[2], 6), round(hi[1], 6)))
    if len(bottom) != 1 or len(set(steps)) != 1:
        raise ValueError("expected a full planar underside and one rear step level")
    face, = bottom
    wire = BRepTools_WireExplorer(BRepTools.OuterWire_s(face), face)
    points, rounds = [], {}
    while wire.More():
        edge = wire.Current()
        curve = BRepAdaptor_Curve(edge)
        a, b = curve.FirstParameter(), curve.LastParameter()
        if edge.Orientation() == TopAbs_REVERSED:
            a, b = b, a
        u, v = [curve.Value(t).Coord()[:2] for t in (a, b)]
        if curve.GetType() == GeomAbs_Line:
            points.append(tuple(round(k, 6) for k in u))
        elif curve.GetType() == GeomAbs_Circle and abs(abs(b-a)-math.pi/2) < 1e-6:
            arc = curve.Circle()
            center = arc.Location().Coord()
            # The following line starts at the other tangent point. Replace it below.
            corner = tuple(round(u[i]+v[i]-center[i], 6) for i in (0, 1))
            rounds[tuple(round(k, 6) for k in v)] = (corner, round(arc.Radius(), 6))
        else:
            raise ValueError("expected a straight perimeter with optional quarter rounds")
        wire.Next()
    if not 3 <= len(points) <= 128 or not set(rounds) <= set(points):
        raise ValueError("invalid or unsupported plate perimeter")
    return [rounds.get(p, (p, 0.)) for p in points], steps[0]


def _blank(points, rounds, thickness):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.gp import gp_Pnt, gp_Vec

    wire = BRepBuilderAPI_MakePolygon()
    for point in points:
        wire.Add(gp_Pnt(*point, 0.))
    wire.Close()
    face = BRepBuilderAPI_MakeFace(wire.Wire()).Face()
    body = BRepPrimAPI_MakePrism(face, gp_Vec(0., 0., thickness)).Shape()
    return _round_edges(body, rounds, thickness)


def _round_edges(body, rounds, thickness):
    from OCP.BRepFilletAPI import BRepFilletAPI_MakeFillet
    from OCP.TopAbs import TopAbs_EDGE

    if not rounds:
        return body
    op = BRepFilletAPI_MakeFillet(body)
    pending = dict(rounds)
    for edge in _items(body, TopAbs_EDGE, "Edge"):
        lo, hi = _bounds(edge)
        for point, radius in list(pending.items()):
            if math.dist((*lo, *hi), (*point, 0., *point, thickness)) < 1e-6:
                op.Add(radius, edge)
                del pending[point]
    if pending:
        raise ValueError("unresolved perimeter round")
    return _solid(op.Shape())


def _slot(a, b, r, thickness):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakeWire
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.GC import GC_MakeArcOfCircle
    from OCP.gp import gp_Pnt, gp_Vec

    angle = math.atan2(b[1]-a[1], b[0]-a[0])
    dx, dy = r*math.cos(angle), r*math.sin(angle)
    wire = BRepBuilderAPI_MakeWire()
    for (x, y), (u, v), sign in ((a, b, -1), (b, a, 1)):
        first = gp_Pnt(x-sign*dy, y+sign*dx, -1.)
        mid = gp_Pnt(x+sign*dx, y+sign*dy, -1.)
        last = gp_Pnt(x+sign*dy, y-sign*dx, -1.)
        wire.Add(BRepBuilderAPI_MakeEdge(GC_MakeArcOfCircle(first, mid, last).Value()).Edge())
        wire.Add(BRepBuilderAPI_MakeEdge(last, gp_Pnt(u+sign*dy, v-sign*dx, -1.)).Edge())
    face = BRepBuilderAPI_MakeFace(wire.Wire()).Face()
    return BRepPrimAPI_MakePrism(face, gp_Vec(0., 0., thickness+2)).Shape()


def export_stepped_plate(p, source=None, *, source_to_part=None):
    if p.base_type != "extrude" or p.bosses or not p.profile:
        raise ValueError("expected an extruded stepped plate")
    data = stepped_geometry(p.profile, p.thickness, p.pockets, p.holes, p.finishes)
    if not data or not math.isclose(p.volume_mm3, data["volume"], abs_tol=1e-6, rel_tol=1e-10):
        raise ValueError("unsupported plate cuts or inconsistent volume")
    if source_to_part is not None:
        if source is None:
            raise ValueError("source registration requires STEP bytes")
        _rigid_matrix(source_to_part)
    reference = _read(source) if source is not None else None
    if source_to_part is not None:
        reference = _mounted(reference, source_to_part[:3])
    t, box = p.thickness, p.bbox
    body = _blank(p.profile.outline, data["rounds"], t)
    step = _box(box.xmin-1, box.xmax+1, box.ymin-1, data["split"], -1., data["lower"])
    body = _solid(_cut_shape(body, step))
    for u, v, radius in data["cuts"]:
        tool = (_slot(u, v, radius, t) if u != v else
                _cylinder((*u, 0.), (0., 0., 1.), radius, -1., t+1))
        body = _solid(_cut_shape(body, tool))
    slot = None
    if pk := data["relief"]:
        d = pk["profile"].data
        x, y = d["center"]
        half = (d["length"]-d["width"])/2
        r = d["width"]/2
        body = _solid(_cut_shape(body, _slot_tool((x, y-half, y+half, r, pk["depth"]), t)))
        slot = dict(root_center_mm=(x, y-half), radius_mm=r, width_mm=2*r, depth_mm=pk["depth"])
    restored, raw = _roundtrip({"Plate": body})
    saved = restored["Plate"]
    volume = _volume(saved)
    if (not math.isclose(volume, p.volume_mm3, rel_tol=1e-9, abs_tol=1e-6)
            or not _difference(body, saved)["same_solid"]):
        raise ValueError("stepped plate differs after STEP roundtrip")
    difference = _difference(reference, saved) if reference is not None else None
    return dict(scope="stepped_plate", passed=difference is None or difference["same_solid"],
                source_checked=source is not None, source_to_part=source_to_part,
                source_sha256=hashlib.sha256(source).hexdigest() if source is not None else None,
                difference=difference, volume_mm3=volume, bounds_mm=_bounds(saved),
                step_depth_mm=data["lower"], shoulder_y_mm=data["split"], slot=slot,
                through_count=len(data["cuts"]), round_count=len(data["rounds"]),
                step_base64=base64.b64encode(raw).decode("ascii"), sha256=hashlib.sha256(raw).hexdigest(),
                native_verified=False, production_release=False)
