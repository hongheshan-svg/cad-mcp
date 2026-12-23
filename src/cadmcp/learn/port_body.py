"""Reconstruct a turned body and review the connectivity of its nominal cuts."""
import math

from .step_pair import _require_solid


def _turned(origin, direction, stations):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeRevol
    from OCP.gp import gp_Ax1, gp_Dir, gp_Pnt

    polygon = BRepBuilderAPI_MakePolygon()
    previous = None
    for depth, radius in [(stations[0][0], 0), *stations, (stations[-1][0], 0)]:
        if previous == (depth, radius):
            continue
        x, y, z = (a+depth*b for a, b in zip(origin, direction))
        polygon.Add(gp_Pnt(x, y+radius, z))
        previous = depth, radius
    polygon.Close()
    face = BRepBuilderAPI_MakeFace(polygon.Wire()).Face()
    return BRepPrimAPI_MakeRevol(face, gp_Ax1(gp_Pnt(*origin), gp_Dir(*direction)), math.tau).Shape()


def _cut(stock, tool):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut

    op = BRepAlgoAPI_Cut(stock, tool)
    if not op.IsDone():
        raise ValueError("port subtraction failed")
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    it = TopExp_Explorer(op.Shape(), TopAbs_SOLID)
    if not it.More():
        raise ValueError("empty remaining body")
    result = it.Current()
    it.Next()
    if it.More():
        raise ValueError("split remaining body")
    return _require_solid(result)


def _residual(a, b):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    op = BRepAlgoAPI_Cut(a, b)
    if not op.IsDone() or op.Shape().IsNull() or not BRepCheck_Analyzer(op.Shape()).IsValid():
        raise ValueError("invalid difference")
    return TopExp_Explorer(op.Shape(), TopAbs_SOLID).More()
