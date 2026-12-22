"""Measure the proposed bearing ring against faces of the supplied single solid."""
import math

from ..jaw_pickup import _face_area
from .locator_walls import _items
from .step_pair import _read


def measure_ring(q, data, depth):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakeWire
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.gp import gp_Ax2, gp_Circ, gp_Dir, gp_Pnt
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED

    axis = "XYZ".index(q.outward[-1])
    sign = 1 if q.outward[0] == "+" else -1
    center = list(q.axis_center_mm)
    center[axis] += sign*(q.flat_offset_mm-depth)
    frame = gp_Ax2(gp_Pnt(*center), gp_Dir(*(sign*int(i == axis) for i in range(3))))

    def rim(radius):
        return BRepBuilderAPI_MakeWire(BRepBuilderAPI_MakeEdge(gp_Circ(frame, radius)).Edge()).Wire()

    ring = BRepBuilderAPI_MakeFace(rim(q.outer_radius_mm), True)
    hole = rim(q.inner_radius_mm)
    hole.Reverse()
    ring.Add(hole)
    annulus = ring.Face()
    area = math.pi*(q.outer_radius_mm**2-q.inner_radius_mm**2)
    if not math.isclose(_face_area(annulus), area, rel_tol=1e-8):
        raise ValueError("invalid shoulder ring")
    contact = 0.
    for face in _items(_read(data), TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Plane:
            continue
        plane = surface.Plane()
        normal = plane.Axis().Direction().Coord()[axis]
        if (face.Orientation() == TopAbs_REVERSED) == plane.Direct():
            normal *= -1
        if normal*sign < 1-1e-12 or plane.Distance(frame.Location()) > 1e-6:
            continue
        op = BRepAlgoAPI_Common(annulus, face)
        if not op.IsDone() or op.Shape().IsNull():
            raise ValueError("indeterminate shoulder intersection")
        contact += sum(_face_area(f) for f in _items(op.Shape(), TopAbs_FACE, "Face"))
    if contact > area+1e-6:
        raise ValueError("excess shoulder area")
    return dict(center_mm=center, ring_mm2=area, supported_mm2=contact,
                unsupported_mm2=max(0., area-contact), full_area=abs(area-contact) <= 1e-6)
