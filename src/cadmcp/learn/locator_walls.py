"""Read closed locator profiles and check their complete swept walls on mounted STEP solids."""
import math

from ..locator_envelope import locator_pair
from .pad_support import _area, _boolean
from .step_pair import _bounds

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


def _matches(row, pin, diameter):
    a, b = row["end_centers_mm"][0], row["end_centers_mm"][-1]
    axis = [y-x for x, y in zip(a, b)]
    distance = math.dist(a, b)
    u = sum((p-x)*v for p, x, v in zip(pin, a, axis))/distance**2 if distance else 0.
    nearest = [x+v*max(0., min(1., u)) for x, v in zip(a, axis)]
    return math.dist(pin, nearest) <= (row["width_mm"]-diameter)/2+_TOL


def measure_locators(solid, probes, diameter, limits):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.BRepTools import BRepTools
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_WIRE, TopAbs_SHELL
    from OCP.gp import gp_Vec

    if len(probes) != 2:
        raise ValueError("locator review requires two registered pin sites")
    z = probes[0]["center_mm"][2]
    mouths = []
    for face in _items(solid, TopAbs_FACE, "Face"):
        if BRepAdaptor_Surface(face).GetType() != GeomAbs_Plane:
            continue
        if any(abs(pt[2]-z) > _TOL for pt in _bounds(face)):
            continue
        outer = BRepTools.OuterWire_s(face)
        for wire in _items(face, TopAbs_WIRE, "Wire"):
            if not wire.IsSame(outer) and (profile := _profile(wire)):
                mouths.append((profile, wire))
    shells = list(_items(solid, TopAbs_SHELL, "Shell"))
    if len(shells) != 1:
        raise ValueError("expected one continuous carrier shell")
    rows = []
    for probe in probes:
        pin, depth = probe["center_mm"], probe["depth_mm"]
        hits = [(row, wire) for row, wire in mouths if _matches(row, pin, diameter)]
        if len(hits) != 1:
            raise ValueError("locator opening missing or ambiguous")
        row, wire = hits[0]
        sleeve = BRepPrimAPI_MakePrism(wire, gp_Vec(0, 0, depth)).Shape()
        expected = _area(sleeve)
        covered = _area(_boolean(BRepAlgoAPI_Common(shells[0], sleeve)))
        if expected <= 0 or not math.isclose(expected, covered, abs_tol=1e-5, rel_tol=1e-7):
            raise ValueError("locator straight wall incomplete over measured depth")
        rows.append(dict(row, probe=probe.get("name"), pin_mm=pin, depth_mm=depth, wall_area_mm2=covered))
    return locator_pair(rows, limits)
