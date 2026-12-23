"""Build a solid independently from the resolved cuts, then reopen the trial STEP."""
import math

from .step_pair import _require_solid


def _solid(shape):
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    it = TopExp_Explorer(shape, TopAbs_SOLID)
    if not it.More():
        raise ValueError("empty seat")
    one = it.Current()
    it.Next()
    if it.More():
        raise ValueError("seat split by a cut")
    return _require_solid(one)


def _finish(shape, f):
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.BRepFilletAPI import BRepFilletAPI_MakeChamfer, BRepFilletAPI_MakeFillet
    from OCP.GeomAbs import GeomAbs_Line
    from OCP.TopAbs import TopAbs_EDGE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    op = (BRepFilletAPI_MakeChamfer if f["type"] == "chamfer" else BRepFilletAPI_MakeFillet)(shape)
    found = {}
    cast = getattr(TopoDS, "Edge_s", None) or TopoDS.Edge
    it = TopExp_Explorer(shape, TopAbs_EDGE)
    while it.More():
        edge = cast(it.Current())
        it.Next()
        curve = BRepAdaptor_Curve(edge)
        if curve.GetType() != GeomAbs_Line:
            continue
        mid = curve.Value((curve.FirstParameter()+curve.LastParameter())/2).Coord()
        for point in f["edge_points"]:
            if math.dist(mid, point) < 1e-6:
                if point in found and not found[point].IsSame(edge):
                    raise ValueError("ambiguous seat edge")
                found[point] = edge
    if len(found) != len(f["edge_points"]):
        raise ValueError("missing seat edge")
    for edge in found.values():
        op.Add(f["size"], edge)
    op.Build()
    if not op.IsDone():
        raise ValueError("cannot finish the selected seat edges")
    return _solid(op.Shape())
