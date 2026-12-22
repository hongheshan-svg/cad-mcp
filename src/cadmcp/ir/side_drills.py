"""Nominal sections of blind drills entering the sides of a straight extrusion."""
from __future__ import annotations

import math
from itertools import combinations

from .profile_clearance import segment_distance
from .resolve import SIDE_AXIS, ResolvedPart, face_plane, point_in_polygon


def _segments(points):
    return zip(points, points[1:] + points[:1], strict=True)


def _seat_contact(face, seat_radius, seat_depth, side, radius, length):
    """Clip a lateral cylinder to a perpendicular seat, measuring from the side entry."""
    axis, sign = SIDE_AXIS[side.face]
    across = 1 - axis
    along = (side.xyz[axis] - face.xyz[axis]) * sign
    inward = (face.xyz[2] - side.xyz[2]) * face.normal[2]
    v = min(max(0., inward), seat_depth)
    dz = abs(v - inward)
    if dz > radius + 1e-8:
        return None
    # The nearest seat layer gives the widest lateral chord. The distance
    # from this chord to the seat axis fixes the first and last contact.
    b = math.sqrt(max(0., radius ** 2 - dz ** 2))
    gap = max(0., abs(face.xyz[across] - side.xyz[across]) - b)
    if gap > seat_radius + 1e-8:
        return None
    reach = math.sqrt(max(0., seat_radius ** 2 - gap ** 2))
    if along + reach < -1e-8:
        return None
    first = max(0., along - reach)
    if first > length + 1e-8:
        return dict(first_mm=first, intersects=False)
    u = min(max(0., along), length)
    a = math.sqrt(max(0., seat_radius ** 2 - (u - along) ** 2))
    lo = max(face.xyz[across] - a, side.xyz[across] - b)
    hi = min(face.xyz[across] + a, side.xyz[across] + b)
    witness = list(side.xyz)
    witness[axis] -= sign * u
    witness[across] = (lo + hi) / 2
    witness[2] = face.xyz[2] - face.normal[2] * v
    return dict(first_mm=first, intersects=True, witness_mm=witness,
                transverse_overlap_mm=max(0., hi - lo), side_depth_mm=u, seat_depth_mm=v)


def counterbore_crossings(part: ResolvedPart) -> list[dict]:
    """Check the drill cylinder and nominal thread envelope separately, in mm.

    The widest common transverse sections occur at the closest allowed X
    (or Y) and Z independently. Only positive evidence of contact is reported.
    This excludes drill points, the actual helix and the pilot below the seat.
    """
    if part.base_type != "extrude" or part.pockets or part.bosses:
        return []
    sides = []
    for hole in part.holes:
        if (hole.face in SIDE_AXIS and not hole.through and hole.at is None
                and not (hole.slot or hole.cbore or hole.csink or hole.plate_box)):
            sides.extend((hole, inst) for inst in hole.instances)
    rows = []
    candidates = [h for h in part.holes if h.cbore and h.face in ("top", "bottom")
                  and not h.plate_box and (h.at is None or
                      (h.intermediate_recesses and abs(h.at-face_plane(h.face, part.bbox)) < 1e-7))]
    # Each narrower cylinder extends from the same entry. Earlier, wider
    # recesses already include this material, so report only the first hit.
    seen = set()
    for seat, (diameter, depth) in ((h, level) for h in candidates for level in (h.cbore, *h.intermediate_recesses)):
        for face in seat.instances:
            for drill, side in sides:
                key = (seat.name, face.index, drill.name, side.index)
                if key in seen:
                    continue
                args = face, diameter / 2, depth, side
                pilot = _seat_contact(*args, drill.drill / 2, drill.depth)
                thread = None
                if drill.type == "tapped" and drill.thread_depth:
                    thread = _seat_contact(*args, drill.nominal / 2, drill.thread_depth)
                drill_hit = bool(pilot and pilot["intersects"])
                if not drill_hit and not (thread and thread["intersects"]):
                    continue
                contact = pilot if drill_hit else thread
                row = dict(target=f"{seat.name}[{face.index}]~{drill.name}[{side.index}]",
                           witness_mm=contact["witness_mm"], transverse_overlap_mm=contact["transverse_overlap_mm"],
                           seat_depth_mm=contact["seat_depth_mm"], drill_intersects=drill_hit)
                if drill_hit:
                    row.update(drill_depth_mm=pilot["side_depth_mm"], drill_first_mm=pilot["first_mm"])
                if thread:
                    row.update(thread_envelope_intersects=thread["intersects"],
                               thread_envelope_first_mm=thread["first_mm"],
                               thread_end_to_contact_mm=thread["first_mm"] - drill.thread_depth)
                seen.add(key)
                rows.append(row)
    return rows


def drill_section(hole, instance):
    # Project onto the extrusion profile. Every point in this footprint also
    # belongs to the cut in the plane through the drill axis at instance.xyz[2].
    x, y, _ = instance.xyz
    nx, ny, _ = instance.normal
    radius = hole.drill / 2

    def point(depth, offset):
        return x - nx * depth - ny * offset, y - ny * depth + nx * offset

    tip = [point(hole.depth + hole.drill_point_depth, 0)] if hole.drill_point_depth else []
    return [point(0, radius), point(hole.depth, radius), *tip, point(hole.depth, -radius), point(0, -radius)]


def _profile_gap(outline, instance, section):
    axis, _ = SIDE_AXIS[instance.face]
    plane = instance.xyz[axis]
    u = instance.uv[0]
    on_face = False
    best = math.inf
    nearest = None
    for a, b in _segments(outline):
        if abs(a[axis] - plane) < 1e-8 and abs(b[axis] - plane) < 1e-8:
            lo, hi = sorted((a[1 - axis], b[1 - axis]))
            on_face |= lo <= u <= hi
            continue  # The opening is intentionally on this surface.
        # Include the mouth segment. In a concave profile an opening may
        # straddle a notch even when its centre is on a valid entry edge.
        gap = min(segment_distance(a, b, p, q) for p, q in _segments(section))
        if gap < best:
            best, nearest = gap, [a, b]
    if not on_face:
        return {"wall_mm": 0., "status": "no_entry_face"}
    return {"wall_mm": best, "nearest_edge_mm": nearest,
            "status": "contact_or_breakout" if best <= 1e-6 else "separate"}


def side_drill_clearances(part: ResolvedPart) -> list[dict]:
    """Check the stock perimeter and coplanar drill pairs on distinct faces.

    The 2D distances are exact in the common axial plane. Do not infer 3D
    clearance for skew axes, additional features or actual thread envelopes.
    """
    profile = part.profile
    if (part.base_type != "extrude" or not profile or profile.shape not in ("polygon", "rect")
            or profile.data.get("corner_radius") or part.pockets or part.bosses):
        return []
    if part.finishes:
        from .resolve import _polygon_end_chamfers

        # Only use the untrimmed drill section when every finishing prism
        # was bounded and proved disjoint from every hole (including tips).
        if profile.shape != "polygon" or not _polygon_end_chamfers(
                profile, part.bbox, part.finishes, part.holes):
            return []
    rows, cuts = [], []
    for h in part.holes:
        if (h.face not in SIDE_AXIS or h.through or h.plate_box or h.at is not None
                or h.slot or h.csink or h.cbore):
            continue
        for inst in h.instances:
            target = f"{h.name}[{inst.index}]"
            section = drill_section(h, inst)
            cuts.append((inst, target, section))
            rows.append({"kind": "profile", "target": target, "face": h.face, "entry_mm": inst.xyz,
                         "drill_mm": h.drill, "depth_mm": h.depth, "point_mm": h.drill_point_depth,
                         **_profile_gap(profile.outline, inst, section)})
    for (a, first, sa), (b, second, sb) in combinations(cuts, 2):
        if a.face == b.face or abs(a.xyz[2] - b.xyz[2]) > 1e-9:
            continue
        gap = min(segment_distance(p, q, r, s) for p, q in _segments(sa) for r, s in _segments(sb))
        if point_in_polygon(sa[0], sb) or point_in_polygon(sb[0], sa):
            gap = 0.
        rows.append({"kind": "pair", "target": f"{first}~{second}", "wall_mm": gap,
                     "status": "contact_or_intersection" if gap <= 1e-6 else "separate"})
    return rows
