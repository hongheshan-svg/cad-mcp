"""Bound a rigid tilt about a guide's floor centre followed by positive axial lift."""
import math
from itertools import product

from ..ir.assembly_resolve import apply
from .channel_guide_fit import EPS, _slice, _spigot_diameter
from .step_pair import _bounds, _common, _mounted
from .translation import _distance


def _radius(bounds, pivot):
    return max(math.dist(pt, pivot) for pt in product(*zip(*bounds)))


def _radial_limit(height, radius, available):
    """Largest centred tilt satisfying h*tan(a) + r*(sec(a)-1) <= available."""
    if available < 0:
        return None
    # Solve in tan(a/2) and rationalize the positive root near zero.
    t = available/(height+math.hypot(height, math.sqrt(available*(2*radius+available))))
    return math.degrees(2*math.atan(t))


def prepare_pose(info, host, x, frame):
    config = info["request"]
    pose = config["pose"]
    floor, top = info["floor_mm"], info["top_mm"]
    pivot = (x, 0., floor)
    angle = math.radians(pose["tilt_deg"])
    low, high = pose["lift_mm"]
    bounds = _bounds(host)
    radius = max(math.hypot(u-x, v) for u, v, _ in product(*zip(*bounds)))
    # z' = floor + (z-floor) cos(t) + lift + signed transverse offset * sin(t).
    # Include every original height that could enter the plate, even from below.
    fall = radius*math.sin(angle)
    bottom = floor-(floor+high+fall)/math.cos(angle)
    ceiling = floor+(top-floor+fall)/math.cos(angle)
    if bottom < bounds[0][2]-EPS or floor <= high+fall:
        raise ValueError("tilt or lift exceeds verified locating band")
    band = _slice(host, bottom, floor)
    if abs(_spigot_diameter(band, x, floor, bottom)-info["spigot_mm"]) > EPS:
        raise ValueError("locating diameter changes below guide")
    shoulder = _slice(host, floor, ceiling)
    # Intersection of a tilted infinite cylinder and a horizontal plane
    # has major radius r/cos(t). The furthest section is at z=0.
    r = config["spigot_limits_mm"][1]/2
    drift = (floor+high)*math.tan(angle) + r*(1/math.cos(angle)-1)
    radial = _radial_limit(floor+high, r, info["min_radial_gap_mm"]-config["min_radial_gap_mm"])
    lever = max(abs(corner[2]-floor) for corner in bounds)
    return dict(host_shape=host, extended_band=band, extended_shoulder=shoulder,
                pose=dict(pivot_plate_mm=pivot, pivot_assembly_mm=apply(frame, pivot),
                          tilt_deg=pose["tilt_deg"], lift_mm=[low, high],
                          max_axial_lever_mm=lever, end_axis_shift_mm=lever*math.sin(angle),
                          radial_only_limit_deg=radial,
                          source_height_range_mm=[bottom, ceiling],
                          floor_lift_bound_mm=fall, minimum_engagement_mm=floor-high-fall,
                          radial_loss_mm=drift, radial_gap_lower_mm=info["min_radial_gap_mm"]-drift,
                          pivot_offset_mm=high*math.tan(angle)))


def pose_loss(guide, bounds, angular_loss=0.):
    """Any already indexed point can first move by angular_loss around its port."""
    if not guide:
        return 0.
    loss = guide["report"]["position_loss_mm"]
    if "pose" not in guide:
        return loss
    pose = guide["pose"]
    radius = _radius(bounds, pose["pivot_assembly_mm"]) + angular_loss
    return (loss + pose["lift_mm"][1] + pose["pivot_offset_mm"]
            + 2*radius*math.sin(math.radians(pose["tilt_deg"])/2))


def check_pose(guide, seat):
    from .fitting_index import _rotation

    info, pose = guide["report"], guide["pose"]
    config = info["request"]
    pivot = pose["pivot_plate_mm"]
    low, high = pose["lift_mm"]
    angle = pose["tilt_deg"]
    failures, probes, bands = [], [], {}
    if pose["radial_gap_lower_mm"] < config["min_radial_gap_mm"]-1e-9:
        failures.append("tilted_guide_gap")
    if low < pose["floor_lift_bound_mm"]:
        # A failed sufficient bound alone cannot establish a collision.
        for axis in ((1., 0., 0.), (0., 1., 0.)):
            for sign in (-1, 1):
                rot = _rotation(pivot, axis, sign*angle)
                rot[2][3] += low
                hit = _common(_mounted(guide["host_shape"], rot), seat)
                probes.append(dict(axis=axis, tilt_deg=sign*angle, lift_mm=low, overlap_mm3=hit))
        failures.append("tilted_seat_overlap" if any(p["overlap_mm3"] > EPS for p in probes)
                        else "tilted_seat_unresolved")
    upper = _slice(seat, info["floor_mm"], info["top_mm"])
    for name in ("extended_band", "extended_shoulder"):
        body = guide[name]
        gap, overlap = _distance(body, upper, (0., 0., 0.))
        radius = _radius(_bounds(body), pivot)
        displacement = high + 2*radius*math.sin(math.radians(angle)/2)
        remaining = gap - info["position_loss_mm"] - pose["pivot_offset_mm"] - displacement - EPS
        bands[name] = dict(gap_mm=gap, displacement_mm=displacement, gap_lower_mm=remaining)
        if overlap or remaining < config["shoulder_gap_mm"]:
            failures.append("tilted_"+name+"_clearance")
    return dict(pose, side_checks=bands, floor_probes=probes, failures=failures,
                floor_contact_verified=False, scope="geometric_clearance_only")
