"""Opposed axial inspection spots on an inverted product with four corner guides."""
import math
from typing import Annotated

from pydantic import Field, model_validator

from ..ir.common import Strict
from .product_guides import GuideStudy, screen_guides
from .step_pair import _bounds, _common
from .tripod import Coordinate, Distance, GridLimit, _backed, _radius, _top, load_variants

Allowance = Annotated[float, Field(strict=True, ge=0, le=10000, allow_inf_nan=False)]


class HeightSample(Strict):
    """Channels A and B are signed heights above the common datum, in port order."""
    ports_xy_mm: tuple[tuple[Coordinate, Coordinate], tuple[Coordinate, Coordinate]]
    heights_mm: tuple[Coordinate | None, Coordinate | None]


class OrientationStudy(Strict):
    guides: GuideStudy
    port_diameter_mm: Distance
    seat_bore_mm: Distance
    guide_bore_mm: Distance
    seat_float_mm: Allowance
    minimum_web_mm: Distance
    beam_radius_mm: Distance
    axis_error_mm: Allowance
    product_shift_mm: Allowance
    product_yaw_deg: float = Field(strict=True, ge=0, le=30, allow_inf_nan=False)
    height_error_per_channel_mm: Allowance
    differential_height_error_mm: Allowance
    max_recess_mm: Distance
    refine_x_if_blocked: bool = Field(False, strict=True, description="孔位受阻时允许横向步距减半并重算一次支承、导向和判向")
    samples: list[HeightSample] = Field(default_factory=list, max_length=128)

    @model_validator(mode="after")
    def check_sizes(self):
        if min(self.beam_radius_mm, self.port_diameter_mm, self.max_recess_mm) < .001:
            raise ValueError("trial dimensions too small")
        if self.port_diameter_mm/2 <= self.beam_radius_mm + self.axis_error_mm:
            raise ValueError("port cannot clear the beam envelope")
        return self


def _floors(body, top, limit):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_EDGE
    from OCP.TopoDS import TopoDS
    from .step_wall_distance import _items, _compound

    floors = []
    for face in _items(body, TopAbs_FACE, TopoDS.Face):
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Plane:
            continue
        z = surface.Plane().Location().Z()
        if not 1e-5 < top-z <= limit+1e-7:
            continue
        lo, hi = _bounds(face)
        if hi[2]-lo[2] > 1e-6 or abs(surface.Plane().Axis().Direction().Z()) < 1-1e-12:
            continue
        edges = list(_items(face, TopAbs_EDGE, TopoDS.Edge))
        if edges:
            floors.append(((face, _compound(edges), z), ((hi[0]+lo[0])/2, (hi[1]+lo[1])/2)))
        if len(floors) > 96:
            raise ValueError("narrow the recess depth search")
    return floors


def _clear_above(body, x, y, z, top, radius):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    axis = gp_Ax2(gp_Pnt(x, y, z), gp_Dir(0, 0, 1))
    volume = BRepPrimAPI_MakeCylinder(axis, radius, top-z+1).Shape()
    return _common(body, volume) == 0 and _backed(body, x, y, z, radius, .001)


def _stock(ports, layout, req):
    a, b = (v/2 for v in req.guides.plate_size_mm)
    r = req.port_diameter_mm/2
    web = min(math.dist(*ports)-2*r, *(min(a-abs(x), b-abs(y))-r for x, y in ports))
    clearance = math.inf
    for xy, bore, diameter, shift in [
        (layout["support"]["plate_xy_mm"], req.seat_bore_mm, req.guides.support.pad_diameter_mm, req.seat_float_mm),
        (layout["guide_xy_mm"], req.guide_bore_mm, req.guides.guide_diameter_mm, req.guides.radial_float_mm),
    ]:
        distance = min(math.dist(p, h) for p in ports for h in xy)
        web = min(web, distance-r-bore/2)
        clearance = min(clearance, distance-r-diameter/2-shift)
    return web, clearance


def _spot(body, group, location, radius, origin):
    faces, z, floors = group
    x, y = location
    x0, y0 = origin
    ref = _radius(faces, 2*x0-x, 2*y0-y)
    if ref <= radius:
        return None
    for floor, _ in floors:
        room = _radius([floor], x, y)
        if room > radius and _clear_above(body, x, y, floor[2], z, radius):
            return dict(depth_mm=z-floor[2], spot_radius_mm=room, reference_radius_mm=ref)
    return None


def assess_sample(option, sample, req):
    """Require two valid channels for the same variant, datum and ordered port pair."""
    if any(math.dist(a, b) > 1e-6 for a, b in zip(sample.ports_xy_mm, option["ports_xy_mm"], strict=True)):
        return "port_mismatch"
    a, b = sample.heights_mm
    if a is None or b is None:
        return "missing_channel"
    error = req.height_error_per_channel_mm + req.differential_height_error_mm
    for name, high, low in (("forward_candidate", a, b), ("reverse_candidate", b, a)):
        if abs(low) > error + 1e-9:
            continue
        for item in option["variants"]:
            step = item["depth_mm"]
            if (abs(high-step) <= error + 1e-9
                    and abs((high-low)-step) <= option["differential_budget_mm"] + 1e-9):
                return name
    return "indeterminate"


def screen_orientation(bodies, layout, req):
    result = dict(status="hold", production_release=False, native_verified=False, sensor_verified=False,
                  pose_bound_verified=False, mechanical_keyed=False, layout=layout)
    if layout["reason"] != "guide_candidate":
        return dict(result, reason="guides_unresolved")
    if not bodies or len(bodies) != len(req.guides.support.variants):
        raise ValueError("one product body per variant required")
    groups = []
    for body in bodies:
        faces, _, z = _top(body)
        groups.append((faces, z, _floors(body, z, req.max_recess_mm)))
    x0, y0 = req.guides.support.origin_xy_mm
    errors = 2*req.height_error_per_channel_mm + req.differential_height_error_mm
    options, rejected = [], []
    # Search trimmed planar face box centres from the first variant, then test all variants.
    for x, y in sorted({center for _, center in groups[0][2]}):
        u, v = x-x0, y0-y
        ports = [[u, v], [-u, -v]]
        web, clearance = _stock(ports, layout, req)
        radius = (req.beam_radius_mm + req.axis_error_mm + req.product_shift_mm
                  + 2*math.hypot(u, v)*math.sin(math.radians(req.product_yaw_deg)/2))
        row = dict(ports_xy_mm=ports, minimum_web_mm=web, head_clearance_mm=clearance, required_radius_mm=radius)
        if web < req.minimum_web_mm or clearance <= 0:
            rejected.append(dict(row, reason="stock_or_obstruction"))
            continue
        measurements = [_spot(body, group, (x, y), radius, (x0, y0))
                        for body, group in zip(bodies, groups, strict=True)]
        if any(m is None for m in measurements):
            rejected.append(dict(row, reason="unverified_surface_or_path"))
            continue
        low = min(m["depth_mm"] for m in measurements)-errors
        high = max(m["depth_mm"] for m in measurements)+errors
        if low <= 1e-7:
            rejected.append(dict(row, reason="overlapping_height_bands"))
            continue
        options.append(dict(row, variants=measurements, forward_delta_mm=[low, high],
                            reverse_delta_mm=[-high, -low], differential_budget_mm=errors))
    result.update(rejected=rejected, viable_sites=len(options))
    if not options:
        return dict(result, reason="no_distinct_pair")
    best = max(options, key=lambda o: (o["forward_delta_mm"][0], o["head_clearance_mm"], o["minimum_web_mm"]))
    return dict(result, reason="orientation_candidate", **best,
                assessments=[assess_sample(best, sample, req) for sample in req.samples])


def plan_orientation(bodies, request):
    """Retry once at half the X pitch if permitted and a port lacks space."""
    support = request.guides.support
    pitch = support.x_pitch_mm or support.pitch_mm
    layout = screen_guides(bodies, request.guides)
    initial = screen_orientation(bodies, layout, request)
    initial["effective_x_pitch_mm"] = pitch
    if (not request.refine_x_if_blocked or initial["reason"] != "no_distinct_pair"
            or not any(row["reason"] == "stock_or_obstruction" for row in initial["rejected"])):
        return initial
    if pitch < .002:
        return dict(initial, refinement="pitch_too_small")
    finer = support.model_copy(update={"x_pitch_mm": pitch/2})
    alternative = request.guides.model_copy(update={"support": finer})
    try:
        layout = screen_guides(bodies, alternative)
    except GridLimit:
        return dict(initial, refinement="grid_limit")
    retry = screen_orientation(bodies, layout, request)
    if retry["reason"] != "orientation_candidate":
        return dict(initial, refinement=retry["reason"], refined_rejections=retry.get("rejected", []))
    return dict(retry, effective_x_pitch_mm=pitch/2, refinement="replanned",
                initial_x_pitch_mm=pitch, initial_plate_xy_mm=initial["layout"]["support"]["plate_xy_mm"],
                initial_rejections=initial["rejected"])


def review_orientation(paths, request):
    bodies, bindings = load_variants(paths, request.guides.support)
    return dict(**plan_orientation(bodies, request), unit_bindings=bindings, request=request.model_dump(mode="json"))
