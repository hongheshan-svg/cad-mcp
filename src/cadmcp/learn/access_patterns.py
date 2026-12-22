"""Keep cosmetic cylindrical shells as protected extents, not as additional physical solids."""
import io
import math

from ..access_revision import rotation_bound
from ..ir.assembly_resolve import apply, invert_rigid
from ..traverse_trial import _walls
from .arc_slot import _body
from .locator_walls import _items
from .step_pair import _bounds

_EPS = 1e-5


def access_stock(data, protections):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_Reader
    from OCP.TopAbs import TopAbs_FACE, TopAbs_SHELL, TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    reader = STEPControl_Reader()
    if reader.ReadStream("plate.step", io.BytesIO(data)) != IFSelect_RetDone or not reader.TransferRoots():
        raise ValueError("unreadable access plate")
    shape = reader.OneShape()
    plate, count = _body(shape, "Z")
    walls = _walls(plate, 2)
    if not walls or len(walls) > 512 or count > 512:
        raise ValueError("expected a bounded plate bore inventory")
    bands = [dict(center_mm=[x, y], span_mm=[lo, hi], bore_mm=d, protected_mm=d)
             for x, y, d, lo, hi in walls]
    for item in protections:
        hits = [b for b in bands if abs(b["bore_mm"]-item.pilot_mm) < _EPS]
        if len(hits) != item.count:
            raise ValueError("protected pilot count mismatch")
        for band in hits:
            band["protected_mm"] = max(band["protected_mm"], item.outside_mm)
    extra = TopExp_Explorer(shape, TopAbs_SHELL, TopAbs_SOLID)
    while extra.More():
        shell = extra.Current()
        span = [v[2] for v in _bounds(shell)]
        profiles = []
        for f in _items(shell, TopAbs_FACE, "Face"):
            s = BRepAdaptor_Surface(f)
            if s.GetType() != GeomAbs_Cylinder or abs(s.Cylinder().Axis().Direction().Z()) < 1-1e-12:
                raise ValueError("unresolved loose surface on access plate")
            cylinder = s.Cylinder()
            profiles.append((*cylinder.Location().Coord()[:2], 2*cylinder.Radius()))
        if not profiles or any(math.dist(p, profiles[0]) > _EPS for p in profiles):
            raise ValueError("unresolved mixed cylindrical shell")
        x, y, d = profiles[0]
        hits = [b for b in bands if math.dist(b["center_mm"], (x, y)) <= _EPS
                and math.dist(b["span_mm"], span) <= _EPS and b["bore_mm"] < d]
        if len(hits) != 1:
            raise ValueError("unbound cylindrical protection")
        band = hits[0]
        band["shell_mm"] = max(d, band.get("shell_mm", 0.))
        band["protected_mm"] = max(d, band["protected_mm"])
        extra.Next()
    return plate, dict(loose_shells=count, walls=bands)


def access_sites(q, bands, guard):
    joint = q.joint
    a = joint.installation
    if abs(abs(a.plate.pose[2][2])-1) > 1e-12:
        raise ValueError("the local plate axis must be parallel to Z")
    inverse = invert_rigid(a.plate.pose)

    def local(point):
        return list(apply(inverse, (*point, joint.span_mm[1]))[:2])

    pivot = local(joint.pivot_mm)
    bounds, sites = {}, {}
    disks = [(b["center_mm"][0]-pivot[0], b["center_mm"][1]-pivot[1], b["protected_mm"]/2) for b in bands]
    for name, tool in a.base_tools.items():
        if tool.access != "in_place":
            continue
        center = local(tool.center_mm)

        def clearance(b, key="protected_mm"):
            return math.dist(center, b["center_mm"])-b[key]/2

        nearest = min(bands, key=clearance)
        radius = math.dist(center, pivot)
        if radius not in bounds:
            bounds[radius] = rotation_bound(radius, disks, q.head_mm/2+a.clearance_mm+guard)
        sites[name] = dict(local_mm=center, mounted_mm=list(tool.center_mm), limiting_wall=nearest,
                           obstacle_distance_mm=clearance(nearest),
                           modeled_distance_mm=min(clearance(b, "bore_mm") for b in bands),
                           head_passage_rotation=bounds[radius])
    return sites
