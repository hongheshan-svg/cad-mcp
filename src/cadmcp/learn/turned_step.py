"""Recover local machining profiles from analytic STEP faces on a turned part."""
from collections import defaultdict
import math

from ..ir.assembly_resolve import invert_rigid, matmul, rotate_xyz, translate
from .port_envelope import _placed_source, _quarter_rim
from .step_pair import _bounds, _mounted


def _cuts(solid):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cone, GeomAbs_Cylinder, GeomAbs_Plane, GeomAbs_Torus
    from OCP.TopAbs import TopAbs_FACE, TopAbs_FORWARD, TopAbs_REVERSED
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    cast = getattr(TopoDS, "Face_s", None) or TopoDS.Face
    faces = TopExp_Explorer(solid, TopAbs_FACE)
    flats, holes, rims = set(), defaultdict(set), set()
    while faces.More():
        face = cast(faces.Current())
        faces.Next()
        surface = BRepAdaptor_Surface(face)
        kind = surface.GetType()
        if kind == GeomAbs_Torus:
            rim = _quarter_rim(surface, face)
            if rim and rim[:2] == (0, 0):
                _, _, x, end, r, size, outer = rim
                rims.add((end, r, size, outer, x))
                if not outer:
                    holes[0, 0].add((min(x, end), max(x, end), r, r, None))
            continue
        if kind == GeomAbs_Plane:
            plane = surface.Plane()
            nx, ny, nz = plane.Axis().Direction().Coord()
            if abs(ny) > 1e-9 or abs(nz) < 1e-9:
                continue
            lower, upper = _bounds(face)
            if not lower[1] < 0 < upper[1]:
                continue
            x, _, z = plane.Location().Coord()
            a, b = round(lower[0], 6), round(upper[0], 6)
            u, v = (round(z-(t-x)*nx/nz, 6) for t in (a, b))
            if b > a and u*v > 0:
                flats.add((a, b, u, v))
            continue
        if kind == GeomAbs_Cylinder:
            geometry = surface.Cylinder()
            radius, slope = geometry.Radius(), 0.
        elif kind == GeomAbs_Cone:
            geometry = surface.Cone()
            radius, slope = geometry.RefRadius(), math.tan(geometry.SemiAngle())
        else:
            continue
        if face.Orientation() != (TopAbs_REVERSED if geometry.Position().Direct() else TopAbs_FORWARD):
            continue
        direction = geometry.Axis().Direction().Coord()
        k = 0 if abs(direction[0]) > .99 else 2
        if any(abs(value) > 1e-9 for i, value in enumerate(direction) if i != k):
            continue
        origin = geometry.Location().Coord()
        if abs(origin[1]) > 1e-6 or (k == 0 and abs(origin[2]) > 1e-6):
            continue
        lower, upper = _bounds(face)
        a, b = round(lower[k], 6), round(upper[k], 6)
        m = slope*direction[k]
        r, s = (round(radius+(t-origin[k])*m, 6) for t in (a, b))
        apex = geometry.Apex().Coord()[k] if slope else None
        holes[k, round(origin[0], 6) if k else 0].add((a, b, r, s, apex))
    return sorted(flats), holes, sorted(rims)


def _profiles(bands):
    groups = []
    for band in sorted(bands):
        if not groups or groups[-1][-1][1] < band[0]:
            groups.append([])
        if groups[-1] and groups[-1][-1][1] != band[0]:
            raise ValueError("overlapping internal surface spans")
        groups[-1].append(band)
    for group in groups:
        points = []
        for i, (a, b, r, s, apex) in enumerate(group):
            # Extend only the narrowing free end of an internal cone.
            # A crossing passage may have trimmed off its apex.
            if apex is not None:
                if i == 0 and r < s:
                    a, r = apex, 0.
                if i == len(group)-1 and s < r:
                    b, s = apex, 0.
            if b <= a or min(r, s) < 0:
                raise ValueError("invalid internal stations")
            points.extend([(a, r), (b, s)])
        yield points


def _merge_straights(points):
    # Leave no seam at a tangent point before applying the actual fillet.
    result = []
    for x, r in points:
        if result and result[-1] == (x, r):
            continue
        if len(result) > 1 and r == result[-1][1] == result[-2][1]:
            result.pop()
        result.append((x, r))
    return result


def machining_profiles(shaft, source, data, roll_deg=0):
    solid, _, _ = _placed_source(source, data)
    y, z = shaft["axis_y_mm"], shaft["axis_z_mm"]
    local = matmul(rotate_xyz(roll_deg, 0, 0), translate(0, -y, -z))
    reference = _mounted(solid, local[:3])
    flats, holes, rims = _cuts(reference)
    outer = []
    x = shaft["x_start_mm"]
    for seg in shaft["segments"]:
        outer.append((x, seg["start_radius_mm"]))
        x = round(x+seg["length_mm"], 6)
        outer.append((x, seg["end_radius_mm"]))
    outer = _merge_straights(outer)
    cuts = [(axis, offset, _merge_straights(points)) for (axis, offset), bands in sorted(holes.items())
            for points in _profiles(bands)]
    if len(cuts)+len(flats)+len(rims) > 64:
        raise ValueError("too many inferred operations")
    return reference, solid, dict(outer=outer, flats=flats, bores=cuts, rims=rims, local_to_zero=invert_rigid(local))


def transverse_section(shape, profiles):
    """Choose a clear YZ station, preferring one showing a milled face."""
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

    outer = profiles["outer"]
    left, right = outer[0][0], outer[-1][0]
    limits = {x for x, _ in outer}
    limits.update(x for rim in profiles.get("rims", []) for x in (rim[0], rim[4]))
    flats = profiles["flats"]
    limits.update(x for a, b, _, _ in flats for x in (a, b))
    avoid = []
    for axis, offset, points in profiles["bores"]:
        if axis == 0:
            limits.update(x for x, _ in points)
        else:
            radius = max(r for _, r in points)
            avoid.append((offset-radius, offset+radius))
            limits.update(avoid[-1])
    cuts = sorted(x for x in limits if left <= x <= right)
    options = []
    for a, b in zip(cuts, cuts[1:]):
        x = round((a+b)/2, 6)
        if min(x-a, b-x) < 1e-4 or any(lo <= x <= hi for lo, hi in avoid):
            continue
        options.append((sum(lo < x < hi for lo, hi, _, _ in flats), b-a, x))
    if not options:
        raise ValueError("no clear transverse section")
    x = max(options)[2]
    size = max(r for _, r in outer)+1
    plane = gp_Pln(gp_Pnt(x, 0, 0), gp_Dir(1, 0, 0))
    face = BRepBuilderAPI_MakeFace(plane, -size, size, -size, size).Face()
    op = BRepAlgoAPI_Common(shape, face)
    if not op.IsDone():
        raise ValueError("transverse section failed")
    loops = []
    wires = TopExp_Explorer(op.Shape(), TopAbs_WIRE)
    cast = getattr(TopoDS, "Wire_s", None) or TopoDS.Wire
    while wires.More():
        edges = BRepTools_WireExplorer(cast(wires.Current()))
        loop = []
        while edges.More():
            edge = edges.Current()
            curve = BRepAdaptor_Curve(edge)
            a, b = curve.FirstParameter(), curve.LastParameter()
            if edge.Orientation() == TopAbs_REVERSED:
                a, b = b, a
            if curve.GetType() == GeomAbs_Line:
                count = 1
            elif curve.GetType() == GeomAbs_Circle:
                count = max(1, math.ceil(abs(b-a)*128))
            else:
                raise ValueError("unsupported transverse curve")
            for j in range(count):
                p = curve.Value(a+(b-a)*j/count)
                loop.append((p.Y(), p.Z()))
            edges.Next()
        if len(loop) < 3:
            raise ValueError("incomplete section loop")
        loops.append(loop)
        wires.Next()
    props = GProp_GProps()
    BRepGProp.SurfaceProperties_s(op.Shape(), props)
    area = abs(math.fsum(y*w-z*v for loop in loops
                         for (y, z), (v, w) in zip(loop, loop[1:]+loop[:1])))/2
    if area <= 0 or not math.isclose(area, props.Mass(), rel_tol=5e-5, abs_tol=1e-6):
        raise ValueError("transverse section area mismatch")
    return x, loops, props.Mass()
