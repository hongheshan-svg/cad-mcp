"""Read closed locator profiles and check their complete swept walls on mounted STEP solids."""
import math

from .pad_support import _area

_TOL = 1e-5


def _items(shape, kind, name):
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    cast = getattr(TopoDS, name+"_s", None) or getattr(TopoDS, name)
    exp = TopExp_Explorer(shape, kind)
    while exp.More():
        yield cast(exp.Current())
        exp.Next()


def _profile(wire):
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace
    from OCP.GeomAbs import GeomAbs_Circle, GeomAbs_Line
    from OCP.TopAbs import TopAbs_EDGE

    centers, turns, lines = [], [], []
    radius = None
    for edge in _items(wire, TopAbs_EDGE, "Edge"):
        curve = BRepAdaptor_Curve(edge)
        start, end = curve.FirstParameter(), curve.LastParameter()
        if curve.GetType() == GeomAbs_Line:
            lines.append((curve.Value(start).Coord(), curve.Value(end).Coord()))
            continue
        if curve.GetType() != GeomAbs_Circle:
            return None
        circle = curve.Circle()
        center = circle.Location().Coord()
        if radius is not None and abs(circle.Radius()-radius) > _TOL:
            return None
        radius = circle.Radius()
        for i, other in enumerate(centers):
            if math.dist(center, other) <= _TOL:
                turns[i] += end-start
                break
        else:
            centers.append(center)
            turns.append(end-start)
    if len(centers) == 1 and not lines and abs(turns[0]-math.tau) < 1e-7:
        span = 0.
    elif len(centers) == 2 and len(lines) == 2 and all(abs(t-math.pi) < 1e-7 for t in turns):
        span = math.dist(*centers)
        if span < _TOL or any(abs(math.dist(*line)-span) > _TOL for line in lines):
            return None
    else:
        return None
    area = math.pi*radius**2+2*radius*span
    if not math.isclose(_area(BRepBuilderAPI_MakeFace(wire).Face()), area, abs_tol=1e-6):
        return None
    return dict(kind="slot" if span else "round", width_mm=2*radius, end_centers_mm=centers,
                center_mm=[sum(col)/len(centers) for col in zip(*centers)])
