"""Review-only planar cuts through a pair of STEP distance witnesses."""
import math


def _dot(a, b):
    return sum(x*y for x, y in zip(a, b))


def _normal_to(axis, v):
    projection = _dot(axis, v)
    vec = [x-projection*y for x, y in zip(axis, v)]
    length = math.hypot(*vec)
    return [x/length for x in vec]


def _frame(points):
    a, b = points
    dist = math.dist(a, b)
    direction = [(y-x)/dist for x, y in zip(a, b)]
    axes = [[1., 0., 0.], [0., 1., 0.], [0., 0., 1.]]
    # Prefer an assembly principal plane when the witnesses share a coordinate.
    i = next((i for i, x in enumerate(direction) if abs(x) < 1e-8),
             min(range(3), key=lambda j: abs(direction[j])))
    n = _normal_to(axes[i], direction)
    u = _normal_to(axes[(i+1) % 3], n)
    v = [n[j-2]*u[j-1]-n[j-1]*u[j-2] for j in range(3)]
    return n, u, v


def _segment_distance(p, a, b):
    d = [y-x for x, y in zip(a, b)]
    r = [y-x for x, y in zip(a, p)]
    t = max(0., min(1., _dot(r, d)/(_dot(d, d) or 1.)))
    return math.hypot(*(x-t*y for x, y in zip(r, d)))


def section_lines(solid, offset, origin, normal, project, budget, deflection):
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Section
    from OCP.GCPnts import GCPnts_QuasiUniformDeflection
    from OCP.TopAbs import TopAbs_EDGE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS
    from OCP.gp import gp_Dir, gp_Pln, gp_Pnt
    from ..ir.assembly_resolve import translate
    from .step_pair import _mounted

    plane = gp_Pln(gp_Pnt(*origin), gp_Dir(*normal))
    cast = getattr(TopoDS, "Edge_s", None) or TopoDS.Edge
    cut = BRepAlgoAPI_Section(_mounted(solid, translate(*offset)[:3], copy=False), plane)
    if not cut.IsDone():
        return None
    edges = TopExp_Explorer(cut.Shape(), TopAbs_EDGE)
    lines = []
    while edges.More():
        curve = BRepAdaptor_Curve(cast(edges.Current()))
        line = GCPnts_QuasiUniformDeflection(curve, deflection)
        if not line.IsDone() or line.NbPoints() < 2:
            return None
        budget[0] -= line.NbPoints()
        if budget[0] < 0:
            raise ValueError("section point budget exceeded")
        lines.append([project(line.Value(i).Coord()) for i in range(1, line.NbPoints()+1)])
        edges.Next()
    return lines


def gap_section(parts, sample, budget):
    points = sample["nearest_points_mm"]
    if not points or math.dist(*points) < 1e-6:
        return dict(status="no_positive_witness")
    n, u, v = _frame(points)
    origin = [(x+y)/2 for x, y in zip(*points)]
    deflection = .002

    def project(p):
        delta = [y-x for x, y in zip(origin, p)]
        if not all(map(math.isfinite, delta)) or abs(_dot(delta, n)) > 1e-4:
            raise ValueError("section point outside the witness plane")
        return [_dot(delta, u), _dot(delta, v)]

    witnesses = list(map(project, points))
    outlines = []
    for solids, offset, index, witness in zip(parts, sample["offsets_mm"], sample["nearest_step_bodies"],
                                              witnesses, strict=True):
        bodies = []
        for solid in solids:
            lines = section_lines(solid, offset, origin, n, project, budget, deflection)
            if lines is None:
                return dict(status="section_failed")
            bodies.append(lines)
        if not any(_segment_distance(witness, a, b) <= 2*deflection
                   for line in bodies[index-1] for a, b in zip(line, line[1:])):
            return dict(status="witness_not_on_contour")
        outlines.append(bodies)
    return dict(status="review", origin_mm=origin, normal=n, u=u, v=v, witness_uv_mm=witnesses,
                contours_uv_mm=outlines, deflection_mm=deflection, distance_mm=sample["distance_mm"])
