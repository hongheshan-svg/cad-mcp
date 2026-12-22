"""Match a backing's through counterbores to a neighbor's straight through pilots."""
import math

from ..ir.assembly_resolve import apply
from ..mount_offset import check_offsets
from .step_scene import EPS
from .step_shoulders import measure_step_shoulders


def through_pilots(data):
    report = measure_step_shoulders(data, surface_edges=True)
    if report["source_solid_count"] != 1 or report["excluded_void_shells"] or report["excluded_open_shells"]:
        raise ValueError("expected a single closed neighbor STEP solid")
    return report["plane_to_plane_bores"]


def register_mount(ref, backing, pilots):
    q = ref.through_mount
    holes = [s for s in backing["sites"] if abs(s["bore_diameter_mm"]-q.clearance_mm) <= EPS
             and abs(s["seat_diameter_mm"]-q.recess_mm) <= EPS]
    if (backing["unresolved"] or backing["excluded_open_shells"] or len(holes) != q.expected_count
            or any(s["issues"] or s["termination"] != "outer_plane" or s.get("shoulders") for s in holes)
            or len({s["exit_plane"] for s in holes}) != 1):
        raise ValueError("require one complete, unambiguous backing counterbore group")
    pose = ref.backing_from_part_mm[:3]
    sites, used = [], set()
    normal = None
    for h in holes:
        start, end = h["entry_mm"], h["exit_mm"]
        distance = math.dist(start, end)
        axis = [(y-x)/distance for x, y in zip(start, end)]
        if normal is None:
            normal = axis
        if math.dist(normal, axis) > 1e-9:
            raise ValueError("require parallel backing holes")
        hits = []
        for i, ends in enumerate(pilots):
            for pilot in ends:
                if abs(pilot["pilot_diameter_mm"]-q.pilot_mm) > EPS or pilot["identified_shoulder"]:
                    continue
                inward = [math.sumprod(row[:3], pilot["inward"]) for row in pose]
                point = apply(pose, pilot["rim_center_mm"])
                delta = [a-b for a, b in zip(point, end)]
                # Associate only an opposing, flush entry within the clearance rim.
                # Never choose a nearest match from several plausible pilots.
                if (abs(math.sumprod(axis, delta)) <= EPS and math.dist(inward, axis) <= 1e-9
                        and math.hypot(*delta) < h["bore_diameter_mm"]/2):
                    hits.append((i, point, pilot))
        if len(hits) != 1 or hits[0][0] in used:
            raise ValueError("require a unique flush through pilot at every backing hole")
        i, point, pilot = hits[0]
        used.add(i)
        sites.append(dict(shoulder_face=h["shoulder_face"], tap_face=pilot["plane_face"],
                          pilot_wall_faces=pilot["wall_faces"], tap_entry_mm=point,
                          clearance_exit_mm=end, clearance_mm=h["bore_diameter_mm"],
                          web_mm=math.dist(h["shoulder_mm"], end),
                          recess_mm=h["seat_diameter_mm"], recess_depth_mm=h["seat_depth_mm"],
                          pilot_mm=pilot["pilot_diameter_mm"], pilot_depth_mm=pilot["straight_depth_mm"]))
    if len({s["tap_face"] for s in sites}) != 1:
        raise ValueError("require one common tapped mounting face")
    return check_offsets(q, sites, normal, eps=EPS)


def gauge_mount(ref, mount, backing, neighbor):
    """Check actual bodies, including after STEP export. Exclude the intended head seat."""
    from .step_access import _cylinder
    from .step_pair import _common

    axis = mount["inward"]
    checks, failures = [], set()
    for site in mount["sites"]:
        origin = site["tap_entry_mm"]
        web, recess = site["web_mm"], site["recess_depth_mm"]
        inset = 10*EPS
        if min(web, recess, site["pilot_mm"]/2, site["pilot_depth_mm"]) <= 2*inset:
            raise ValueError("through mounting detail below gauge resolution")
        result = {}
        for role, solid, low, high, radius in (
                ("pilot", neighbor, 0., site["pilot_depth_mm"], site["pilot_mm"]/2-inset),
                ("shank", backing, -web, 0., ref["shank_mm"]/2),
                ("head", backing, -web-recess, -web, ref["head_mm"]/2)):
            probe = _cylinder(origin, axis, radius, low+inset, high-inset)
            volume = _common(probe, solid)
            result[role+"_overlap_mm3"] = volume
            if volume:
                failures.add(f"neighbor_{role}_gauge")
        checks.append(result)
    return dict(sites=checks, inset_mm=inset, failures=sorted(failures))
