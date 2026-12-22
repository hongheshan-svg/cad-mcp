"""Check an axial corridor and side transfers against stationary assembly solids."""
import math
from itertools import combinations

from .step_scene import EPS, _enclosing_box


def _box_gap(a, b):
    return math.hypot(*(max(0., a[0][i]-b[1][i], b[0][i]-a[1][i]) for i in range(3)))


def _nearest(probes, shapes, boxes):
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape

    pairs = []
    for probe in probes:
        bounds = _enclosing_box(probe)
        pairs.extend((_box_gap(bounds, box), key, probe) for key, box in boxes.items())
    distances = {key: math.inf for key in shapes}
    best = math.inf
    for lower, key, probe in sorted(pairs, key=lambda p: p[0]):
        # An enclosing-box distance is a lower bound. Retain every possible
        # contact even if an earlier probe has already touched another part.
        if lower > best + EPS:
            break
        query = BRepExtrema_DistShapeShape(probe, shapes[key])
        if not query.IsDone() or not query.NbSolution() or not math.isfinite(query.Value()):
            raise ValueError(f"unresolved service envelope distance to {key}")
        distance = 0. if query.InnerSolution() else query.Value()
        distances[key] = min(distances[key], distance)
        best = min(best, distance)
    nearest = min(distances, key=distances.get)
    return dict(nearest=nearest, minimum_mm=distances[nearest],
                contacts=[k for k, d in distances.items() if d <= EPS])


def screen_following_driver(shapes, origin, outward, side, *, head_radius, overall_length,
                            driver_radius, driver_length, straight_stroke, pulls, handle=None, _axial_cache=None):
    """Straight exit versus side transfer with a coaxial driver following the screw.

    Origin is the seated head's outer face. Caller checks the initial joint and
    supplies an axial stroke that clears it. Sweep the head from its outer face
    outwards, excluding the seated length already inside the joint. At transfer,
    enclose the entire free screw in the head diameter. Never infer retention.
    """
    from .step_access import _cylinder
    from .step_side_exit import _swept_band

    if (not shapes or not 1 <= len(pulls) <= 32
            or any(len(v) != 3 or not all(map(math.isfinite, v)) for v in (origin, outward, side))
            or abs(math.hypot(*outward)-1) > 1e-9 or math.hypot(*side) <= EPS
            or abs(sum(a*b for a, b in zip(outward, side))) > 1e-9
            or any(not math.isfinite(x) or x <= 0 for x in
                   (head_radius, overall_length, driver_radius, driver_length, straight_stroke, *pulls))
            or not overall_length <= min(pulls) <= max(pulls) <= straight_stroke):
        raise ValueError("invalid withdrawal axes, travel or envelope")
    boxes = {k: _enclosing_box(s) for k, s in shapes.items()}
    # The caller may reuse axial results across azimuths at this one installed site.
    cache = {} if _axial_cache is None else _axial_cache

    def axial(radius, length, start=0.):
        key = radius, start, length
        if key not in cache:
            cache[key] = _nearest([_cylinder(origin, outward, radius, start, length)], shapes, boxes)
        return cache[key]

    def transfer(radius, start, end):
        return _nearest(_swept_band(origin, outward, side, radius, start, end), shapes, boxes)

    direct = axial(head_radius, straight_stroke)
    driver = axial(driver_radius, straight_stroke+driver_length)
    extra = {}
    if handle is not None:
        end = driver_length + handle.length_mm
        extra["direct_handle"] = axial(handle.radius_mm, straight_stroke+end, driver_length)
    options = []
    for pull in sorted(set(pulls)):
        phases = dict(head=axial(head_radius, pull), tool=axial(driver_radius, pull+driver_length),
                      shift=transfer(head_radius, pull-overall_length, pull),
                      key=transfer(driver_radius, pull, pull+driver_length))
        if handle is not None:
            phases.update(handle=axial(handle.radius_mm, pull+end, driver_length),
                          handle_shift=transfer(handle.radius_mm, pull+driver_length, pull+end))
        options.append(dict(pull_mm=pull, minimum_mm=min(r["minimum_mm"] for r in phases.values()), **phases))
    return dict(direct=direct, direct_driver=driver, side_mm=list(side), options=options, geometry_only=True,
                retention_verified=False, service_authorized=False, **extra)


def screen_routes(shapes, origin, angles, access, driver):
    """The head face is local Z=0. Only the serviced screw has been removed."""
    from .step_access import _cylinder
    from .step_side_exit import _swept_band

    normal = (0., 0., 1.)
    stage = access.staged
    boxes = {k: _enclosing_box(s) for k, s in shapes.items()}
    vertical = _nearest([_cylinder(origin, normal, access.clear_radius_mm, 0., access.clear_height_mm)], shapes, boxes)
    rows = []
    for angle in angles:
        yaw = math.radians(angle)
        side = (stage.park_offset_mm * math.cos(yaw), stage.park_offset_mm * math.sin(yaw), 0.)
        corridor = _nearest(_swept_band(origin, normal, side, stage.side_radius_mm, *stage.side_span_mm), shapes, boxes)
        tool = _nearest(_swept_band(origin, normal, side, driver["driver_radius_mm"],
                                    *driver["transfer"]["driver_span_mm"]), shapes, boxes)
        issues = []
        if vertical["contacts"]:
            issues.append("axial_corridor")
        if corridor["contacts"]:
            issues.append("side_corridor")
        if tool["contacts"] or tool["minimum_mm"] < access.passage_gap_mm:
            issues.append("driver_clearance")
        rows.append(dict(azimuth_deg=angle, offset_mm=side, corridor=corridor, driver=tool, rejected_by=issues))
    return dict(origin_mm=origin, axial=vertical, options=rows)


def choose_routes(sites, angles):
    """Keep each site's maximum lateral reserve, then minimize direction changes."""
    choices = {}
    for site in sites:
        valid = {r["azimuth_deg"]: r["corridor"]["minimum_mm"]
                 for r in site["options"] if not r["rejected_by"]}
        if not valid:
            return None, None
        choices[site["screw"]] = valid
    common = None
    for angle in angles:
        if all(angle in row for row in choices.values()):
            margin = min(row[angle] for row in choices.values())
            if common is None or margin > common["minimum_mm"] + EPS:
                common = dict(azimuth_deg=angle, minimum_mm=margin)
    # At most four sites and sixteen input angles. Resolve ties in supplied order.
    best = {s: {a for a, d in row.items() if d >= max(row.values()) - EPS} for s, row in choices.items()}
    for count in range(1, len(sites)+1):
        for group in combinations(angles, count):
            if all(options.intersection(group) for options in best.values()):
                return {s: next(a for a in group if a in options) for s, options in best.items()}, common
    raise ValueError("incomplete direction search")


def guide_routes(request, report, study, paths):
    from .step_pair import _bounds, _mounted
    from .step_scene import _StepSources

    access = request.access
    if not access or not access.staged or study.driver not in report["access"]["candidates"]:
        raise ValueError("requires an eligible staged driver")
    driver = next(row for row in report["access"]["drivers"] if row["code"] == study.driver)
    stage = access.staged
    if min(stage.side_radius_mm, stage.side_span_mm[1]-stage.side_span_mm[0],
           stage.park_offset_mm, driver["driver_radius_mm"]) <= EPS:
        raise ValueError("service corridor below geometry tolerance")
    snap = request.observation
    sources, shapes = _StepSources(), {}
    for key, identity in snap.parts.items():
        source = paths[identity.sha256, identity.configuration]
        part = sources[source]
        if identity == request.parts.screw:
            retainer = request.mount.retainer
            radius = retainer.head_diameters_mm[1]/2
            height = retainer.screw.length_mm + retainer.head_height_max_mm
            low, high = _bounds(part)
            if math.dist(low, (-radius, -radius, 0)) > EPS or math.dist(high, (radius, radius, height)) > EPS:
                raise ValueError("STEP screw does not match the modelled head face and envelope")
        shapes[key] = _mounted(part, snap.transforms_mm[key][:3])
    sites = []
    for item in report["sites"]:
        screw = item["screw"]
        origin = [row[3] for row in snap.transforms_mm[screw][:3]]
        obstacles = {k: part for k, part in shapes.items() if k != screw}
        sites.append(dict(screw=screw, obstacle_count=len(obstacles),
                          **screen_routes(obstacles, origin, study.azimuths_deg, access, driver)))
    reasons = []
    if not all(site["pilot_pattern"] for site in report["sites"]) or report["other_hit_indices"] or report["unconfirmed_count"]:
        reasons.append("assembly_discrepancy")
    candidate, common = choose_routes(sites, study.azimuths_deg)
    if not candidate:
        reasons.append("missing_route")
    return dict(driver=study.driver, sites=sites, rejected_by=reasons,
                candidate=None if reasons else candidate, common_direction=None if reasons else common,
                static_pose_only=True, product_included=False, export_correspondence_verified=False,
                service_authorized=False, production_release=False)
