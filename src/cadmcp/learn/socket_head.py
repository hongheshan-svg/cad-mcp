"""Parametric socket-head screw with a nominal unthreaded shank."""
import math

from .port_body import _cut, _turned


def socket_head(diameter, length, head_diameter, head_height, *,
                head_chamfer, tip_chamfer, key_width, key_depth, key_point, bottom="clipped"):
    """Return one OCP solid in mm, with the bearing face at Z=0 and tip at -length.

    Chamfers are 45-degree leg lengths (zero omits the chamfer). The hexagon
    has a corner on +X and width across flats. At its corners the socket is
    key_depth deep. Its conical bottom extends key_point farther to the axis.
    The mouth is countersunk to the corner circle with the same cone angle.
    A relieved bottom retains the full drill cone below the six flat ends.
    """
    if bottom not in ("clipped", "relieved"):
        raise ValueError("unsupported socket bottom")
    dimensions = (diameter, length, head_diameter, head_height, key_width, key_depth, key_point)
    for value in (*dimensions, head_chamfer, tip_chamfer):
        if type(value) not in (int, float) or not 0 <= value <= 1e5:
            raise ValueError("expected finite dimensions in mm, between 0 and 100000")
    if min(dimensions) < 1e-5 or any(0 < c < 1e-5 for c in (head_chamfer, tip_chamfer)):
        raise ValueError("dimensions must reach 0.00001 mm except omitted chamfers")

    shank = diameter / 2
    head = head_diameter / 2
    corner = key_width / math.sqrt(3)
    apex = head_height - key_depth - key_point
    if head - shank < 1e-5:
        raise ValueError("head needs a bearing shoulder")
    if min(shank, length) - tip_chamfer < 1e-5:
        raise ValueError("tip chamfer consumes the shank")
    if min(head_height, head - corner) - head_chamfer < 1e-5:
        raise ValueError("head chamfer or socket leaves no rim")
    if apex < 1e-5:
        raise ValueError("socket point must stay inside the head")

    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone, BRepPrimAPI_MakePrism
    from OCP.TopoDS import TopoDS
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt, gp_Vec

    blank = _turned((0, 0, 0), (0, 0, 1), [
        (-length, shank - tip_chamfer), (-length + tip_chamfer, shank),
        (0, shank), (0, head), (head_height - head_chamfer, head),
        (head_height, head - head_chamfer),
    ])
    polygon = BRepBuilderAPI_MakePolygon()
    for i in range(6):
        angle = math.tau * i / 6
        polygon.Add(gp_Pnt(corner * math.cos(angle), corner * math.sin(angle), apex))
    polygon.Close()
    face = BRepBuilderAPI_MakeFace(polygon.Wire()).Face()
    prism = BRepPrimAPI_MakePrism(face, gp_Vec(0, 0, key_depth + key_point)).Shape()

    def cone(height):
        axis = gp_Ax2(gp_Pnt(0, 0, head_height - height), gp_Dir(0, 0, 1))
        return BRepPrimAPI_MakeCone(axis, 0, corner * height / key_point, height).Shape()

    # Clipping the drill point against the flats preserves their curved ends.
    pocket = BRepAlgoAPI_Common(prism, cone(key_depth + key_point))
    if not pocket.IsDone():
        raise ValueError("failed to trim socket point")
    screw = _cut(_cut(blank, pocket.Shape()), cone(key_point))
    if bottom == "relieved":
        point = gp_Ax2(gp_Pnt(0, 0, apex), gp_Dir(0, 0, 1))
        screw = _cut(screw, BRepPrimAPI_MakeCone(point, 0, corner, key_point).Shape())
    cast = getattr(TopoDS, "Solid_s", None) or TopoDS.Solid
    return cast(screw)


def catalog_step(item, socket):
    """Serialize a single solid, keeping the catalog bearing face at the origin."""
    _, height, head, _ = item.revolve[0]
    start, _, diameter = item.threads[0]
    return socket_step(socket_head(diameter, -start, head, height, **socket))


def socket_step(shape):
    """Reopen a single solid and verify both Boolean differences before reuse."""
    from .step_change import _difference
    from .step_pair import _read, _write_step

    data = _write_step(shape)
    if not _difference(shape, _read(data))["same_solid"]:
        raise ValueError("catalog STEP differs from socket-head geometry")
    return data
