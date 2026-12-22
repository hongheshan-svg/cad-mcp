"""Build a solid independently from the resolved cuts, then reopen the trial STEP."""
import base64
import hashlib
import math

from .bench_export import _roundtrip
from .step_pair import _bounds, _require_solid, _volume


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


def channel_solid(p):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from .step_access import _cylinder

    box = p.bbox
    shape = BRepPrimAPI_MakeBox(gp_Pnt(box.xmin, box.ymin, 0.), *box.size).Shape()
    pocket, = p.pockets
    x, end, y, far = pocket["profile"].bbox2d
    tool = BRepPrimAPI_MakeBox(gp_Pnt(x, y, p.thickness-pocket["depth"]), end-x+1, far-y, pocket["depth"]+1)
    shape = _solid(BRepAlgoAPI_Cut(shape, tool.Shape()).Shape())
    for h in p.holes:
        for i in h.instances:
            for diameter, length in [(h.drill, h.depth), *([h.cbore] if h.cbore else [])]:
                cut = _cylinder(i.xyz, (0., 0., -1.), diameter/2, 0., length)
                shape = _solid(BRepAlgoAPI_Cut(shape, cut).Shape())
    for f in p.finishes:
        shape = _finish(shape, f)
    if not math.isclose(_volume(shape), p.volume_mm3, abs_tol=1e-5, rel_tol=1e-8):
        raise ValueError("seat solid differs from the calculated volume")
    return shape


def _mount_readback(shape, p):
    """Check complete inner cylinders on the reopened seat, including unsplit STEP walls."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from .locator_walls import _items
    from .pad_support import _area

    walls = []
    for face in _items(shape, TopAbs_FACE, "Face"):
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Cylinder or face.Orientation() != TopAbs_REVERSED:
            continue
        cyl = surface.Cylinder()
        if abs(cyl.Axis().Direction().Z()) < 1-1e-10:
            continue
        lo, hi = _bounds(face)
        walls.append((cyl.Location().Coord()[:2], 2*cyl.Radius(), lo[2], hi[2], _area(face)))

    def measure(xy, diameter, lower, upper):
        hits = [w for w in walls if math.dist(w[0], xy) < 1e-6 and abs(w[1]-diameter) < 1e-6
                and abs(w[2]-lower) < 1e-6 and abs(w[3]-upper) < 1e-6]
        expected = math.pi*diameter*(upper-lower)
        if not hits or not math.isclose(math.fsum(w[4] for w in hits), expected, abs_tol=1e-6, rel_tol=1e-7):
            raise ValueError("mounting bore or shoulder changed after STEP export")
        return hits[0]

    mounts, = [h for h in p.holes if h.name == "Mounts"]
    diameter, depth = mounts.cbore
    result = []
    for site in mounts.instances:
        entry = site.xyz[2]
        large = measure(site.xyz[:2], diameter, entry-depth, entry)
        small = measure(site.xyz[:2], mounts.drill, 0., entry-depth)
        result.append(dict(center_mm=large[0], recess_mm=large[1], recess_depth_mm=large[3]-large[2],
                           clearance_mm=small[1], web_mm=small[3]-small[2]))
    return result


def export_channel(p):
    shape = channel_solid(p)
    restored, data = _roundtrip({"Seat": shape})
    part = restored["Seat"]
    return dict(scope="nominal_plate_with_pilots_only", bounds_mm=_bounds(part), volume_mm3=_volume(part),
                mount_readback=_mount_readback(part, p),
                sha256=hashlib.sha256(data).hexdigest(), step_base64=base64.b64encode(data).decode("ascii"),
                production_release=False)


def export_installed(p, scene, angle):
    """Export the chosen local group, omitting proxies and other stationary obstacles."""
    from .fitting_index import index_fitting, check_outlet
    from .step_pair import _mounted

    if angle is not None:
        scene = index_fitting(scene, angle)
    reg = scene["registration"]
    shapes = {"Seat": _mounted(channel_solid(p), reg["pose"][:3])}
    paths = set(scene["withdrawal"].carry_paths) if scene["withdrawal"] else set()
    if angle is not None:
        request = scene["fitting"]["request"]
        paths.update([request.fitting_path, request.host_path])
        if request.outlet:
            result, shapes["StraightHoseGauge"] = check_outlet(scene, shapes["Seat"])
            if result["failures"]:
                raise ValueError("outlet clearance changed during export")
    for key, shape, _ in scene["obstacles"]:
        info = reg["inventory"][key]
        if key == "Tap" or info["path"] in paths:
            if info["proxy"]:
                raise ValueError("cannot export an unverified proxy as a solid")
            shapes[key] = shape
    restored, data = _roundtrip(shapes)
    return dict(scope="local_group_without_fasteners", assembly_sha256=reg["assembly_sha256"],
                structure_sha256=reg["structure_sha256"], configuration=reg["configuration"],
                bounds_mm={key: _bounds(body) for key, body in restored.items()},
                sha256=hashlib.sha256(data).hexdigest(), step_base64=base64.b64encode(data).decode("ascii"),
                motion_authorized=False, production_release=False)
