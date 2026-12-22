"""Section the restored members through one registered axis, keeping nominal thread overlap visible."""
import math

from .locator_walls import _items
from .pad_support import _area, _boolean


def _loops(face, x, y):
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.BRepTools import BRepTools_WireExplorer
    from OCP.GeomAbs import GeomAbs_Line
    from OCP.TopAbs import TopAbs_REVERSED, TopAbs_WIRE

    paths = []
    for wire in _items(face, TopAbs_WIRE, "Wire"):
        walk = BRepTools_WireExplorer(wire, face)
        path = []
        previous = None
        while walk.More():
            edge = walk.Current()
            curve = BRepAdaptor_Curve(edge)
            a, b = curve.FirstParameter(), curve.LastParameter()
            if edge.Orientation() == TopAbs_REVERSED:
                a, b = b, a
            steps = 1 if curve.GetType() == GeomAbs_Line else 72
            for i in range(steps+1):
                u, v, z = curve.Value(a+(b-a)*i/steps).Coord()
                if abs(v-y) > 1e-5:
                    raise ValueError("section edge outside axial plane")
                pt = (round(u-x, 7), round(z, 7))
                if not i and previous and math.dist(pt, previous) > 1e-5:
                    raise ValueError("interrupted section boundary")
                if i < steps:
                    path.append(pt)
                previous = pt
            walk.Next()
        if len(path) < 3 or math.dist(path[0], previous) > 1e-5:
            raise ValueError("incomplete section boundary")
        paths.append(path)
    return paths


def axial_section(restored, site):
    """Local X offset and absolute assembly Z. Curved sections are visual polylines only."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.TopAbs import TopAbs_FACE
    from OCP.gp import gp_Pnt

    x, y = site["axis_mm"]
    half = site["head_bore_mm"]*.85
    low = site["seat_z_mm"]-site["recess_mm"]
    high = site["seat_z_mm"]+site["grip_mm"]+site["tapped_thickness_mm"]+site["backing_thickness_mm"]
    wire = BRepBuilderAPI_MakePolygon()
    for u, z in ((-half, low-1), (half, low-1), (half, high+1), (-half, high+1)):
        wire.Add(gp_Pnt(x+u, y, z))
    wire.Close()
    plane = BRepBuilderAPI_MakeFace(wire.Wire()).Face()
    members = {}
    for name in ("clamped", "tapped", "backing", "screw1"):
        region = _boolean(BRepAlgoAPI_Common(plane, restored[name]))
        faces = [_loops(f, x, y) for f in _items(region, TopAbs_FACE, "Face")]
        if not faces or not all(faces) or _area(region) <= 0:
            raise ValueError("missing member in local section")
        members[name] = dict(area_mm2=_area(region), faces=faces)
    return dict(axis_mm=site["axis_mm"], half_width_mm=half, z_range_mm=[low, high], members=members,
                scope="first_axis_local_xz_preview", dimension_source=False)
