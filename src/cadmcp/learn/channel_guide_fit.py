"""Check installed spigot and shoulder separately from the axial seating faces."""
import math

from ..ir.assembly_resolve import invert_rigid
from .channel_export import _solid
from .step_pair import _bounds, _mounted
from .translation import _distance

EPS = 1e-5


def _slice(shape, low, high):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    a, b = _bounds(shape)
    slab = BRepPrimAPI_MakeBox(gp_Pnt(a[0]-1, a[1]-1, low), b[0]-a[0]+2, b[1]-a[1]+2, high-low)
    op = BRepAlgoAPI_Common(shape, slab.Shape())
    if not op.IsDone():
        raise ValueError("cannot isolate the guide band")
    return _solid(op.Shape())


def _spigot_diameter(band, x, height, low=0.):
    """Require a complete coaxial external cylindrical surface through the floor."""
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepGProp import BRepGProp
    from OCP.GeomAbs import GeomAbs_Cylinder
    from OCP.GProp import GProp_GProps
    from OCP.TopAbs import TopAbs_FACE, TopAbs_FORWARD
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    lo, hi = _bounds(band)
    r = (hi[0]-lo[0])/2
    if (math.dist(lo, (x-r, -r, low)) > EPS or math.dist(hi, (x+r, r, height)) > EPS):
        raise ValueError("spigot must be centered on the guide through the floor")
    areas = []
    faces = TopExp_Explorer(band, TopAbs_FACE)
    while faces.More():
        face = TopoDS.Face(faces.Current())
        faces.Next()
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Cylinder or face.Orientation() != TopAbs_FORWARD:
            continue
        cylinder = surface.Cylinder()
        if (abs(cylinder.Radius()-r) > EPS or math.dist(cylinder.Location().Coord()[:2], (x, 0)) > EPS
                or math.hypot(*cylinder.Axis().Direction().Coord()[:2]) > 1e-8):
            continue
        props = GProp_GProps()
        BRepGProp.SurfaceProperties_s(face, props)
        areas.append(props.Mass())
    if not math.isclose(math.fsum(areas), math.tau*r*(height-low), rel_tol=1e-7, abs_tol=1e-6):
        raise ValueError("incomplete cylindrical locating band")
    return r*2


def measure_guide(design, fitting, pose):
    q = fitting["request"].guide_fit
    host = _mounted(fitting["parts"][fitting["host"]], invert_rigid(pose)[:3])
    floor, top = design.floor_mm, design.thickness_mm
    band = _slice(host, 0., floor)
    diameter = _spigot_diameter(band, design.axis_offset_mm, floor)
    shoulder = _slice(host, floor, top)
    lo, hi = _bounds(shoulder)
    a, b = q.spigot_limits_mm
    if not a-EPS <= diameter <= b+EPS:
        raise ValueError("measured spigot outside finished limits")
    min_gap = (q.bore_limits_mm[0]-b)/2
    max_gap = (q.bore_limits_mm[1]-a)/2
    report = dict(request=q.model_dump(mode="json"), host=fitting["host"], spigot_mm=diameter,
                  bore_mm=design.guide_diameter_mm, floor_mm=floor, top_mm=top, shoulder_width_mm=hi[1]-lo[1],
                  nominal_radial_gap_mm=(design.guide_diameter_mm-diameter)/2,
                  min_radial_gap_mm=min_gap, max_radial_gap_mm=max_gap,
                  position_loss_mm=max_gap+q.registration_error_mm+q.profile_loss_mm,
                  scope="parallel_guide_axes_without_tilt_or_axial_shift")
    result = dict(report=report, band=band, shoulder=shoulder)
    if q.support:
        result.update(support_host=host, axis_x=design.axis_offset_mm)
    if q.pose:
        from .guide_pose import prepare_pose

        result.update(prepare_pose(report, host, design.axis_offset_mm, pose))
        report["scope"] = "guide_tilt_and_lift_geometry_without_support_or_preload"
    return result


def check_guide(solid, guide):
    info = guide["report"]
    config = info["request"]
    floor = info["floor_mm"]
    gap, overlap = _distance(guide["band"], _slice(solid, 0., floor), (0., 0., 0.))
    if overlap or abs(gap-info["nominal_radial_gap_mm"]) > EPS:
        raise ValueError("guide bore and measured radial gap disagree")
    shoulder, clash = _distance(guide["shoulder"], _slice(solid, floor, info["top_mm"]), (0., 0., 0.))
    remaining = shoulder-info["position_loss_mm"]
    failures = []
    if info["min_radial_gap_mm"] < config["min_radial_gap_mm"]-1e-9:
        failures.append("guide_radial_gap")
    if clash or remaining < config["shoulder_gap_mm"]-1e-9:
        failures.append("shoulder_clearance")
    result = dict(info, measured_radial_gap_mm=gap, nominal_shoulder_gap_mm=shoulder,
                  shoulder_gap_lower_mm=remaining, failures=failures)
    if "pose" in guide:
        from .guide_pose import check_pose

        result["pose"] = check_pose(guide, solid)
        failures.extend(result["pose"]["failures"])
    if config["support"]:
        from .guide_support import check_support

        result["support"] = check_support(guide, solid)
        failures.extend(result["support"]["failures"])
    return result


def angular_gap(error_deg, radius, loss, required, measure, *, budget=31, refine=True):
    """Bound all angles by the chord displacement of each interval about its midpoint."""
    if (not all(math.isfinite(x) and x >= 0 for x in (error_deg, radius, loss, required))
            or error_deg > 180 or budget < 1):
        raise ValueError("invalid angular clearance inputs")
    queue = [(-error_deg, error_deg)]
    intervals, checks, upper = [], 0, math.inf
    result = dict(error_deg=error_deg, radius_bound_mm=radius, position_loss_mm=loss,
                  required_gap_mm=required, intervals=intervals)
    def sample(a, b):
        nonlocal checks, upper
        value = measure((a+b)/2)
        if not math.isfinite(value) or value < 0:
            raise ValueError("invalid angular distance")
        checks += 1
        upper = min(upper, value-loss)
        chord = 2*radius*math.sin(math.radians((b-a)/4))
        return dict(range_deg=[a, b], midpoint_gap_mm=value, chord_mm=chord, lower_mm=value-loss-chord-EPS)

    while queue:
        if checks >= budget:
            return dict(result, status="unresolved", checks=checks, remaining=len(queue))
        a, b = queue.pop()
        mid = (a+b)/2
        row = sample(a, b)
        value = row["midpoint_gap_mm"]
        if value-loss < required:
            return dict(result, status="insufficient", checks=checks, witness_deg=mid, witness_mm=value)
        if row["lower_mm"] >= required:
            intervals.append(row)
        elif mid == a or mid == b:
            return dict(result, status="unresolved", checks=checks, remaining=len(queue)+1)
        else:
            queue.extend(((mid, b), (a, mid)))
    # Only tighten a completed proof. Keep the parent's bound on both halves
    # so extra samples cannot consume the budget needed for full coverage.
    while refine and checks+2 <= budget:
        i = min(range(len(intervals)), key=lambda j: intervals[j]["lower_mm"])
        parent = intervals[i]
        if upper-parent["lower_mm"] <= .03:
            break
        a, b = parent["range_deg"]
        mid = (a+b)/2
        children = [sample(a, mid), sample(mid, b)]
        for child in children:
            if child["midpoint_gap_mm"]-loss < parent["lower_mm"]:
                return dict(result, status="unresolved", checks=checks, reason="inconsistent_distance")
            child["lower_mm"] = max(child["lower_mm"], parent["lower_mm"])
        intervals[i:i+1] = children
    lower = min(i["lower_mm"] for i in intervals)
    return dict(result, status="clear", checks=checks, gap_lower_mm=lower,
                sampled_min_after_loss_mm=upper, bound_width_mm=upper-lower)


def check_seat_arc(scene, seat, nominal_gap, required):
    from .fitting_index import _rotation

    report = scene["fitting_report"]
    data, port = scene["fitting"], report["port"]
    original = data["parts"][data["key"]]
    loss = report["position_loss_mm"]
    lift, shift = 0., (0., 0., 0.)
    if "pose" in scene["guide"]:
        # Measure the actual direction of the middle lift. Only the half-range
        # is uncertain about it. Tilt still acts about the original pivot.
        low, high = scene["guide"]["pose"]["lift_mm"]
        lift = (low+high)/2
        shift = tuple(lift*row[2] for row in scene["registration"]["pose"][:3])
        loss -= lift

    def measure(delta):
        if not delta and not lift:
            return nominal_gap
        pose = _rotation(port["point_mm"], port["outward"], report["turn_deg"]+delta)
        g, overlap = _distance(_mounted(original, pose), seat, shift)
        return 0. if overlap else g

    result = angular_gap(data["request"].angle_error_deg, report["radius_bound_mm"], loss, required, measure)
    if "pose" in scene["guide"]:
        result.update(mid_lift_mm=lift, shift_assembly_mm=shift)
    return result
