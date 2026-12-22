"""Reconstruct a turned body and review the connectivity of its nominal cuts."""
import math

from .port_tap import tap_review
from .step_pair import _common, _read, _require_solid, _volume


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


def _blank(req):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    r, l, c = req.diameter_mm/2, req.length_mm/2, req.chamfer_mm
    outer = [(-l, r-c), (-l+c, r), (l-c, r), (l, r-c)]
    stock = _turned([0, 0, 0], [1, 0, 0], outer)
    for f in req.flats:
        z = f.radius_mm if f.side == "+Z" else -f.radius_mm-2*r
        mill = BRepPrimAPI_MakeBox(gp_Pnt(f.start_mm, -2*r, z), f.end_mm-f.start_mm, 4*r, 2*r)
        stock = _cut(stock, mill.Shape())
    return stock


def reconstruct(req):
    stock = _blank(req)
    body, cuts, ports = stock, {}, {}
    for port in req.ports:
        origin, direction, stations, info = req.port_profile(port)
        tool = _turned(origin, direction, stations)
        # Require the whole drill to lie inside the milled blank. Otherwise
        # two tools might overlap in free space without forming a passage.
        if _residual(tool, stock):
            raise ValueError("port leaves milled blank")
        cuts[port.name] = tool
        ports[port.name] = info
        body = _cut(body, tool)
    return body, cuts, ports


def _pair(pair, first, second, req=None):
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape

    common = _common(first, second)
    row = pair.model_dump()
    row.update(common_mm3=common, gap_mm=None, status="unresolved")
    if common > 1e-7:
        row.update(gap_mm=0., status="connected" if pair.intent == "connect" else "unexpected_connection")
    elif not common:
        query = BRepExtrema_DistShapeShape(first, second)
        if query.IsDone() and query.NbSolution() and math.isfinite(query.Value()):
            gap = query.Value()
            if gap > 1e-6:
                status = "disconnected" if pair.intent == "connect" else (
                    "isolated" if gap > pair.minimum_web_mm+1e-6 else "web_review")
                row.update(status=status, gap_mm=gap, closest_mm=[
                    list(pt.Coord()) for pt in (query.PointOnShape1(1), query.PointOnShape2(1))])
    if pair.junction_diameter_mm is not None:
        from ..port_body import junction_limit

        limit = junction_limit(req, pair)
        row["straight_core_diameter_mm"] = limit
        if row["status"] == "connected" and limit <= pair.junction_diameter_mm+1e-6:
            row["status"] = "junction_review"
    return row


def _residual(a, b):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    op = BRepAlgoAPI_Cut(a, b)
    if not op.IsDone() or op.Shape().IsNull() or not BRepCheck_Analyzer(op.Shape()).IsValid():
        raise ValueError("invalid difference")
    return TopExp_Explorer(op.Shape(), TopAbs_SOLID).More()


def _paths(pairs):
    # An apparently intact web can still be bypassed through another port.
    graph = {}
    for row in pairs:
        if row["common_mm3"] > 1e-7:
            a, b = row["first"], row["second"]
            graph.setdefault(a, set()).add(b)
            graph.setdefault(b, set()).add(a)
    for row in pairs:
        if row["intent"] != "isolate" or row["common_mm3"]:
            continue
        queue = [[row["first"]]]
        seen = set(queue[0])
        for path in queue:
            for nxt in sorted(graph.get(path[-1], set())-seen):
                seen.add(nxt)
                queue.append(path+[nxt])
                if nxt == row["second"]:
                    row.update(status="indirect_connection", path=path+[nxt])


def _relations(req, cuts):
    pairs = [_pair(p, cuts[p.first], cuts[p.second], req) for p in req.pairs]
    _paths(pairs)
    return pairs


def review_ports(req, data):
    source = _read(data)
    body, cuts, ports = reconstruct(req)
    a, b, v = _volume(source), _volume(body), _common(source, body)
    pairs = _relations(req, cuts)
    issues = []
    extra, missing = _residual(body, source), _residual(source, body)
    # Intersection curves can be integrated differently after STEP import.
    # Require empty differences in both directions as well as a volume check.
    if extra or missing or max(abs(a-v), abs(b-v)) > max(a, b)*1e-6:
        issues.append("source_geometry_mismatch")
    if any(row["status"] not in ("isolated", "connected") for row in pairs):
        issues.append("port_pair_review")
    tap = tap_review(req, cuts, _blank(req)) if any(p.tap for p in req.ports) else None
    if tap and not tap["passed"]:
        issues.append("port_tap_review")
    return dict(ports=ports, pairs=pairs, issues=issues, production_release=False, tap_review=tap,
                extra_solid=extra, missing_solid=missing, scope="nominal_cut_envelopes",
                reference_mm3=a, rebuilt_mm3=b, common_mm3=v)


def _depth_window(req, window):
    from ..port_depth import search_depth

    stock = _blank(req)
    fixed = {}
    for p in req.ports:
        if p.name != window.port:
            tool = _turned(*req.port_profile(p)[:3])
            if _residual(tool, stock):
                raise ValueError("fixed port leaves milled blank")
            fixed[p.name] = tool

    def evaluate(port, deep):
        tool = _turned(*req.port_profile(port)[:3])
        if deep and _residual(tool, stock):
            return dict(passed=False, reason="outside_stock", pairs=[])
        cuts = {**fixed, port.name: tool}
        trial = req.model_copy(update={"ports": [port if p.name == port.name else p for p in req.ports]})
        pairs = [_pair(p, cuts[p.first], cuts[p.second], trial) for p in req.pairs
                 if port.name in (p.first, p.second) and (p.intent == "isolate") == deep]
        tap = tap_review(trial, cuts, stock, target=port.name, deep=deep)
        passed = all(row["status"] in ("connected", "isolated") for row in pairs)
        return dict(passed=passed and (tap is None or tap["passed"]), pairs=pairs, tap_review=tap)

    return search_depth(req, window, evaluate)


def plan_ports(req, window=None, *, flat=None):
    """Synthesize a candidate from specifications, without a reference STEP."""
    report = dict(production_release=False, scope="spec_only", issues=[], candidate=None)
    if flat:
        from ..port_flat import search_flat

        if window:
            raise ValueError("choose one search variable")
        req, search = search_flat(req, flat, plan_ports)
        report["flat_search"] = search
        if req is None:
            report["issues"].append("no_flat_setting")
            if any(t["installation"] and not t["installation"]["passed"]
                   and all(s["passed"] for s in t["samples"]) for t in search["trials"]):
                report["issues"].append("installation_review")
            return report, None
    if window:
        req, search = _depth_window(req, window)
        report["depth_search"] = search
        if req is None:
            report["issues"].append("no_terminal_depth")
            return report, None
    body, cuts, ports = reconstruct(req)
    pairs = _relations(req, cuts)
    report.update(ports=ports, pairs=pairs, rebuilt_mm3=_volume(body))
    if any(row["status"] not in ("isolated", "connected") for row in pairs):
        report["issues"].append("port_pair_review")
    if any(p.tap for p in req.ports):
        tap = report["tap_review"] = tap_review(req, cuts, _blank(req))
        if not tap["passed"]:
            report["issues"].append("port_tap_review")
    if not report["issues"]:
        report["candidate"] = req.model_dump(mode="json")
    return report, body


def axial_section(shape, req=None):
    """Closed XZ loops of material on the shared plane of the drill axes."""
    from OCP.BRep import BRep_Tool
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace
    from OCP.BRepTools import BRepTools_WireExplorer
    from OCP.GeomAbs import GeomAbs_Line, GeomAbs_Circle
    from OCP.gp import gp_Dir, gp_Pln, gp_Pnt
    from OCP.TopAbs import TopAbs_WIRE, TopAbs_REVERSED
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    plane = gp_Pln(gp_Pnt(0, 0, 0), gp_Dir(0, 1, 0))
    if req is None:
        from .step_pair import _bounds
        size = max(abs(v) for corner in _bounds(shape) for v in corner)+1
    else:
        size = max(req.length_mm, req.diameter_mm)+1
    face = BRepBuilderAPI_MakeFace(plane, -size, size, -size, size).Face()
    op = BRepAlgoAPI_Common(shape, face)
    if not op.IsDone() or op.Shape().IsNull():
        raise ValueError("could not section port body")
    loops = []
    wires = TopExp_Explorer(op.Shape(), TopAbs_WIRE)
    while wires.More():
        edges = BRepTools_WireExplorer(TopoDS.Wire(wires.Current()))
        loop = []
        while edges.More():
            edge = edges.Current()
            curve = BRepAdaptor_Curve(edge)
            if curve.GetType() == GeomAbs_Line:
                pt = BRep_Tool.Pnt_s(edges.CurrentVertex())
                loop.append((pt.X(), pt.Z()))
            elif req is None and curve.GetType() == GeomAbs_Circle:
                a, b = curve.FirstParameter(), curve.LastParameter()
                if edge.Orientation() == TopAbs_REVERSED:
                    a, b = b, a
                count = max(1, math.ceil(abs(b-a)*256))
                for j in range(count):
                    pt = curve.Value(a+(b-a)*j/count)
                    loop.append((pt.X(), pt.Z()))
            else:
                raise ValueError("unexpected curved edge in axial section")
            edges.Next()
        if len(loop) < 3:
            raise ValueError("incomplete port section")
        loops.append(loop)
        wires.Next()
    if not loops:
        raise ValueError("empty port section")
    # Face wires include holes with opposite orientation. Dropping a wire
    # or an edge can still leave a closed SVG path with incorrect area.
    props = GProp_GProps()
    BRepGProp.SurfaceProperties_s(op.Shape(), props)
    area = abs(math.fsum(x*w-z*u for loop in loops
                         for (x, z), (u, w) in zip(loop, loop[1:]+loop[:1])))/2
    if not math.isclose(area, props.Mass(), rel_tol=1e-7, abs_tol=1e-6) or area <= 0:
        raise ValueError("section wire area mismatch")
    return loops
