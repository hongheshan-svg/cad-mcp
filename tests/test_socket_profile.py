import io
import math

import pytest

from cadmcp.learn.socket_head import socket_head
from cadmcp.learn.socket_profile import inspect_socket, measure_socket, read_socket
from cadmcp.learn.step_change import _difference
from cadmcp.learn.step_pair import _mounted

pytest.importorskip("OCP")


def _step(*shapes):
    from OCP.BRep import BRep_Builder
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from OCP.TopoDS import TopoDS_Compound

    group, builder = TopoDS_Compound(), BRep_Builder()
    builder.MakeCompound(group)
    for item in shapes:
        builder.Add(group, item)
    writer, stream = STEPControl_Writer(), io.BytesIO()
    assert writer.Transfer(group, STEPControl_AsIs) == IFSelect_RetDone
    assert writer.WriteStream(stream) == IFSelect_RetDone
    return stream.getvalue()


PARAMS = dict(diameter=5, length=12, head_diameter=8.5, head_height=5,
              head_chamfer=.22, tip_chamfer=.3, key_width=4, key_depth=2.5, key_point=1.15)


@pytest.mark.parametrize("bottom", ["clipped", "relieved"])
def test_clocked_tilted_profile(bottom):
    c, s = math.cos(.21), math.sin(.21)
    pose = [[.8*c, -.8*s, .6, 31], [s, c, 0, -21], [-.6*c, .6*s, .8, 13]]
    original = socket_head(**PARAMS, bottom=bottom)
    data = _step(_mounted(original, pose))
    solid, count = read_socket(data)
    assert count == 0
    result = measure_socket(solid, count)
    assert result == inspect_socket(data)
    assert result["bottom"] == bottom
    assert result["params"] == pytest.approx(PARAMS, abs=1e-8)
    assert result["sector_count"] == (6 if bottom == "relieved" else 0)
    sector_area = (math.pi/3 - math.sqrt(3)/2) * PARAMS["key_width"]**2
    assert result["sector_area_mm2"] == pytest.approx(sector_area if bottom == "relieved" else 0)
    assert result["thread_verified"] is False
    local = _mounted(solid, result["to_local"])
    assert _difference(original, local)["same_solid"]


def test_auxiliary_geometry_is_counted_separately():
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace
    from OCP.gp import gp_Dir, gp_Pln, gp_Pnt

    plane = gp_Pln(gp_Pnt(1, 1, 20), gp_Dir(0, 0, 1))
    face = BRepBuilderAPI_MakeFace(plane, -20, 20, -20, 20).Face()
    data = _step(socket_head(**PARAMS), face)
    result = inspect_socket(data)
    assert result["auxiliary_count"] == 1
    assert result["params"] == pytest.approx(PARAMS)
    with pytest.raises(ValueError):
        read_socket(_step(face))


def test_reject_ambiguous_or_unrecognized_input():
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox

    block = BRepPrimAPI_MakeBox(1, 2, 3).Shape()
    with pytest.raises(ValueError):
        read_socket(b"")
    with pytest.raises(ValueError):
        inspect_socket(_step(socket_head(**PARAMS), block))
    with pytest.raises(ValueError):
        inspect_socket(_step(block))
    with pytest.raises(ValueError):
        measure_socket(socket_head(**PARAMS), -1)


@pytest.mark.parametrize("missing", ["head_chamfer", "tip_chamfer"])
def test_reject_incomplete_chamfers(missing):
    with pytest.raises(ValueError):
        inspect_socket(_step(socket_head(**(PARAMS | {missing: 0}))))


def test_reject_non_45_degree_head_chamfer():
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    axis = gp_Ax2(gp_Pnt(0, 0, -13), gp_Dir(0, 0, 1))
    taper = BRepPrimAPI_MakeCone(axis, 12.9, 3.9, 18).Shape()
    modified = BRepAlgoAPI_Common(socket_head(**PARAMS), taper).Shape()
    with pytest.raises(ValueError, match="45-degree"):
        inspect_socket(_step(modified))


def test_reject_different_cone_angles():
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from cadmcp.learn.port_body import _cut

    axis = gp_Ax2(gp_Pnt(0, 0, PARAMS["head_height"] - 1.5), gp_Dir(0, 0, 1))
    entry = BRepPrimAPI_MakeCone(axis, 0, PARAMS["key_width"]/math.sqrt(3), 1.5).Shape()
    modified = _cut(socket_head(**PARAMS), entry)
    with pytest.raises(ValueError, match="incompatible socket"):
        inspect_socket(_step(modified))
