"""Nominal distance between perpendicular side drills and counterbore recesses.

Only report pairs for which projection gives an exact 3D distance. A positive
distance between these two cuts cannot certify stock left by other features.
"""
import math
from decimal import Decimal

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


def _position_inputs(part, groups, position):
    # Drawing zones are diametral. A zone alone does not establish that two
    # patterns share a datum frame or cover the tool axis over its entire depth.
    floors = {}
    for tol in part.geotols:
        name = tol["target"].removeprefix("hole:")
        if tol["kind"] == "hole" and tol["type"] == "position" and name in groups:
            value = tol["value"]
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"invalid position zone for {name}")
            floors[name] = max(floors.get(name, 0.), value / 2)
    if position is not None:
        if set(position.radial_mm) != groups:
            raise ValueError(f"cross position requires exactly these groups: {sorted(groups)}")
        for name, floor in floors.items():
            if position.radial_mm[name] < floor:
                raise ValueError(f"radial budget below drawing position radius for {name}")
    return floors


def tap_cross_webs(part, taps, *, min_web_mm=None, pilot_error_mm=0., thread_error_mm=0., position=None):
    """Compare a blind tap group with perpendicular through cylinders in a rectangular post.

    The plane through the tap axis normal to the through axis contains the
    widest drill section. The through cylinder spans that plane, so distance
    to its disk there is exact for the two idealised cutting envelopes.
    """
    rows, skipped = [], []
    depth = taps.depth + max(pilot_error_mm, (taps.pilot_depth_tolerance or (0, 0))[1])
    thread = taps.thread_depth + max(thread_error_mm, (taps.thread_depth_tolerance or (0, 0))[1])
    axis = next(i for i, n in enumerate(taps.instances[0].normal) if n)
    groups = {h.name for h in part.holes if h.through and any(not i.normal[axis] for i in h.instances)}
    if position and (not groups or min_web_mm is None or min_web_mm <= 1e-6):
        raise ValueError("cross position requires perpendicular through holes and min_cross_web_mm above 1e-6")
    floors = _position_inputs(part, groups | {taps.name} if groups else set(), position)
    budgets = {}
    for hole in part.holes:
        if not hole.through:
            continue
        for face in hole.instances:
            if face.normal[axis]:
                continue
            through = next(i for i, n in enumerate(face.normal) if n)
            across = 3 - axis - through
            for side in taps.instances:
                target = f"{taps.name}[{side.index}]~{hole.name}[{face.index}]"
                plane = (face.xyz[through] - side.xyz[through]) * face.normal[through]
                if (not 0 <= plane <= hole.depth or hole.slot or hole.cbore or hole.csink
                        or taps.csink or hole.at is not None or taps.at is not None or hole.tolerance):
                    skipped.append(target)
                    continue
                u = (side.xyz[axis] - face.xyz[axis]) * side.normal[axis]
                v = abs(side.xyz[across] - face.xyz[across])
                diameter = max(hole.nominal, hole.drill) + max(0., (hole.diameter_tolerance or (0, 0))[1])

                def gap(point):
                    return max(0., math.dist((u, v), point) - diameter / 2)

                flat, full = _drill_section(u, v, taps.drill / 2, depth, taps.drill_point_depth)
                thread_end, _ = _drill_section(u, v, taps.nominal / 2, thread, 0.)
                pilot_gap, thread_gap = gap(full), gap(thread_end)
                wall = min(pilot_gap, thread_gap)
                region = "thread" if thread_gap < pilot_gap else "tip" if pilot_gap < gap(flat) else "pilot"
                # Distance between sets can decrease by at most the sum of
                # their displacements. Keep the signed bound distinct from contact.
                lower = budget = None
                if position:
                    available = (Decimal(str(wall)) - Decimal(str(position.radial_mm[taps.name]))
                                 - Decimal(str(position.datum_transfer_mm)))
                    lower = float(available - Decimal(str(position.radial_mm[hole.name])))
                    budget = float(available - Decimal(str(min_web_mm)))
                    budgets[hole.name] = min(budgets.get(hole.name, math.inf), budget)
                status = ("contact_or_overlap" if wall <= 1e-6 else
                          "below_minimum" if min_web_mm is not None and wall < min_web_mm else
                          "position_margin_short" if lower is not None and (lower <= 1e-6 or lower < min_web_mm)
                          else "separate")
                rows.append(dict(target=target, wall_mm=wall, limiting=region, status=status,
                                 lower_bound_mm=lower, through_radial_budget_mm=budget,
                                 cylinder_wall_mm=gap(flat), pilot_with_tip_wall_mm=pilot_gap,
                                 thread_envelope_wall_mm=thread_gap, through_envelope_mm=diameter))
    return dict(pairs=rows, unchecked=skipped, min_web_mm=min_web_mm,
                pilot_depth_mm=depth, thread_depth_mm=thread,
                minimum_mm=min((r["wall_mm"] for r in rows), default=None),
                position=position.model_dump(mode="json") if position else None,
                drawing_radial_min_mm=floors, position_missing=bool(floors and not position),
                through_radial_budget_mm=budgets if position and not skipped else None,
                minimum_lower_bound_mm=min((r["lower_bound_mm"] for r in rows), default=None)
                if position and not skipped else None,
                limits="仅比较正交通孔与盲孔包络，孔位下界仅按显式输入计算，未含牙型、倒角及其他切除，不作强度依据。")
