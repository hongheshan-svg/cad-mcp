"""Recover a round plate with opposing recesses and a rectangular group of four seats."""
import math
from itertools import product

from ..traverse_trial import _walls
from .locator_walls import _items
from .step_pair import _bounds, _mounted, _require_solid

EPS = 1e-5


def _register(body):
    # Choose a right-handed frame. The larger centre bore opens upwards.
    outer = [(i, wall) for i in range(3) for wall in _walls(body, i, inner=False)]
    if len(outer) != 1:
        raise ValueError("expect a single complete outer cylinder")
    i, (a, b, diameter, _, _) = outer[0]
    bores = [w for w in _walls(body, i) if math.dist(w[:2], (a, b)) < EPS]
    if len(bores) != 2:
        raise ValueError("expect two central bore walls")
    inner, seat = sorted(bores, key=lambda w: w[2])
    sign = 1 if seat[3] > inner[3] else -1
    lo, hi = _bounds(body)
    transverse = [j for j in range(3) if j != i]

    def row(j, scale, center):
        return [*(scale if k == j else 0 for k in range(3)), -scale*center]

    frame = [row(transverse[0], 1, a), row(transverse[1], sign*(-1 if i == 1 else 1), b),
             row(i, sign, lo[i] if sign == 1 else hi[i])]
    return _mounted(body, frame), frame, diameter, round(hi[i]-lo[i], 6)


def extract(body):
    aligned, frame, od, height = _register(body)
    walls = _walls(aligned, 2)
    axis = sorted((w for w in walls if math.hypot(*w[:2]) < EPS), key=lambda w: w[2])
    if len(walls) != 10 or len(axis) != 2:
        raise ValueError("require central step and four opposing counterbores")
    (_, _, bore, c, end), (_, _, seat, floor, last) = axis
    if c <= EPS or max(abs(height-last-c), abs(floor-end-c)) > EPS:
        raise ValueError("expected matching bore and shoulder chamfers")
    holes = [w for w in walls if w not in axis]
    pilot, head = min(w[2] for w in holes), max(w[2] for w in holes)
    drop = min(w[4] for w in holes)
    sx, sy = (abs(x) for x in holes[0][:2])
    if min(sx, sy) <= EPS or head-pilot <= EPS:
        raise ValueError("invalid pattern")
    for x, y in product((-sx, sx), (-sy, sy)):
        for d, start, finish in [(head, 0, drop), (pilot, drop, height)]:
            if not any(math.dist(w, (x, y, d, start, finish)) < EPS for w in holes):
                raise ValueError("mounting pattern or counterbore direction mismatch")
    params = dict(Outer=od, Height=height, Bore=bore, Socket=seat, SocketDepth=round(height-floor, 6),
                  Pilot=pilot, Head=head, HeadDepth=drop, PitchX=2*sx, PitchY=2*sy, EdgeC=c)
    return aligned, frame, params


def replay(model):
    """Use the resolved hole faces, world positions and individual edge selections."""
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepFilletAPI import BRepFilletAPI_MakeChamfer
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.GeomAbs import GeomAbs_Circle
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_SOLID

    shape = BRepPrimAPI_MakeCylinder(model.bbox.xmax, model.thickness).Shape()
    for group in model.holes:
        for hole in group.instances:
            axis = gp_Ax2(gp_Pnt(*hole.xyz), gp_Dir(*[-v for v in hole.normal]))
            for diameter, depth in ((group.drill, group.depth), group.cbore):
                bit = BRepPrimAPI_MakeCylinder(axis, diameter/2, depth).Shape()
                cut = BRepAlgoAPI_Cut(shape, bit)
                if not cut.IsDone():
                    raise ValueError("flange cut failed")
                shape, = _items(cut.Shape(), TopAbs_SOLID, "Solid")
    for finish in model.finishes:
        if finish.get("arc_count") != len(finish["edge_points"]):
            raise ValueError("flange chamfers require explicit circular edges")
        rims = []
        for edge in _items(shape, TopAbs_EDGE, "Edge"):
            curve = BRepAdaptor_Curve(edge)
            if curve.GetType() == GeomAbs_Circle:
                circle = curve.Circle()
                x, y, z = circle.Location().Coord()
                if math.hypot(x, y) < EPS:
                    rims.append((circle.Radius(), z, edge))
        chamfer = BRepFilletAPI_MakeChamfer(shape)
        for x, y, z in finish["edge_points"]:
            matches = [e for radius, at, e in rims
                       if abs(at-z) < EPS and abs(math.hypot(x, y)-radius) < EPS]
            if not matches or not all(e.IsSame(matches[0]) for e in matches):
                raise ValueError("expected one unambiguous circular rim")
            chamfer.Add(finish["size"], matches[0])
        chamfer.Build()
        if not chamfer.IsDone():
            raise ValueError("flange chamfer failed")
        shape, = _items(chamfer.Shape(), TopAbs_SOLID, "Solid")
    return _require_solid(shape)


def compare(source, rebuilt):
    """Require empty cuts in both directions and independently compare volumes."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.TopAbs import TopAbs_SOLID
    from .step_pair import _volume

    def residual(a, b):
        op = BRepAlgoAPI_Cut(a, b)
        if not op.IsDone() or op.Shape().IsNull() or not BRepCheck_Analyzer(op.Shape()).IsValid():
            raise ValueError("could not verify flange difference")
        return [_volume(s) for s in _items(op.Shape(), TopAbs_SOLID, "Solid")]

    a, b = _volume(source), _volume(rebuilt)
    left, right = residual(source, rebuilt), residual(rebuilt, source)
    volume_match = min(a, b) > 0 and math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-8)
    return dict(source_mm3=a, rebuilt_mm3=b, volume_delta_mm3=b-a, volume_match=volume_match,
                source_only_mm3=left, rebuilt_only_mm3=right, matched=volume_match and not left and not right)
