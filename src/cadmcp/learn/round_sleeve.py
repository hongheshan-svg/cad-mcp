"""Recognize a complete straight annular sleeve on a digest-bound STEP solid."""
import hashlib
import io
import math

from ..jaw_pickup import _face_area
from .channel_export import _solid
from .locator_walls import _items
from .round_section import _at
from .step_change import _cut_shape, _difference
from .step_pair import _require_solid, _volume_center


_EPS = 1e-6


def _inspect(body):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.GeomAbs import GeomAbs_Cylinder, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE
    from OCP.gp import gp_Ax2, gp_Lin, gp_Vec

    cylinders, planes = [], []
    for face in _items(body, TopAbs_FACE, "Face"):
        s = BRepAdaptor_Surface(face)
        if s.GetType() == GeomAbs_Cylinder:
            cylinders.append((s.Cylinder(), _face_area(face)))
        elif s.GetType() == GeomAbs_Plane:
            planes.append((s.Plane(), _face_area(face)))
        else:
            raise ValueError("unexpected sleeve surface")
    if len(cylinders) < 2 or len(planes) < 2:
        raise ValueError("expected a hollow cylinder with two flat ends")

    refs = [c for c, _ in cylinders]
    outer = max(refs, key=lambda c: c.Radius())
    ro, ri = outer.Radius(), min(c.Radius() for c in refs)
    axis = outer.Axis()
    line = gp_Lin(axis)
    direction = axis.Direction()
    if max(direction.Coord(), key=abs) < 0:
        direction.Reverse()
    v = gp_Vec(direction)
    if ri <= _EPS or ro-ri <= 2*_EPS:
        raise ValueError("expected two distinct sleeve radii")
    area = [0., 0., 0., 0.]
    for c, surface in cylinders:
        if not direction.IsParallel(c.Axis().Direction(), 1e-9) or line.Distance(c.Location()) > _EPS:
            raise ValueError("non-coaxial sleeve wall")
        if abs(c.Radius()-ro) <= _EPS:
            area[0] += surface
        elif abs(c.Radius()-ri) <= _EPS:
            area[1] += surface
        else:
            raise ValueError("stepped sleeve wall")

    stations = []
    for plane, surface in planes:
        normal = plane.Axis().Direction()
        if not direction.IsParallel(normal, 1e-9):
            raise ValueError("sleeve end is not square to the axis")
        n = gp_Vec(normal)
        z = gp_Vec(axis.Location(), plane.Location()).Dot(n)/v.Dot(n)
        stations.append((z, surface))
    lo, hi = min(stations)[0], max(stations)[0]
    length = hi-lo
    if length <= 2*_EPS:
        raise ValueError("invalid sleeve length")
    for z, surface in stations:
        if min(z-lo, hi-z) > _EPS:
            raise ValueError("intermediate face in sleeve")
        area[2 if z-lo < hi-z else 3] += surface
    end_area = math.pi*(ro-ri)*(ro+ri)
    target = [math.tau*ro*length, math.tau*ri*length, end_area, end_area]
    if not all(math.isclose(a, t, abs_tol=_EPS, rel_tol=1e-8) for a, t in zip(area, target)):
        raise ValueError("incomplete sleeve wall or end")
    origin = axis.Location().Translated(v*lo)
    end = origin.Translated(v*length)
    volume, center = _volume_center(body)
    if (not math.isclose(volume, end_area*length, abs_tol=_EPS, rel_tol=1e-8)
            or math.dist(center, origin.Translated(v*(length/2)).Coord()) > _EPS):
        raise ValueError("sleeve volume or centre mismatch")

    # Rebuild independently over the full axial distance. Include both directed
    # differences so matching sections or compensating material cannot suffice.
    stock = BRepPrimAPI_MakeCylinder(gp_Ax2(origin, direction), ro, length).Shape()
    drill = BRepPrimAPI_MakeCylinder(gp_Ax2(origin.Translated(-v), direction), ri, length+2).Shape()
    difference = _difference(_solid(_cut_shape(stock, drill)), body)
    if not difference["same_solid"]:
        raise ValueError("material differs from a straight annular sleeve")
    return dict(outer_mm=2*ro, inner_mm=2*ri, wall_mm=ro-ri, length_mm=length,
                volume_mm3=volume, expected_mm3=end_area*length,
                direction=list(direction.Coord()), origin_mm=list(origin.Coord()), end_mm=list(end.Coord()),
                cylindrical_faces=len(cylinders), planar_faces=len(planes), difference=difference,
                whole_length_verified=True, stock_verified=False, production_release=False)


def inspect_sleeve(data: bytes, sha256: str, solid_index: int) -> dict:
    """Inspect one zero-based occurrence in the same traversal as round_section.sample."""
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_Reader
    from OCP.TopAbs import TopAbs_SOLID

    if not isinstance(data, bytes) or not data or hashlib.sha256(data).hexdigest() != sha256:
        raise ValueError("STEP content changed")
    if type(solid_index) is not int or not 0 <= solid_index <= 100000:
        raise ValueError("invalid STEP solid index")
    try:
        reader = STEPControl_Reader()
        if reader.ReadStream("sleeve.step", io.BytesIO(data)) != IFSelect_RetDone or reader.TransferRoots() < 1:
            raise ValueError("cannot transfer STEP geometry")
        body = _at(_items(reader.OneShape(), TopAbs_SOLID, "Solid"), solid_index)
        result = _inspect(_require_solid(body))
    except (RuntimeError, ArithmeticError) as exc:
        raise ValueError("unable to establish complete sleeve geometry") from exc
    return dict(step_sha256=sha256, solid_index=solid_index, **result)
