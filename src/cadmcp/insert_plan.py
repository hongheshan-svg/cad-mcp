"""Nominal insert seating from resolved IR. No native faces or saved poses are verified."""
from __future__ import annotations

import math

from .ir.assembly import InsertSite
from .ir.assembly_resolve import ResolvedAssembly, apply
from .ir.resolve import ResolvedPart

_MM = 1e-5
_AXIS = 1e-7


def _offset(point, origin, axis):
    delta = [a - b for a, b in zip(point, origin)]
    distance = sum(x * u for x, u in zip(delta, axis))
    return distance, math.dist(delta, [distance * u for u in axis])


def _cylinder(part):
    """Solid one-step shaft or circular extrusion, optionally with both end rims rounded."""
    if (part.shaft_end_tapers or part.shaft_bores or part.end_holes or part.center_holes or part.cross_holes
            or part.flange_holes or part.shaft_chamfer or part.shoulder_fillets or part.shaft_features
            or part.gear or part.holes or part.pockets or part.bosses):
        return None
    if part.base_type == "shaft" and len(part.shaft_steps) == 1:
        length, diameter = part.shaft_steps[0]
        center = (0., 0.)
    elif part.base_type == "extrude" and part.profile and part.profile.shape == "circle":
        length, diameter = part.thickness, part.profile.data["diameter"]
        center = part.profile.data["center"]
    else:
        return None
    rounds = {}
    for finish in part.finishes:
        points = finish.get("edge_points")
        if (finish["type"] != "fillet" or finish["edges"] != "points" or not points
                or not 0 < 2 * finish["size"] < min(length, diameter)):
            return None
        for x, y, z in points:
            end = 0. if z < length / 2 else length
            if abs(z - end) > _MM or abs(math.dist((x, y), center) - diameter / 2) > _MM or end in rounds:
                return None
            rounds[end] = finish["size"]
    if rounds and (len(rounds) != 2 or rounds[0.] != rounds[length]):
        return None
    return center, length, diameter, rounds.get(0., 0.)


def _isolated(part, hole, hit):
    """Conservative stock and cut envelopes. Do not assume a complete wall or floor."""
    if (part.base_type != "extrude" or not part.profile or part.profile.shape not in ("rect", "circle")
            or part.profile.data.get("corner_radius") or part.bosses or hole.at is not None):
        return False
    box = part.bbox
    axis = next(i for i, n in enumerate(hit.normal) if n)
    limits = [(box.xmin, box.xmax), (box.ymin, box.ymax), (box.zmin, box.zmax)]
    plane = [i for i in range(3) if i != axis]
    radius = hole.max_dia / 2
    if (hole.depth >= box.extent(hit.face) or any(
            not limits[i][0] + radius < hit.xyz[i] < limits[i][1] - radius for i in plane)):
        return False
    if part.profile.shape == "circle":
        profile = part.profile.data
        if axis != 2 or math.dist(hit.xyz[:2], profile["center"]) + radius >= profile["diameter"] / 2:
            return False
    for group in part.holes:
        for other in group.instances:
            if other is hit:
                continue
            if group.slot or not other.normal[axis]:
                return False
            if math.hypot(*(hit.xyz[i] - other.xyz[i] for i in plane)) <= radius + group.max_dia / 2:
                return False
    for pocket in part.pockets:
        if axis != 2 or pocket["face"] not in ("top", "bottom"):
            return False
        x0, x1, y0, y1 = pocket["profile"].bbox2d
        x, y, _ = hit.xyz
        if math.hypot(max(x0 - x, 0, x - x1), max(y0 - y, 0, y - y1)) <= radius:
            return False
    # Only remote, explicitly selected vertical outside corner edges are known safe.
    for finish in part.finishes:
        if (axis != 2 or part.profile.shape != "rect" or finish["edges"] != "points"
                or not finish.get("edge_points") or finish.get("arc_count")
                or finish["type"] not in ("chamfer", "fillet")):
            return False
        for x, y, z in finish["edge_points"]:
            if (x not in limits[0] or y not in limits[1] or not box.zmin < z < box.zmax
                    or math.dist(hit.xyz[:2], (x, y)) <= radius + math.sqrt(2) * finish["size"]):
                return False
    return True


def _plan(site, seat, body, plate, cylinder, row):
    issues = row["issues"]
    holes = [(h, inst) for h in plate.holes for inst in h.instances
             if h.type == "simple" and not (h.slot or h.cbore or h.through or h.drill_point_depth)]
    if not holes:
        issues.append("flat_bore_unavailable")
        return
    nearby = [(h, inst) for h, inst in holes
              if math.dist(apply(seat, inst.xyz), site.entry_mm) <= _MM]
    if len(nearby) > 1:
        issues.append("bore_ambiguous")
        return
    if not nearby and len(holes) > 1:
        issues.append("bore_position")
        row["status"] = "mismatch"
        return
    hole, hit = (nearby or holes)[0]
    if not _isolated(plate, hole, hit):
        issues.append("bore_geometry_unavailable")
        return
    center, length, diameter, end_round = cylinder
    chamfer = (hole.csink - hole.drill) / 2 if hole.csink else 0.
    entry = apply(seat, hit.xyz)
    inward = tuple(-sum(a * b for a, b in zip(r[:3], hit.normal)) for r in seat[:3])
    bottom = tuple(x + hole.depth * u for x, u in zip(entry, inward))
    ends = [apply(body, (*center, z)) for z in (0., length)]
    body_axis = [r[2] for r in body[:3]]
    if not all(math.isfinite(x) for x in (*entry, *bottom, *inward, *body_axis, *ends[0], *ends[1],
                                         length, diameter, end_round, hole.drill, chamfer)):
        issues.append("invalid_geometry")
        return
    row.update(entry_mm=list(entry), inward=list(inward), bore_diameter_mm=hole.drill,
               depth_mm=hole.depth, entry_chamfer_mm=chamfer, length_mm=length,
               insert_diameter_mm=diameter, end_round_mm=end_round)
    for field, issue in (("bore_diameter_mm", "bore_diameter"), ("depth_mm", "bore_depth"),
                         ("entry_chamfer_mm", "entry_chamfer"), ("length_mm", "insert_length"),
                         ("insert_diameter_mm", "body_diameter"), ("end_round_mm", "end_round")):
        if abs(row[field] - getattr(site, field)) > _MM:
            issues.append(issue)
    if diameter > hole.drill:
        issues.append("radial_interference")
    if chamfer >= hole.depth:
        issues.append("bore_wall_missing")
    if abs(_offset(entry, site.entry_mm, site.inward)[0]) > _MM:
        issues.append("bore_position")
    bore_ok = (math.dist(inward, site.inward) <= _AXIS and
               all(_offset(p, site.entry_mm, site.inward)[1] <= _MM for p in (entry, bottom)))
    body_ok = (min(math.dist(body_axis, [s * u for u in site.inward]) for s in (-1, 1)) <= _AXIS and
               all(_offset(p, site.entry_mm, site.inward)[1] <= _MM for p in ends))
    if not bore_ok:
        issues.append("bore_axis")
    if not body_ok:
        issues.append("body_axis")
    if bore_ok and body_ok:
        # Compare to the proposed seat itself. Opposite offsets inside the
        # target corridor can still leave the two modeled axes misaligned.
        offsets = [_offset(p, entry, inward) for p in ends]
        row["eccentricity_mm"] = max(r for _, r in offsets)
        if row["eccentricity_mm"] > _MM:
            issues.append("joint_axis")
        else:
            outer, contact = sorted(d for d, _ in offsets)
            gap = hole.depth - contact
            row.update(gap_mm=gap, projection_mm=-outer)
            if abs(gap) > _MM:
                issues.append("gap" if gap > 0 else "penetration")
    row["status"] = "mismatch" if issues else "planned"
    return hole.name, hit.index


def check_insert_plan(sites: list[InsertSite], assembly: ResolvedAssembly,
                      parts: dict[str, ResolvedPart]) -> list[dict]:
    """Check proposed poses only. Positive gap means lift, positive projection protrusion."""
    instances = {i.id: i for i in assembly.instances}
    rows, used = [], {}
    for site in sites:
        row = dict(seat=site.seat, insert=site.insert, status="unavailable",
                   issues=[], gap_mm=None, projection_mm=None)
        rows.append(row)
        seat, body = instances.get(site.seat), instances.get(site.insert)
        if seat is None or body is None:
            row["issues"].append("instance_missing")
            continue
        if not all(i.source.source.startswith("part:") for i in (seat, body)):
            row["issues"].append("source_unavailable")
            continue
        plate, shaft = (parts.get(i.source.source[5:]) for i in (seat, body))
        if plate is None or shaft is None:
            row["issues"].append("part_missing")
            continue
        cylinder = _cylinder(shaft)
        if cylinder is None:
            row["issues"].append("body_geometry_unavailable")
            continue
        bore = _plan(site, seat.transform, body.transform, plate, cylinder, row)
        if bore is not None:
            used.setdefault(("bore", seat.id, bore), []).append(row)
            used.setdefault(("body", body.id), []).append(row)
    for key, refs in used.items():
        if len(refs) > 1:
            for row in refs:
                row["issues"].append(key[0] + "_reused")
                row["status"] = "mismatch"
    return rows
