"""Continuous planar support bounds for flat annular washers moving on arc slots."""
import math

from ..arc_adjustment import screen_adjustment
from .arc_slot import _profile, _same, inspect_arc_slots
from .locator_walls import _items
from .pad_support import _area, _boolean
from .translation import _gap

_EPS = 1e-5


def _seats(body, side):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace
    from OCP.BRepTools import BRepTools
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED, TopAbs_WIRE

    for face in _items(body, TopAbs_FACE, "Face"):
        surf = BRepAdaptor_Surface(face)
        if surf.GetType() != GeomAbs_Plane:
            continue
        plane = surf.Plane()
        reverse = face.Orientation() == TopAbs_REVERSED
        direction = plane.Axis().Direction()
        sign = 1 if (direction.Z() > 0) == (plane.Direct() != reverse) else -1
        if sign != side or math.hypot(direction.X(), direction.Y()) > 1e-7:
            continue
        outer = BRepTools.OuterWire_s(face)
        openings = [w for w in _items(face, TopAbs_WIRE, "Wire") if not w.IsSame(outer)]
        for wire in openings:
            if profile := _profile(wire):
                yield (profile[0], plane.Location().Z(), face, BRepBuilderAPI_MakeFace(outer).Face(),
                       BRepBuilderAPI_MakeFace(wire).Face(), outer, [w for w in openings if not w.IsSame(wire)])


def _common_area(a, b):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common

    return _area(_boolean(BRepAlgoAPI_Common(a, b)))


def _circle(x, y, z, radius):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakeWire
    from OCP.gp import gp_Ax2, gp_Circ, gp_Dir, gp_Pnt

    circle = gp_Circ(gp_Ax2(gp_Pnt(x, y, z), gp_Dir(0, 0, 1)), radius)
    wire = BRepBuilderAPI_MakeWire(BRepBuilderAPI_MakeEdge(circle).Edge()).Wire()
    return BRepBuilderAPI_MakeFace(wire).Face()


def _sweep(pivot, radius, a, b, z, reach):
    """Closed envelope of every disk position, including both round ends."""
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakeWire
    from OCP.GC import GC_MakeArcOfCircle
    from OCP.gp import gp_Pnt

    if radius <= reach or b-a >= math.tau-2*math.asin(reach/radius):
        raise ValueError("self-intersecting sweep")

    def point(angle, offset=0., tangent=0.):
        c, s = math.cos(angle), math.sin(angle)
        return gp_Pnt(pivot[0]+(radius+offset)*c-tangent*s, pivot[1]+(radius+offset)*s+tangent*c, z)

    wire = BRepBuilderAPI_MakeWire()

    def edge(p, mid, q):
        wire.Add(BRepBuilderAPI_MakeEdge(GC_MakeArcOfCircle(p, mid, q).Value()).Edge())

    mid = (a+b)/2
    edge(point(a, reach), point(mid, reach), point(b, reach))
    edge(point(b, reach), point(b, tangent=reach), point(b, -reach))
    edge(point(b, -reach), point(mid, -reach), point(a, -reach))
    edge(point(a, -reach), point(a, tangent=-reach), point(a, reach))
    shape = BRepBuilderAPI_MakeFace(wire.Wire()).Face()
    expected = math.pi*reach**2+2*reach*radius*(b-a)
    if not math.isclose(_area(shape), expected, rel_tol=1e-8, abs_tol=_EPS):
        raise ValueError("incorrect swept footprint")
    return shape


def _disk_overlap(distance, small, large):
    """Lens of two intersecting disks with radii small and large."""
    def segment(radius, other):
        cosine = (distance**2+radius**2-other**2)/(2*radius*distance)
        a = math.acos(max(-1., min(1., cosine)))
        return radius**2*(a-math.sin(a)*math.cos(a))

    return segment(small, large)+segment(large, small)


def _support(q, pin, slot, seat, outer, inner, allowance, row):
    _, z, face, outline, opening, perimeter, others_wires = seat
    px, py = q.pivot_mm
    radius = math.dist(pin.center_mm, q.pivot_mm)
    angle = math.atan2(pin.center_mm[1]-py, pin.center_mm[0]-px)
    a, b = (angle+math.radians(v) for v in q.required_deg)
    # Inner and outer crescents are subsets of every possible washer footprint
    # in its co-rotating frame. Exclude the entire radial band of the slot.
    disk = outer-allowance
    slot_band = (abs(radius-slot["radius_mm"])+math.dist(slot["center_mm"], q.pivot_mm)
                 +slot["width_mm"]/2)
    band = max(inner, slot_band)+allowance
    row.update(seat_mm=z, effective_outer_radius_mm=disk, excluded_half_band_mm=band)
    sweep = _sweep(q.pivot_mm, radius, a, b, z, outer+allowance)
    total = _area(sweep)
    gross = _common_area(outline, sweep)
    net = _common_area(face, sweep)
    own = _common_area(opening, sweep)
    outside, others = total-gross, gross-net-own
    if min(others, outside) < -_EPS:
        raise ValueError("inconsistent opening areas")
    edge_gap = _gap(sweep, perimeter)
    neighbor_gap = min((_gap(sweep, wire) for wire in others_wires), default=None)
    row.update(swept_disk_mm2=total, outside_mm2=max(0., outside), other_openings_mm2=max(0., others),
               edge_gap_mm=edge_gap, other_opening_gap_mm=neighbor_gap)
    if outside > _EPS or edge_gap <= _EPS:
        row["issues"].append("outer_edge")
    if others > _EPS or neighbor_gap is not None and neighbor_gap <= _EPS:
        row["issues"].append("other_opening")
    # Subtract all missing material in the complete expanded sweep from EACH
    # lobe. Any one angular position can lose no more than this much area.
    loss = max(0., others)+max(0., outside)+_EPS
    inward = outward = 0.
    if disk > band:
        inward = _disk_overlap(radius, disk, radius-band)
        outward = math.pi*disk**2-_disk_overlap(radius, disk, radius+band)
    for key, area in (("inner_side", inward), ("outer_side", outward)):
        guaranteed = max(0., area-loss)
        row[key] = dict(crescent_mm2=area, area_lower_mm2=guaranteed)
        if guaranteed <= _EPS:
            row["issues"].append(key+"_unproven")
    row["area_lower_mm2"] = sum(row[k]["area_lower_mm2"] for k in ("inner_side", "outer_side"))
    for turn in sorted(set((*q.required_deg, 0.))):
        theta = angle+math.radians(turn)
        x, y = px+radius*math.cos(theta), py+radius*math.sin(theta)
        area = _common_area(face, _circle(x, y, z, outer))-_common_area(face, _circle(x, y, z, inner))
        if area < row["area_lower_mm2"]-_EPS or area > math.pi*(outer**2-inner**2)+_EPS:
            raise ValueError("sample contradicts support bound")
        row["samples"].append(dict(turn_deg=turn, center_mm=[x, y], nominal_area_mm2=max(0., area)))


def _registered(slot, measured):
    return (_same(slot, measured) and math.dist(slot["span_mm"], measured["span_mm"]) <= _EPS
            and abs(slot["radius_mm"]-measured["radius_mm"]) <= _EPS
            and all(abs(slot[k]-measured[k]) <= 1e-7 for k in ("start_deg", "end_deg", "sweep_deg")))


def inspect_washers(body, slots, q, outer_mm, inner_mm, *, side="-Z", float_mm=0.):
    """Check geometric bearing on both radial sides. No preload or strength assessment."""
    if (side not in ("-Z", "+Z") or any(type(v) not in (int, float)
            for v in (outer_mm, inner_mm, float_mm)) or not 0 < inner_mm < outer_mm <= 1e4
            or not 0 <= float_mm <= 1e4):
        raise ValueError("expected a positive washer annulus and a Z side")
    # Washer eccentricity is additional to the existing pin/slot budget.
    # It never changes the registered rod positions or travel allowance.
    allowance = q.allowance_mm+float_mm
    adjustment = screen_adjustment(q, slots)
    issues, rows = list(adjustment["issues"]), []
    result = dict(passed=False, issues=issues, rows=rows, min_area_lower_mm2=0.,
                  outer_mm=outer_mm, inner_mm=inner_mm, side=side, required_deg=q.required_deg,
                  allowance_mm=q.allowance_mm, float_mm=float_mm, washer_allowance_mm=allowance,
                  scope="flat_washer_on_fixed_planar_seat",
                  pending=["load_and_preload", "washer_bending", "seat_thickness_and_flatness",
                           "axial_access_and_hardware", "independent_tolerance_evidence", "washer_float_limit"],
                  load_verified=False, motion_authorized=False, production_release=False)
    if issues or not adjustment["required_interval_covered"]:
        return result
    sign = -1 if side == "-Z" else 1
    actual = inspect_arc_slots(body)["slots"]
    seats = list(_seats(body, sign))
    for pin, fit in zip(q.pins, adjustment["rows"], strict=True):
        index = fit["candidates"][0]["slot_index"]
        slot = slots[index]
        row = dict(pin=pin.name, slot_index=index, issues=[], samples=[], area_lower_mm2=0.)
        rows.append(row)
        if inner_mm <= pin.max_diameter_mm:
            row["issues"].append("pin_fit")
        if any(other is not pin and math.dist(other.center_mm, pin.center_mm) <= outer_mm+2*allowance
               for other in q.pins):
            row["issues"].append("washer_spacing")
        verified = [v for v in actual if _registered(slot, v)]
        matches = [v for v in seats if _same(slot, v[0])
                   and abs(v[1]-slot["span_mm"][int(sign > 0)]) <= _EPS]
        if len(verified) != 1 or len(matches) != 1:
            row["issues"].append("seat_registration")
        else:
            try:
                _support(q, pin, verified[0], matches[0], outer_mm/2, inner_mm/2, allowance, row)
            except (ValueError, RuntimeError):
                row["issues"].append("support_unresolved")
                row["area_lower_mm2"] = 0.
        issues.extend(dict(pin=pin.name, reason=issue) for issue in row["issues"])
    result.update(passed=not issues, min_area_lower_mm2=min(row["area_lower_mm2"] for row in rows))
    return result
