"""Continuous planar bearing land about the spigot axis of a seated guide."""
import math

from .locator_walls import _items, _profile
from .pad_support import _area, _boolean
from .step_pair import _common

_EPS = 1e-5


def _land(shape, center, diameter, sign):
    """Find the face bordering the full pilot rim, including every other cutout."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeVertex
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    from OCP.BRepTools import BRepTools
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_FORWARD, TopAbs_REVERSED, TopAbs_WIRE
    from OCP.gp import gp_Pnt

    vertex = BRepBuilderAPI_MakeVertex(gp_Pnt(*center)).Vertex()
    matches = []
    for face in _items(shape, TopAbs_FACE, "Face"):
        surf = BRepAdaptor_Surface(face)
        if surf.GetType() != GeomAbs_Plane or face.Orientation() not in (TopAbs_FORWARD, TopAbs_REVERSED):
            continue
        plane = surf.Plane()
        if plane.Distance(gp_Pnt(*center)) > 1e-7:
            continue
        axes = plane.Position()
        normal = axes.XDirection().Crossed(axes.YDirection()).Coord()
        direction = -sign if face.Orientation() == TopAbs_REVERSED else sign
        if math.dist(normal, (0, 0, direction)) > 1e-9:
            continue
        outer = BRepTools.OuterWire_s(face)
        wires = list(_items(face, TopAbs_WIRE, "Wire"))
        if len(wires) > 256:
            raise ValueError("too many guide support cutouts")
        for wire in wires:
            if wire.IsSame(outer):
                continue
            profile = _profile(wire)
            if (profile and profile["kind"] == "round"
                    and math.dist(profile["center_mm"], center) <= 1e-7
                    and abs(profile["width_mm"]-diameter) <= _EPS):
                matches.append((face, wire, outer, wires))
    if len(matches) != 1:
        raise ValueError("need one opposing planar guide land with the complete pilot rim")
    face, pilot, outer, wires = matches[0]
    distances = []
    for wire in wires:
        if wire.IsSame(pilot):
            continue
        distance = BRepExtrema_DistShapeShape(vertex, wire)
        if not distance.IsDone() or not distance.NbSolution() or not math.isfinite(distance.Value()):
            raise ValueError("cannot measure guide support boundary")
        distances.append((distance.Value(), "outer" if wire.IsSame(outer) else "cutout"))
    radius, boundary = min(distances)
    if radius <= diameter/2:
        raise ValueError("invalid guide land radius")
    return face, dict(face_mm2=_area(face), inscribed_radius_mm=radius, limiting_boundary=boundary)


def _ring(plate, shoulder, config, offset):
    # Centre the ring on the spigot, so only the seat edges move with offset.
    inner = max(plate[0]+offset, shoulder[0])
    outer = min(plate[1]-offset, shoulder[1])
    width = max(0., outer-inner)
    area = math.pi*width*(2*inner+width)
    return dict(inner_radius_mm=inner, outer_limit_mm=outer, width_mm=width, area_mm2=area,
                meets_geometry=width >= config["min_band_mm"] and area >= config["min_area_mm2"])


def _offset_limit(plate, shoulder, config):
    """Largest certified offset for this ring, independent of whether the shaft fits."""
    if not _ring(plate, shoulder, config, 0.)["meets_geometry"]:
        return None
    lo, hi = 0., plate[1]-plate[0]
    for _ in range(54):
        mid = (lo+hi)/2
        if _ring(plate, shoulder, config, mid)["meets_geometry"]:
            lo = mid
        else:
            hi = mid
    return lo


def _edge_limit(bore_radius, barrel, config, offset, outer):
    """Invert the width and area constraints without changing the bore or shoulder."""
    if outer <= 0:
        return None
    inside = min(outer-config["min_band_mm"],
                 math.sqrt(max(0., outer**2-config["min_area_mm2"]/math.pi)))
    if barrel[0] > inside:
        return None
    available = inside-bore_radius-offset-_EPS
    return available if available >= 0 else None


def check_support(guide, seat):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common

    info = guide["report"]
    q = info["request"]
    spec = q["support"]
    center = (guide["axis_x"], 0., info["floor_mm"])
    host = guide["support_host"]
    floor, a = _land(seat, center, info["bore_mm"], 1)
    shoulder, b = _land(host, center, info["spigot_mm"], -1)
    patch = _area(_boolean(BRepAlgoAPI_Common(floor, shoulder)))
    if patch > min(a["face_mm2"], b["face_mm2"])+_EPS:
        raise ValueError("inconsistent guide contact area")
    # Each boundary can consume up to the total profile allowance. Edge
    # breaks are independent of the finished cylindrical diameters.
    plate = (q["bore_limits_mm"][1]/2+spec["bore_edge_loss_mm"]+_EPS,
             a["inscribed_radius_mm"]-q["profile_loss_mm"]-_EPS)
    barrel = (q["spigot_limits_mm"][1]/2+spec["spigot_edge_loss_mm"]+_EPS,
              b["inscribed_radius_mm"]-q["profile_loss_mm"]-_EPS)
    offset = info["max_radial_gap_mm"]+q["registration_error_mm"]
    ring = _ring(plate, barrel, spec, offset)
    if ring["area_mm2"] > patch+_EPS:
        raise ValueError("guide bearing ring exceeds the opposing face intersection")
    failures = []
    pose = q["pose"]
    if pose and (pose["tilt_deg"] or pose["lift_mm"][1]):
        failures.append("continuous_seating_unverified")
    if _common(host, seat) > 0:
        failures.append("seating_interference")
    if ring["width_mm"] < spec["min_band_mm"]:
        failures.append("support_band")
    if ring["area_mm2"] < spec["min_area_mm2"]:
        failures.append("support_area")
    edge_limit = _edge_limit(q["bore_limits_mm"][1]/2, barrel, spec, offset, ring["outer_limit_mm"])
    return dict(seat=a, shoulder=b, nominal_patch_mm2=patch, offset_bound_mm=offset,
                seated_ring=ring, support_only_offset_limit_mm=_offset_limit(plate, barrel, spec),
                support_only_bore_edge_limit_mm=edge_limit,
                failures=failures, scope="parallel_flush_projected_area_about_spigot_only",
                preload_verified=False, pressure_verified=False, production_release=False)
