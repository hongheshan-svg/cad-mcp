"""Recognize sharp-shouldered socket screws from STEP geometry, in mm."""
import io
import math
from typing import TYPE_CHECKING

from .locator_walls import _items
from .pad_support import _area
from .socket_cap import measure_socket_cap
from .step_pair import _mounted, _require_solid

if TYPE_CHECKING:
    from OCP.TopoDS import TopoDS_Shape


def read_socket(data: bytes) -> tuple["TopoDS_Shape", int]:
    """Read a single solid in its original frame and count loose surface/curve items."""
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_Reader
    from OCP.TopAbs import TopAbs_COMPOUND, TopAbs_COMPSOLID, TopAbs_SOLID
    from OCP.TopoDS import TopoDS_Iterator

    if not isinstance(data, bytes) or not data:
        raise ValueError("expected STEP bytes")
    reader = STEPControl_Reader()
    if reader.ReadStream("socket.step", io.BytesIO(data)) != IFSelect_RetDone:
        raise ValueError("failed to read socket STEP")
    roots = reader.NbRootsForTransfer()
    if not roots or reader.TransferRoots() != roots:
        raise ValueError("incomplete socket STEP transfer")
    pending = [reader.OneShape()]
    solid, auxiliary_count = None, 0
    while pending:
        item = pending.pop()
        if item.IsNull():
            raise ValueError("empty STEP item")
        kind = item.ShapeType()
        if kind in (TopAbs_COMPOUND, TopAbs_COMPSOLID):
            children = TopoDS_Iterator(item)
            if not children.More():
                raise ValueError("empty STEP compound")
            while children.More():
                pending.append(children.Value())
                children.Next()
        elif kind == TopAbs_SOLID:
            if solid is not None:
                raise ValueError("expected a single socket screw solid")
            solid = _require_solid(item)
        else:
            auxiliary_count += 1
    if solid is None:
        raise ValueError("missing socket screw solid")
    return solid, auxiliary_count


def _to_local(cap):
    # The cap inspection frame points down the shank. Flip Z and clock the
    # nearest hex corner onto +X, rotating the translation column as well.
    x, y, z = cap["frame"]
    angle = math.remainder(cap["hex_normal_rad"] - math.pi / 6, math.pi / 3)
    c, s = math.cos(angle), math.sin(angle)
    return [[c*a + s*b for a, b in zip(x, y)],
            [s*a - c*b for a, b in zip(x, y)], [-v for v in z]]


def measure_socket(solid, auxiliary_count: int) -> dict:
    """Measure the supported two-bevel, two-cone profile without inferring threads."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cone, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from OCP.gp import gp_Pnt

    if type(auxiliary_count) is not int or auxiliary_count < 0:
        raise ValueError("invalid auxiliary item count")
    cap = measure_socket_cap(_require_solid(solid))
    matrix = _to_local(cap)
    local = _mounted(solid, matrix)
    height, length = cap["head_height_mm"], cap["length_mm"]
    head, shank = cap["head_diameter_mm"]/2, cap["shank_mm"]/2
    # The conservative straight interval from cap inspection excludes trim
    # uncertainty. Recover corner depth and full flat width from the surfaces.
    inner, outer, widths, sectors = set(), set(), [], []
    for face in _items(local, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() == GeomAbs_Cone:
            cone = surface.Cone()
            group = inner if face.Orientation() == TopAbs_REVERSED else outer
            group.add((round(cone.Apex().Z(), 10), round(abs(cone.SemiAngle()), 10)))
        elif surface.GetType() == GeomAbs_Plane:
            plane = surface.Plane()
            if abs(plane.Axis().Direction().Z()) < 1e-8:
                widths.append(2 * plane.Distance(gp_Pnt(0, 0, 0)))
            elif 1e-6 < plane.Location().Z() < height - 1e-6:
                sectors.append(_area(face))

    if len(outer) != 2 or len(inner) != 2:
        raise ValueError("expected head and tip bevels and two socket cones")
    (tip_apex, tip_angle), (head_apex, head_angle) = sorted(outer)
    tip_chamfer = round(tip_apex + length + shank, 9)
    head_chamfer = round(height + head - head_apex, 9)
    if (any(abs(a - math.pi/4) > 1e-8 for a in (tip_angle, head_angle))
            or abs(tip_chamfer - cap["tip_chamfer_mm"]) > 1e-6
            or not 0 < tip_chamfer < min(length, shank)):
        raise ValueError("expected two 45-degree chamfers")

    (point_z, point_angle), (entry_z, entry_angle) = sorted(inner)
    width = round(math.fsum(widths)/len(widths), 10)
    corner = width / math.sqrt(3)
    point = round(height - entry_z, 10)
    depth = round(entry_z - point_z, 10)
    if (abs(point_angle - entry_angle) > 1e-8
            or abs(point * math.tan(point_angle) - corner) > 1e-6
            or not 0 < head_chamfer < min(height, head - corner)
            or not 0 < depth < height - point):
        raise ValueError("incompatible socket opening, point or head rim")
    sector_area = (math.pi/6 - math.sqrt(3)/4) * corner**2
    if (len(sectors) != (6 if cap["floor_ledges"] else 0)
            or any(abs(a - sector_area) > math.tau*corner*cap["trim_error_mm"] for a in sectors)):
        raise ValueError("irregular socket floor sectors")

    params = dict(diameter=2*shank, length=length, head_diameter=2*head, head_height=height,
                  head_chamfer=head_chamfer, tip_chamfer=tip_chamfer, key_width=width,
                  key_depth=depth, key_point=point)
    return dict(params=params, bottom="relieved" if sectors else "clipped",
                to_local=matrix, auxiliary_count=auxiliary_count,
                sector_count=len(sectors), sector_area_mm2=math.fsum(sectors),
                trim_error_mm=cap["trim_error_mm"], thread_verified=False)


def inspect_socket(data: bytes) -> dict:
    """Identify one socket screw from geometry alone. Auxiliary items are excluded."""
    return measure_socket(*read_socket(data))
