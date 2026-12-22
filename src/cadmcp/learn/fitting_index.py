"""Trial assembly angles about a measured pair of annular port faces."""
import math
from itertools import product

from .guide_pose import pose_loss
from .step_pair import _bounds, _common, _cross, _mounted, _overlap
from .translation import _box_gap, _distance

EPS = 1e-5


def _rings(solid):
    """Accept only complete concentric circular boundaries on a planar annulus."""
    from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
    from OCP.BRepGProp import BRepGProp
    from OCP.GeomAbs import GeomAbs_Circle, GeomAbs_Plane
    from OCP.GProp import GProp_GProps
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_REVERSED
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    faces = TopExp_Explorer(solid, TopAbs_FACE)
    while faces.More():
        face = TopoDS.Face(faces.Current())
        faces.Next()
        surf = BRepAdaptor_Surface(face)
        if surf.GetType() != GeomAbs_Plane:
            continue
        sign = -1 if face.Orientation() == TopAbs_REVERSED else 1
        axis = [sign*x for x in surf.Plane().Axis().Direction().Coord()]
        edges = TopExp_Explorer(face, TopAbs_EDGE)
        angles, center = {}, None
        while edges.More():
            curve = BRepAdaptor_Curve(TopoDS.Edge(edges.Current()))
            edges.Next()
            if curve.GetType() != GeomAbs_Circle:
                break
            circle = curve.Circle()
            point = circle.Location().Coord()
            if center is None:
                center = point
            if math.dist(center, point) > EPS:
                break
            radius = round(circle.Radius(), 7)
            angles[radius] = angles.get(radius, 0.) + curve.LastParameter()-curve.FirstParameter()
        else:
            if len(angles) != 2 or any(abs(span-math.tau) > 1e-6 for span in angles.values()):
                continue
            inner, outer = sorted(angles)
            props = GProp_GProps()
            BRepGProp.SurfaceProperties_s(face, props)
            if math.isclose(props.Mass(), math.pi*(outer**2-inner**2), abs_tol=1e-6, rel_tol=1e-6):
                yield dict(point_mm=center, outward=axis, inner_mm=2*inner, outer_mm=2*outer)


def bind_fitting(request, obstacles, inventory):
    parts = {}
    for k, body, _ in obstacles:
        path = inventory[k]["path"]
        if path in (request.host_path, request.fitting_path):
            if inventory[k]["proxy"] or k == "Tap":
                raise ValueError("fitting and host must be independently registered STEP neighbors")
            parts[k] = body
    keys = [k for k in parts if inventory[k]["path"] == request.fitting_path]
    if len(keys) != 1:
        raise ValueError("require one solid for the selected fitting")
    key, = keys
    rings = list(_rings(parts[key]))
    shoulders = [r for r in rings if abs(r["inner_mm"]-request.stem_mm) <= EPS]
    pairs = []
    for host in parts.keys()-{key}:
        for port in _rings(parts[host]):
            for shoulder in shoulders:
                if (port["inner_mm"] < shoulder["inner_mm"] < shoulder["outer_mm"] <= port["outer_mm"]+EPS
                        and math.dist(port["point_mm"], shoulder["point_mm"]) <= EPS
                        and math.dist(port["outward"], [-v for v in shoulder["outward"]]) <= EPS):
                    pairs.append((host, port, shoulder))
    if len(pairs) != 1:
        raise ValueError("require one opposed concentric port and fitting shoulder pair")
    host, port, shoulder = pairs[0]
    outlet = None
    if request.outlet:
        exits = [r for r in rings if abs(r["inner_mm"]-request.outlet.mouth_mm) <= EPS
                 and abs(sum(a*b for a, b in zip(port["outward"], r["outward"]))) < 1e-6]
        if len(exits) != 1:
            raise ValueError("need one perpendicular annular outlet of the requested diameter")
        outlet, = exits
    volume, intersection = _overlap(parts[host], parts[key])
    if volume <= 0:
        raise ValueError("expected a modeled stem inside a smaller smooth pilot")
    from .step_access import _cylinder

    # The reference must not legitimize an existing external collision.
    length = max(math.dist(pt, port["point_mm"]) for pt in product(*zip(*_bounds(parts[key]))))
    envelope = _cylinder(port["point_mm"], [-x for x in port["outward"]], request.stem_mm/2+EPS, -EPS, length)
    if not math.isclose(_common(envelope, intersection), volume, abs_tol=1e-5, rel_tol=1e-7):
        raise ValueError("original fitting overlap extends outside the nominal stem")
    return dict(request=request, key=key, host=host, port=port, shoulder=shoulder, parts=parts,
                overlap=intersection, volume=volume, outlet=outlet, cache={})


def check_outlet(scene, seat):
    from .step_access import _cylinder
    from ..ir.assembly_resolve import apply

    data = scene["fitting"]
    outlet, q = data["outlet"], data["request"].outlet
    transform = scene["fitting_report"]["assembly_delta"]
    point = apply(transform, outlet["point_mm"])
    axis = [sum(a*b for a, b in zip(row[:3], outlet["outward"])) for row in transform]
    end = [a+q.straight_mm*b for a, b in zip(point, axis)]
    port = data["port"]
    radius = q.tube_od_mm/2
    bound = radius + max(math.hypot(*_cross(port["outward"], [x-y for x, y in zip(pt, port["point_mm"])]))
                         for pt in (point, end))
    loss = 2*bound*math.sin(math.radians(data["request"].angle_error_deg)/2)
    tube = _cylinder(point, axis, radius, 0., q.straight_mm)
    bounds, zero = _bounds(tube), (0., 0., 0.)
    position = pose_loss(scene.get("guide"), bounds, loss)
    required = q.gap_mm+loss+position
    failures, checks = set(), []
    seats = [] if seat is None else [("Seat", seat, _bounds(seat))]
    for key, shape, box in [*seats, *scene["obstacles"]]:
        if key == data["key"]:
            if _common(tube, shape):
                failures.add("outlet_inside_fitting")
            continue
        if _box_gap(bounds, box, zero, zero) > required+EPS:
            continue
        gap, overlap = _distance(tube, shape, zero)
        proxy = scene["registration"]["inventory"][key]["proxy"]
        if gap < required or overlap:
            failures.add("unresolved_neighbor_box" if proxy else "straight_hose_clearance")
        checks.append(dict(member=key, proxy=proxy, gap_mm=gap, overlap_mm3=overlap))
    return dict(start_mm=point, end_mm=end, direction=axis, radius_bound_mm=bound,
                angular_loss_mm=loss, required_mm=required,
                position_loss_mm=position,
                checks=checks, failures=sorted(failures), hose_removed_before_withdrawal=True,
                bend_and_connection_verified=False), tube


def _rotation(point, axis, degrees):
    from OCP.gp import gp_Ax1, gp_Dir, gp_Pnt, gp_Trsf

    move = gp_Trsf()
    move.SetRotation(gp_Ax1(gp_Pnt(*point), gp_Dir(*axis)), math.radians(degrees))
    return [[move.Value(i, j) for j in range(1, 5)] for i in range(1, 4)]


def index_fitting(scene, degrees):
    """Check a pre-indexed fitting. The turn itself is not a free rotation sweep."""
    data = scene["fitting"]
    key, host, request = data["key"], data["host"], data["request"]
    port = data["port"]
    point, axis = port["point_mm"], port["outward"]
    if degrees in data["cache"]:
        return dict(scene, **data["cache"][degrees])
    transform = _rotation(point, axis, degrees)
    original = data["parts"][key]
    trial = _mounted(original, transform) if degrees else original
    bounds = _bounds(trial)
    # Distances to the port axis do not change with the angle. Reuse the
    # same conservative radius for fair comparison of all orientations.
    radius = max(math.hypot(*_cross(axis, [x-y for x, y in zip(pt, point)]))
                 for pt in product(*zip(*_bounds(original))))
    loss = 2*radius*math.sin(math.radians(request.angle_error_deg)/2)
    position = pose_loss(scene.get("guide"), bounds, loss)
    required = request.neighbor_gap_mm+loss+position
    old = data["volume"]
    new, intersection = _overlap(data["parts"][host], trial) if degrees else (old, data["overlap"])
    shared = _common(data["overlap"], intersection) if degrees and new else min(old, new)
    failures, checks, adjusted = set(), [], []
    if abs(old-shared) > EPS or abs(new-shared) > EPS:
        failures.add("port_overlap_changed")
    zero = (0., 0., 0.)
    for other, solid, box in scene["obstacles"]:
        adjusted.append((key, trial, bounds) if key == other else (other, solid, box))
        if other in (key, host) or _box_gap(bounds, box, zero, zero) > required+EPS:
            continue
        gap, volume = _distance(trial, solid, zero)
        proxy = scene["registration"]["inventory"][other]["proxy"]
        if gap < required or volume:
            failures.add("unresolved_neighbor_box" if proxy else "fitting_neighbor_clearance")
        checks.append(dict(member=other, proxy=proxy, gap_mm=gap, overlap_mm3=volume))
    report = dict(request=request.model_dump(mode="json"), fitting=key, host=host, port=port,
                  shoulder=data["shoulder"], turn_deg=degrees, assembly_delta=transform, radius_bound_mm=radius,
                  angular_loss_mm=loss, position_loss_mm=position, required_neighbor_mm=required, neighbor_checks=checks,
                  original_overlap_mm3=old, trial_overlap_mm3=new, common_overlap_mm3=shared,
                  failures=sorted(failures), thread_and_seal_verified=False, rotation_path_verified=False,
                  scope="preindexed_nominal_joint_external_clearance_only", motion_authorized=False)
    entry = dict(obstacles=adjusted, allowances={key: loss+position}, fitting_report=report)
    data["cache"][degrees] = entry
    return dict(scene, **entry)
