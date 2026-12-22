"""Read through arc slots from closed planar rims and their full cylindrical walls."""
import io
import math

from .locator_walls import _items
from .recessed_slots import _check_wall
from .step_pair import _bounds, _common, _mounted, _require_solid

_EPS = 1e-5


def _body(shape, axis):
    from OCP.TopAbs import TopAbs_SHELL, TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    if isinstance(shape, bytes):
        from OCP.IFSelect import IFSelect_RetDone
        from OCP.STEPControl import STEPControl_Reader

        reader = STEPControl_Reader()
        if reader.ReadStream("part.step", io.BytesIO(shape)) != IFSelect_RetDone or not reader.TransferRoots():
            raise ValueError("failed STEP transfer")
        shape = reader.OneShape()
    solids = list(_items(shape, TopAbs_SOLID, "Solid"))
    if len(solids) != 1:
        raise ValueError("arc slots require a single solid")
    body = _require_solid(solids[0])
    extra = 0
    shells = TopExp_Explorer(shape, TopAbs_SHELL, TopAbs_SOLID)
    while shells.More():
        extra += 1
        shells.Next()
    if axis != "Z":
        rows = [[float(i == j) for i in range(3)]+[0.] for j in range(3)]
        offset = "XYZ".index(axis)+1
        body = _mounted(body, rows[offset:]+rows[:offset], copy=False)
    return body, extra


def _angle_close(a, b, radius):
    return abs(math.remainder(a-b, math.tau))*radius <= _EPS


def _arcs(wire):
    """Join seam splits in positive-axis CCW order, independent of edge use."""
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.GeomAbs import GeomAbs_Circle
    from OCP.TopAbs import TopAbs_EDGE

    groups = []
    for edge in _items(wire, TopAbs_EDGE, "Edge"):
        curve = BRepAdaptor_Curve(edge)
        if curve.GetType() != GeomAbs_Circle:
            return
        circle = curve.Circle()
        n = circle.Axis().Direction()
        if math.hypot(n.X(), n.Y()) > 1e-7:
            return
        center, radius = circle.Location().Coord()[:2], circle.Radius()
        a, b = curve.FirstParameter(), curve.LastParameter()
        first = curve.Value(a if n.Z() > 0 else b)
        start = math.atan2(first.Y()-center[1], first.X()-center[0])
        for p, r, pieces in groups:
            if math.dist(center, p) <= _EPS and abs(radius-r) <= _EPS:
                break
        else:
            pieces = []
            groups.append((center, radius, pieces))
        pieces.append((start, b-a, edge))
        if len(groups) > 4 or len(pieces) > 16:
            return
    if len(groups) != 4:
        return
    arcs = []
    for center, radius, pieces in groups:
        # There must be one continuous partial arc, even across +/-180.
        starts = [a for a, _, _ in pieces if not any(
            _angle_close(a, x+y, radius) for x, y, _ in pieces)]
        if len(starts) != 1:
            return
        point, edges = starts[0], []
        while pieces:
            hits = [i for i, (a, _, _) in enumerate(pieces) if _angle_close(point, a, radius)]
            if len(hits) != 1:
                return
            _, length, edge = pieces.pop(hits[0])
            point += length
            edges.append(edge)
        arcs.append((center, radius, starts[0], point-starts[0], edges))
    return arcs


def _profile(wire):
    arcs = _arcs(wire)
    if not arcs:
        return
    pairs = [(a, b) for a in arcs for b in arcs if a[1] < b[1] and math.dist(a[0], b[0]) <= _EPS]
    if len(pairs) != 1:
        return
    inner, outer = pairs[0]
    origin, high, start, sweep, _ = outer
    low = inner[1]
    if (not _angle_close(inner[2], start, high) or abs(inner[3]-sweep)*high > _EPS
            or not 0 < sweep < math.tau):
        return
    radius, cap = (high+low)/2, (high-low)/2
    ends = []
    caps = [arc for arc in arcs if arc is not inner and arc is not outer]
    for angle, offset in ((start, math.pi), (start+sweep, 0.)):
        pt = [origin[0]+radius*math.cos(angle), origin[1]+radius*math.sin(angle)]
        matches = [i for i, (p, r, a, span, _) in enumerate(caps)
                   if math.dist(p, pt) <= _EPS and abs(r-cap) <= _EPS
                   and abs(span-math.pi)*cap <= _EPS and _angle_close(a, angle+offset, cap)]
        if len(matches) != 1:
            return
        caps.pop(matches[0])
        ends.append(pt)
    if sweep > math.pi and math.dist(*ends) <= 2*cap+_EPS:
        return
    start_deg = (math.degrees(start)+180) % 360-180
    row = dict(center_mm=list(origin), radius_mm=radius, inner_radius_mm=low, outer_radius_mm=high,
               width_mm=2*cap, end_radius_mm=cap, start_deg=start_deg, end_deg=start_deg+math.degrees(sweep),
               sweep_deg=math.degrees(sweep), end_centers_mm=ends)
    return row, [(edge, arc is not inner) for arc in arcs for edge in arc[4]]


def _rims(body):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepTools import BRepTools
    from OCP.GeomAbs import GeomAbs_Cylinder, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_REVERSED, TopAbs_WIRE

    mouths, walls = [], {}
    for face in _items(body, TopAbs_FACE, "Face"):
        surf = BRepAdaptor_Surface(face)
        reverse = face.Orientation() == TopAbs_REVERSED
        if surf.GetType() == GeomAbs_Cylinder:
            cylinder = surf.Cylinder()
            n = cylinder.Axis().Direction()
            if math.hypot(n.X(), n.Y()) <= 1e-7:
                # Reversing the cylinder axis is not a change of material side.
                for edge in _items(face, TopAbs_EDGE, "Edge"):
                    walls.setdefault(hash(edge), []).append((edge, cylinder.Direct() == reverse))
        if surf.GetType() != GeomAbs_Plane:
            continue
        plane = surf.Plane()
        normal = plane.Axis().Direction()
        if math.hypot(normal.X(), normal.Y()) > 1e-7:
            continue
        sign = 1 if (normal.Z() > 0) == (plane.Direct() != reverse) else -1
        outer = BRepTools.OuterWire_s(face)
        for wire in _items(face, TopAbs_WIRE, "Wire"):
            if not wire.IsSame(outer) and (record := _profile(wire)):
                mouths.append((sign, plane.Location().Z(), wire, *record))
    for sign, z, wire, row, edges in mouths:
        valid = all([inside for other, inside in walls.get(hash(edge), ()) if edge.IsSame(other)] == [required]
                    for edge, required in edges)
        yield sign, z, wire, row, valid


def _same(a, b):
    return (math.dist(a["center_mm"], b["center_mm"]) <= _EPS
            and abs(a["width_mm"]-b["width_mm"]) <= _EPS
            and all(math.dist(x, y) <= _EPS for x, y in zip(a["end_centers_mm"], b["end_centers_mm"])))


def _passage(body, shell, limits, wire, center, z, end):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.gp import gp_Vec

    _check_wall(body, shell, (dict(center_mm=[*center, z]), wire), end)
    # Two local mouths do not prove clearance through a folded or stepped
    # part. Check any additional axial extent for a bridge over either end.
    for mouth, limit in zip(sorted((z, end)), limits, strict=True):
        if abs(limit-mouth) > _EPS:
            face = BRepBuilderAPI_MakeFace(wire).Face()
            tool = BRepPrimAPI_MakePrism(face, gp_Vec(0., 0., limit-z)).Shape()
            if _common(body, tool) > 1e-7:
                raise ValueError("blocked beyond arc slot mouth")


def inspect_arc_slots(shape, axis="Z") -> dict:
    """Return only matched through slots. Extra STEP shells are outside the inspected solid."""
    from OCP.TopAbs import TopAbs_SHELL

    if axis not in ("X", "Y", "Z"):
        raise ValueError("expected a principal axis X, Y or Z")
    body, extra = _body(shape, axis)
    limits = [p[2] for p in _bounds(body)]
    shells = list(_items(body, TopAbs_SHELL, "Shell"))
    mouths = list(_rims(body))
    slots, unresolved, used = [], [], set()
    for i, (side, z, wire, row, valid) in enumerate(mouths):
        if i in used:
            continue
        matches = [(j, s, w, ok) for j, (s, w, _, other, ok) in enumerate(mouths)
                   if j != i and _same(row, other)]
        reason = None
        if not valid:
            reason = "wall_orientation"
        elif len(matches) != 1 or matches[0][0] in used:
            reason = "missing_or_ambiguous_opposite_mouth"
        elif not matches[0][3] or matches[0][1] != -side or side*(z-matches[0][2]) <= _EPS:
            reason = "opposite_wall_orientation"
        elif len(shells) != 1:
            reason = "multiple_shells"
        else:
            j, _, end, _ = matches[0]
            # Require an uninterrupted swept wall and a material-free prism.
            try:
                _passage(body, shells[0], limits, wire, row["center_mm"], z, end)
            except (ValueError, RuntimeError):
                reason = "wall_or_passage_unverified"
            else:
                used.update((i, j))
                slots.append(dict(row, span_mm=sorted((z, end)), depth_mm=abs(z-end), through=True))
        if reason:
            unresolved.append(dict(at_mm=z, center_mm=row["center_mm"], start_deg=row["start_deg"], reason=reason))
    slots.sort(key=lambda r: (r["center_mm"], r["start_deg"], r["span_mm"]))
    return dict(axis=axis, plane_axes={"X": "YZ", "Y": "ZX", "Z": "XY"}[axis], extra_shells=extra,
                slots=slots, unresolved=unresolved, production_release=False)
