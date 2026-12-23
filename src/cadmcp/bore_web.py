"""Nominal distance between perpendicular side drills and counterbore recesses.

Only report pairs for which projection gives an exact 3D distance. A positive
distance between these two cuts cannot certify stock left by other features.
"""
import math

from .ir.resolve import SIDE_AXIS, ResolvedPart


def _clamp(x, lo, hi):
    return min(hi, max(lo, x))


def _disk_edge(center, radius, point):
    """Closest point in a closed disk to a coplanar point, including contact."""
    distance = math.dist(center, point)
    if distance <= radius:
        return point
    return tuple(c + (p - c) * radius / distance for c, p in zip(center, point))


def _drill_section(u, v, radius, length, tip):
    """Project onto the rectangular pilot and optional triangular drill point.

    u is depth from the mouth, v is unsigned offset perpendicular to the
    axis. For v >= 0 only the upper flank can improve on the pilot.
    """
    cylinder = (_clamp(u, 0., length), min(v, radius))
    if not tip or u <= length:
        return cylinder, cylinder
    if (u - length) * radius + v * tip <= radius * tip:
        return cylinder, (u, v)
    t = _clamp(((u - length) * tip + (radius - v) * radius) / (tip**2 + radius**2), 0., 1.)
    return cylinder, (length + t * tip, radius * (1. - t))


def _pair(seat, face, drill, side):
    diameter, depth = seat.cbore
    axis, sign = SIDE_AXIS[side.face]
    across = 1 - axis
    u = (side.xyz[axis] - face.xyz[axis]) * sign
    v = face.xyz[across] - side.xyz[across]
    z = (face.xyz[2] - side.xyz[2]) * face.normal[2]
    radius = drill.drill / 2
    if 0 <= z <= depth:
        # The plane at the side axis contains the widest section of the
        # entire drill and a full disk of the recess. Both projected nearest
        # points therefore belong to the original solids at this same Z.
        center = (*face.xyz[:2], side.xyz[2])
        flat, full = _drill_section(u, abs(v), radius, drill.depth, drill.drill_point_depth)
        cylinder_gap = max(0., math.dist((u, abs(v)), flat) - diameter / 2)
        p = list(side.xyz)
        p[axis] -= sign * full[0]
        p[across] += math.copysign(full[1], v)
        pilot = tuple(p)
        recess = _disk_edge(center, diameter / 2, pilot)
        section = "side_axis"
    elif 0 <= u <= drill.depth:
        # The plane through the recess axis intersects the full-diameter
        # portion of the drill. The cone projects inside this disk.
        center = list(side.xyz)
        center[axis] = face.xyz[axis]
        p = list(face.xyz)
        p[across] -= _clamp(v, -diameter / 2, diameter / 2)
        p[2] -= face.normal[2] * _clamp(z, 0., depth)
        recess = tuple(p)
        pilot = _disk_edge(center, radius, recess)
        cylinder_gap = math.dist(pilot, recess)
        section = "seat_axis"
    else:
        # Skew end-to-end cases have no common full section.
        return None
    wall = math.dist(pilot, recess)
    return dict(target=f"{seat.name}[{face.index}]~{drill.name}[{side.index}]",
                seat=seat.name, seat_index=face.index, side=drill.name, side_index=side.index,
                section=section, seat_entry_mm=face.xyz, side_entry_mm=side.xyz,
                seat_witness_mm=recess, side_witness_mm=pilot,
                seat_radius_mm=diameter / 2, seat_depth_mm=depth,
                side_radius_mm=radius, side_depth_mm=drill.depth,
                drill_point_depth_mm=drill.drill_point_depth,
                cylinder_wall_mm=cylinder_gap, wall_mm=wall,
                tip_reduces_wall=wall < cylinder_gap - 1e-9,
                status="contact_or_overlap" if wall <= 1e-9 else "separate",
                limits="仅比较侧孔底钻及已建模钻尖与柱形沉孔段。未计螺纹、沉孔下方孔段、其他切除及加工偏差。")


def counterbore_webs(part: ResolvedPart) -> list[dict]:
    """Exact cut-to-cut distances in mm, with zero-based hole instance indices.

    For a missing pair the distance is unknown. Zero means contact or overlap,
    without a penetration depth. Exclude through side drills, slots, stepped
    side drills and features on auxiliary planes.
    """
    if part.base_type != "extrude" or part.bosses:
        return []
    holes = [h for h in part.holes if h.at is None and not (h.plate_box or h.slot or h.csink)]
    sides = [(h, inst) for h in holes if h.face in SIDE_AXIS and not h.through and not h.cbore
             for inst in h.instances]
    rows = []
    for seat in holes:
        if not seat.cbore or seat.face not in ("top", "bottom"):
            continue
        for face in seat.instances:
            for drill, side in sides:
                if (row := _pair(seat, face, drill, side)) is not None:
                    rows.append(row)
    return rows
