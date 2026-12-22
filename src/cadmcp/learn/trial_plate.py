"""Rebuild a rectangular plate without borrowing geometry from the reference STEP."""
import base64
import hashlib
import math

from ..ir.resolve import ResolvedPart
from ..ir.sheet_metal_mass import window_plan
from ..stepped_joint import _rigid_matrix
from ..traverse_trial import _walls
from .bench_export import _roundtrip
from .channel_export import _solid
from .locator_walls import _items
from .pad_support import _area
from .step_change import _cut_shape, _difference
from .step_pair import _bounds, _mounted, _read, _volume


def _slot(p):
    if not p.pockets:
        return None
    pocket, = p.pockets
    profile = pocket["profile"]
    depth = pocket["depth"]
    if (pocket["face"] != "top" or pocket["through"] or pocket["at"] is not None
            or not 0 < depth < p.thickness or pocket.get("entry_flare")
            or profile.shape != "slot" or profile.data["angle"] % 180 != 90):
        raise ValueError("expected a top blind slot parallel to Y")
    x, y = profile.data["center"]
    r = profile.data["width"]/2
    span = profile.data["length"]/2-r
    root, end = y-span, y+span
    b = p.bbox
    if not (b.xmin < x-r < x+r < b.xmax and b.ymin < root-r and root < b.ymax <= end):
        raise ValueError("expected a single straight-sided opening at +Y")
    return x, root, end, r, depth


def _slot_tool(slot, t):
    """Only the inner semicircle and parallel flanks enter the stock."""
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakeWire
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.GC import GC_MakeArcOfCircle
    from OCP.gp import gp_Pnt, gp_Vec

    x, y, end, r, depth = slot
    z = t-depth
    a, b = gp_Pnt(x-r, y, z), gp_Pnt(x+r, y, z)
    c, d = gp_Pnt(x+r, end+r, z), gp_Pnt(x-r, end+r, z)
    wire = BRepBuilderAPI_MakeWire()
    arc = GC_MakeArcOfCircle(a, gp_Pnt(x, y-r, z), b).Value()
    wire.Add(BRepBuilderAPI_MakeEdge(arc).Edge())
    for start, stop in ((b, c), (c, d), (d, a)):
        wire.Add(BRepBuilderAPI_MakeEdge(start, stop).Edge())
    face = BRepBuilderAPI_MakeFace(wire.Wire()).Face()
    return BRepPrimAPI_MakePrism(face, gp_Vec(0., 0., depth+1)).Shape()


def _build(p):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from .step_access import _cylinder

    if (p.base_type != "extrude" or p.profile.shape != "rect" or p.profile.data["corner_radius"]
            or p.bosses or p.finishes or p.gear or p.tube_stock or p.cylinder_seat or len(p.pockets) > 1):
        raise ValueError("expected an unfinished rectangular plate with at most one slot")
    b, t, slot = p.bbox, p.thickness, _slot(p)
    holes = []
    for group in p.holes:
        if (group.type not in {"simple", "clearance"} or not group.through or group.face not in {"top", "bottom"}
                or group.at is not None or group.slot or group.cbore or group.csink or group.depth != t
                or group.intermediate_recesses):
            raise ValueError("expected plain through bores normal to the plate")
        for inst in group.instances:
            x, y = inst.xyz[:2]
            r = group.drill/2
            if (min(x-b.xmin, b.xmax-x, y-b.ymin, b.ymax-y) <= r
                    or any(math.hypot(x-a, y-c) <= r+d/2 for a, c, d in holes)
                    or slot and math.hypot(x-slot[0], max(0., slot[1]-y)) <= slot[3]+r):
                raise ValueError("through bore touches an edge, slot or another bore")
            holes.append((x, y, group.drill))
    expected = math.prod(b.size)-math.fsum(math.pi*(d/2)**2*t for _, _, d in holes)
    if slot:
        _, root, _, r, depth = slot
        expected -= (2*r*(b.ymax-root)+math.pi*r*r/2)*depth
    if not math.isclose(expected, p.volume_mm3, rel_tol=1e-10, abs_tol=1e-6):
        raise ValueError("resolved plate volume differs from the clipped cuts")
    shape = BRepPrimAPI_MakeBox(gp_Pnt(b.xmin, b.ymin, 0.), *b.size).Shape()
    for x, y, diameter in holes:
        tool = _cylinder((x, y, 0.), (0., 0., 1.), diameter/2, -1., t+1)
        shape = _solid(_cut_shape(shape, tool))
    if slot:
        shape = _solid(_cut_shape(shape, _slot_tool(slot, t)))
    return shape, holes, slot


def _slot_readback(shape, p, slot):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder, GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE

    x, root, _, r, depth = slot
    far, t = p.bbox.ymax, p.thickness
    z = t-depth
    floor, arc, opening = [], [], []
    for face in _items(shape, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        lo, hi = _bounds(face)
        if surface.GetType() == GeomAbs_Plane:
            if math.dist((*lo, *hi), (x-r, root-r, z, x+r, far, z)) <= 1e-6:
                floor.append(face)
            if max(abs(lo[1]-far), abs(hi[1]-far)) <= 1e-6:
                opening.append(face)
        elif surface.GetType() == GeomAbs_Cylinder:
            cyl = surface.Cylinder()
            if (abs(cyl.Axis().Direction().Z()) >= 1-1e-10
                    and math.dist((*cyl.Location().Coord()[:2], cyl.Radius(), lo[2], hi[2]),
                                  (x, root, r, z, t)) <= 1e-6):
                arc.append(face)
    for faces, expected in ((floor, 2*r*(far-root)+math.pi*r*r/2), (arc, math.pi*r*depth),
                            (opening, p.bbox.size[0]*t-2*r*depth)):
        if not faces or not math.isclose(math.fsum(map(_area, faces)), expected, rel_tol=1e-8, abs_tol=1e-6):
            raise ValueError("STEP slot floor, root or opening changed")
    lo, hi = _bounds(floor[0])
    cyl = BRepAdaptor_Surface(arc[0]).Cylinder()
    return dict(root_center_mm=cyl.Location().Coord()[:2], radius_mm=cyl.Radius(), width_mm=hi[0]-lo[0],
                opening="+Y", opening_y_mm=hi[1], depth_mm=t-lo[2], floor_thickness_mm=lo[2],
                floor_area_mm2=_area(floor[0]))


def _window_body(p, plan):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    from .step_access import _cylinder
    from .stepped_plate import _blank, _round_edges

    t = p.thickness
    body = _blank(p.profile.outline, {}, t)
    for pk in p.pockets:
        pr = pk["profile"]
        radius = pr.data["corner_radius"]
        tool = _blank(pr.outline, dict.fromkeys(pr.outline, radius) if radius else {}, t)
        body = _solid(_cut_shape(body, tool))
    body = _round_edges(body, plan["rounds"], t)
    walls, cones = [], []
    for h in p.holes:
        height = (h.csink-h.drill)/2 if h.csink else 0.
        low = max(0., t-height)
        for inst in h.instances:
            x, y = inst.xyz[:2]
            if low > 1e-8:
                tool = _cylinder((x, y, 0.), (0., 0., 1.), h.drill/2, -1., t+1)
                body = _solid(_cut_shape(body, tool))
                walls.append((x, y, h.drill, 0., low))
            if h.csink:
                axis = gp_Ax2(gp_Pnt(x, y, low), gp_Dir(0., 0., 1.))
                tool = BRepPrimAPI_MakeCone(axis, h.drill/2, h.csink/2, t-low).Shape()
                body = _solid(_cut_shape(body, tool))
                cones.append((x, y, h.drill, h.csink, low, t))
    return body, walls, cones


def _cone_walls(body):
    """Read the actual lower and upper diameters, including split conical faces."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cone
    from OCP.TopAbs import TopAbs_FACE

    groups = {}
    for face in _items(body, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Cone:
            continue
        axis = surface.Cone().Axis()
        if math.hypot(*axis.Direction().Coord()[:2]) > 1e-9:
            raise ValueError("nonvertical countersink")
        x, y, _ = axis.Location().Coord()
        ends = [surface.Value(0., v).Coord() for v in (surface.FirstVParameter(), surface.LastVParameter())]
        (lo, d), (hi, D) = sorted((z, 2*math.hypot(a-x, b-y)) for a, b, z in ends)
        key = tuple(round(value, 7) for value in (x, y, d, D, lo, hi))
        groups[key] = groups.get(key, 0.) + _area(face)
    for (_, _, d, D, lo, hi), area in groups.items():
        expected = math.pi*(d+D)/2 * math.hypot(hi-lo, (D-d)/2)
        if not math.isclose(area, expected, rel_tol=1e-6, abs_tol=1e-6):
            raise ValueError("incomplete countersink")
    return list(groups)


def check_windows(body, walls, cones):
    for measured, expected in ((_walls(body, 2), walls), (_cone_walls(body), cones)):
        for opening in expected:
            hits = [row for row in measured if math.dist(row, opening) <= 2e-6]
            if len(hits) != 1:
                raise ValueError("missing or ambiguous plate bore or countersink")
            measured.remove(hits[0])
        if measured:
            raise ValueError("unexpected plate bore or countersink")


def export_plate(p: ResolvedPart, source: bytes | None = None, *, source_to_part=None) -> dict:
    """Optional rigid 4×4 matrix maps reference STEP coordinates to the part frame in mm."""
    if source_to_part is not None:
        if source is None:
            raise ValueError("source_to_part requires a reference STEP")
        _rigid_matrix(source_to_part)
    reference = _read(source) if source is not None else None
    if source_to_part is not None:
        reference = _mounted(reference, source_to_part[:3])
    windows = window_plan(p)
    if windows:
        shape, walls, cones = _window_body(p, windows)
    else:
        shape, holes, slot = _build(p)
    restored, raw = _roundtrip({"Plate": shape})
    body = restored["Plate"]
    bounds, volume = _bounds(body), _volume(body)
    b = p.bbox
    if (math.dist(bounds[0], (b.xmin, b.ymin, 0.)) > 1e-6
            or math.dist(bounds[1], (b.xmax, b.ymax, p.thickness)) > 1e-6
            or not math.isclose(volume, p.volume_mm3, rel_tol=1e-8, abs_tol=1e-5)
            or not _difference(shape, body)["same_solid"]):
        raise ValueError("plate changed on STEP roundtrip")
    difference = _difference(reference, body) if reference is not None else None
    result = dict(passed=difference is None or difference["same_solid"],
                  source_sha256=hashlib.sha256(source).hexdigest() if source is not None else None,
                  source_to_part=source_to_part, source_checked=source is not None, difference=difference,
                  volume_mm3=volume, bounds_mm=bounds,
                  step_base64=base64.b64encode(raw).decode("ascii"), sha256=hashlib.sha256(raw).hexdigest(),
                  native_verified=False, production_release=False)
    if windows:
        check_windows(body, walls, cones)
        return dict(result, scope="window_plate", bore_walls=walls, cones=cones,
                    window_count=len(p.pockets), round_count=len(windows["rounds"]), thread_verified=False)
    walls = _walls(body, 2)
    measured = []
    for x, y, d in holes:
        matches = [w for w in walls if math.dist(w, (x, y, d, 0., p.thickness)) <= 2e-6]
        if len(matches) != 1:
            raise ValueError("STEP through bore missing or ambiguous")
        a, c, dia, low, high = matches[0]
        walls.remove(matches[0])
        measured.append(dict(center_mm=(a, c), diameter_mm=dia, span_mm=(low, high)))
    if walls:
        raise ValueError("unexpected STEP bores")
    readback = _slot_readback(body, p, slot) if slot else None
    return dict(result, scope="nominal_plate", holes=measured, slot=readback)
