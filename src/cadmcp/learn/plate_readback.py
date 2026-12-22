"""Check a saved single-solid plate against a fresh draft from the source STEP."""
from __future__ import annotations

import math

from ..ir.profile_clearance import rounded_geometry
from ..ir.opposed_seats import opposed_seats

_EPS = 0.001  # mm, numerical comparison only


def _same_segment(actual, a, b):
    p, q = actual
    return any(math.dist(p, x) <= _EPS and math.dist(q, y) <= _EPS for x, y in ((a, b), (b, a)))


def _wall(face, a, b, diameter):
    return (face["reversed"] is True and face["closed"] is True and not face["lines"]
            and _span(face, a, b, diameter))


def _span(face, a, b, diameter):
    rims = face["arcs"]
    return (abs(face["diameter_mm"]-diameter) <= _EPS and len(rims) == 2
            and all(abs(r["diameter_mm"]-diameter) <= _EPS for r in rims)
            and _same_segment([r["center_mm"] for r in rims], a, b)
            and math.isclose(face["area_mm2"], math.pi*diameter*math.dist(a, b), rel_tol=1e-6))


def _ring(face, center, normal, inner, outer):
    return (math.dist(face["center_mm"], center) <= _EPS and math.dist(face["normal"], normal) <= 1e-7
            and abs(face["inner_diameter_mm"]-inner) <= _EPS and abs(face["outer_diameter_mm"]-outer) <= _EPS
            and math.isclose(face["area_mm2"], math.pi/4*(outer**2-inner**2), rel_tol=1e-6))


def _round_wall(wall, arc, low, high):
    if (wall["closed"] or wall["reversed"] == arc.convex or len(wall["lines"]) != 2
            or len(wall["arcs"]) != 2 or abs(wall["diameter_mm"]-2*arc.radius) > _EPS
            or not math.isclose(wall["area_mm2"], abs(arc.sweep)*arc.radius*(high-low), rel_tol=1e-6)):
        return False
    for z in (low, high):
        if sum(math.dist(r["center_mm"], (*arc.center, z)) <= _EPS
               and abs(r["diameter_mm"]-2*arc.radius) <= _EPS for r in wall["arcs"]) != 1:
            return False
    return all(sum(_same_segment(line, (*point, low), (*point, high)) for line in wall["lines"]) == 1
               for point in (arc.before, arc.after))


def _disk_faces(part, reading, used_walls, used_rings, issues):
    from ..ir.resolve import disk_rims
    from ..port_joint import _band

    sizes = disk_rims(part.profile, part.thickness, part.finishes, part.holes)
    if sizes is None:
        raise ValueError("unsupported disk profile")
    center = part.profile.data["center"]
    radius = part.profile.data["diameter"]/2
    a, b = (*center, sizes[0]), (*center, part.thickness-sizes[1])
    hits = [i for i, wall in enumerate(reading["walls"]) if wall["closed"] and not wall["reversed"]
            and not wall["lines"] and _span(wall, a, b, 2*radius)]
    if len(hits) == 1:
        used_walls[hits[0]] = "outer"
    else:
        issues.append("disk_wall_mismatch")
    hole, = part.holes
    cones = reading.get("outer_cones", [])
    used = set()
    for side, size in enumerate(sizes):
        end = (*center, side*part.thickness)
        normal = (0, 0, 2*side-1)
        inner = hole.max_dia if side == (hole.face == "top") else hole.drill
        rims = [i for i, ring in enumerate(reading["annuli"])
                if _ring(ring, end, normal, inner, 2*(radius-size))]
        if len(rims) == 1 and rims[0] not in used_rings:
            used_rings.add(rims[0])
        else:
            issues.append("disk_end_mismatch")
        if size:
            hits = [i for i, cone in enumerate(cones)
                    if _band(cone, (a, b)[side], normal, size, radius, radius-size)]
            if len(hits) == 1 and hits[0] not in used:
                used.add(hits[0])
            else:
                issues.append("disk_chamfer_mismatch")
    if len(used) != len(cones):
        issues.append("unexpected_cones")


def _flange_faces(part, flange, reading, used_walls, used_rings, issues):
    from ..port_joint import _band

    center = flange["center"]
    t, top = part.thickness, flange["total"]
    r, u, b = flange["plate"], flange["hub"], flange["bore"]
    low, high, nose = flange["sizes"][:3]
    for radius, a, z in [(r, low, t-high), (u, t, top-nose)]:
        hits = [i for i, w in enumerate(reading["walls"]) if not w["reversed"] and w["closed"]
                and not w["lines"] and _span(w, (*center, a), (*center, z), 2*radius)]
        if len(hits) != 1 or hits[0] in used_walls:
            issues.append("flange_wall_mismatch")
        else:
            used_walls[hits[0]] = "outer"
    if b is None:
        ring = (*center, t), (0, 0, 1), 2*u, 2*(r-high)
        bores = []
        caps = [(0, -1, 0., r-low), (top, 1, 0., u-nose)]
    else:
        entry, exit_ = flange["sizes"][3:]
        ring = (*center, top), (0, 0, 1), 2*(b+exit_), 2*(u-nose)
        bores = [(0, entry, b+entry, b), (top-exit_, exit_, b, b+exit_)]
        caps = [(0, -1, b+entry, r-low), (t, 1, u, r-high)]
    rings = [i for i, face in enumerate(reading["annuli"]) if _ring(face, *ring)]
    if len(rings) == 1:
        used_rings.add(rings[0])
    else:
        issues.append("flange_tip_mismatch")
    for key, expected in (
            ("outer_cones", [(0, low, r-low, r), (t-high, high, r, r-high), (top-nose, nose, u, u-nose)]),
            ("inner_cones", bores)):
        cones = reading.get(key, [])
        used = set()
        for z, length, start, end in expected:
            hits = [i for i, cone in enumerate(cones) if _band(cone, (*center, z), (0, 0, 1), length, start, end)]
            if len(hits) == 1:
                used.add(hits[0])
        if len(used) != len(expected) or len(used) != len(cones):
            issues.append("flange_"+key+"_mismatch")
    planes = reading.get("perforated", [])
    for z, normal, inner, outer in caps:
        expected = [((*center, z), 2*radius) for radius in (inner, outer) if radius]
        openings = [((*site.uv, z), h.cbore[0] if h.cbore and ((z == 0) == (h.face == "bottom")) else h.drill)
                    for h in part.holes if b is None or h.cbore for site in h.instances]
        expected.extend(openings)
        area = math.pi*(outer**2-inner**2-sum((d/2)**2 for _, d in openings))
        matches = [face for face in planes if len(face["normal"]) == 3
                   and math.dist(face["normal"], (0, 0, normal)) < 1e-7
                   and math.isclose(face["area_mm2"], area, rel_tol=1e-6)]
        if len(planes) != 2 or len(matches) != 1 or len(matches[0]["arcs"]) != len(expected) or any(
                sum(math.dist(a["center_mm"], pt) < _EPS and abs(a["diameter_mm"]-d) < _EPS
                    for a in matches[0]["arcs"]) != 1 for pt, d in expected):
            issues.append("flange_opening_mismatch")


def check_saved_plate(part, reading):
    """Expect one complete wall per cut span and one planar annulus per shoulder."""
    walls = reading["walls"]
    rings = reading["annuli"]
    issues = []
    volume = reading["volume_mm3"]
    if not math.isfinite(volume) or volume <= 0:
        raise ValueError("invalid measured volume")
    if not math.isclose(volume, part.volume_mm3, rel_tol=1e-6, abs_tol=1e-4):
        issues.append("volume_mismatch")
    expected = {}
    used_walls, used_rings = {}, set()
    if reading.get("outer_cones") and part.profile.shape != "circle":
        issues.append("unexpected_cones")
    from ..ir.flange import resolved_flange

    flange = resolved_flange(part)
    if not flange and (reading.get("inner_cones") or reading.get("perforated")):
        issues.append("unexpected_flange_faces")
    if flange:
        _flange_faces(part, flange, reading, used_walls, used_rings, issues)
        rounds, plane_count = [], 0
    elif part.pockets:
        if part.finishes and not part.bosses:
            from ..ir.arm_plate import arm_geometry
            faces, _, _ = arm_geometry(part.profile, part.thickness, part.pockets, part.holes, part.finishes)
        else:
            from ..ir.end_step import resolved_step
            faces, _ = resolved_step(part)
        for i, pts in enumerate(faces):
            expected[f"step_face_{i}"] = list(zip(pts, pts[1:]+pts[:1]))
        rounds, plane_count = [], len(faces)
    elif part.bosses:
        from ..ir.raised_plate import raised_geometry

        pad = raised_geometry(part.profile, part.thickness, part.bosses, part.holes, part.finishes)
        if pad is None or part.pockets:
            raise ValueError("unsupported raised plate")
        faces, _ = pad
        for i, pts in enumerate(faces):
            expected[f"pad_face_{i}"] = list(zip(pts, pts[1:]+pts[:1]))
        rounds, plane_count = [], len(faces)
    elif part.profile.shape == "circle":
        _disk_faces(part, reading, used_walls, used_rings, issues)
        rounds, plane_count = [], 0
    elif (part.profile.shape == "rect" and len(part.finishes) == 1
            and part.finishes[0]["type"] == "chamfer" and part.finishes[0]["edges"] == "points"):
        from ..ir.box_chamfers import box_chamfers, edge_keys

        b = part.bbox
        limits = [(b.xmin, b.xmax), (b.ymin, b.ymax), (b.zmin, b.zmax)]
        finish = part.finishes[0]
        faces, _ = box_chamfers(limits, edge_keys(limits, finish["edge_points"]), finish["size"])
        for i, pts in enumerate(faces.values()):
            expected[f"chamfer_face_{i}"] = list(zip(pts, pts[1:]+pts[:1]))
        rounds = []
        plane_count = len(faces)
    else:
        geometry = rounded_geometry(part.profile, part.thickness, part.finishes)
        if geometry is None:
            raise ValueError("unsupported finished plate outline")
        edges, rounds, _ = geometry
        plane_count = len(part.profile.outline)+2
        for side, z in (("bottom", part.bbox.zmin), ("top", part.bbox.zmax)):
            expected[side] = [((*a, z), (*b, z)) for a, b in edges]
    if reading["other_faces"] or len(reading["planes"]) != plane_count:
        issues.append("unexpected_faces")
    used_planes = set()
    for side, segments in expected.items():
        matches = []
        for index, lines in enumerate(reading["planes"]):
            if len(lines) != len(segments):
                continue
            assigned = set()
            for a, b in segments:
                hits = [i for i, edge in enumerate(lines) if _same_segment(edge, a, b)]
                if len(hits) != 1 or hits[0] in assigned:
                    break
                assigned.add(hits[0])
            else:
                matches.append(index)
        if len(matches) != 1 or matches[0] in used_planes:
            issues.append(side+"_outline_mismatch")
        else:
            used_planes.add(matches[0])

    paired = opposed_seats(part.holes, part.thickness)
    for arc in rounds:
        hits = [i for i, w in enumerate(walls) if _round_wall(w, arc, part.bbox.zmin, part.bbox.zmax)]
        if len(hits) != 1 or hits[0] in used_walls:
            issues.append("round_wall_mismatch")
        else:
            used_walls[hits[0]] = "round"
    sites = []
    for group in part.holes:
        for site in group.instances:
            def inward(distance):
                return [p-distance*n for p, n in zip(site.xyz, site.normal, strict=True)]

            entry = site.xyz
            peer = paired.get((group.name, site.index))
            depth = group.depth
            exit_point = inward(depth - (peer[0].cbore[1] if peer else 0))
            if flange and flange["bore"] is not None and group.face == "top":
                low, high = flange["sizes"][-2:]
                entry, exit_point = inward(high), inward(depth-low)
            spans = []
            faults = []
            if group.cbore:
                diameter, depth = group.cbore
                shoulder = inward(depth)
                spans.append(("seat", entry, shoulder, diameter))
                hits = [i for i, r in enumerate(rings) if _ring(r, shoulder, site.normal, group.drill, diameter)]
                if len(hits) != 1 or hits[0] in used_rings:
                    faults.append("shoulder")
                else:
                    used_rings.add(hits[0])
                entry = shoulder
            spans.append(("bore", entry, exit_point, group.drill))
            for label, a, b, diameter in spans:
                hits = [i for i, w in enumerate(walls) if _wall(w, a, b, diameter)]
                owner = (group.name, site.index, label)
                if label == "bore" and peer:
                    owner = min(owner, (peer[0].name, peer[1].index, label))
                if len(hits) != 1 or used_walls.setdefault(hits[0], owner) != owner:
                    faults.append(label)
            sites.append(dict(group=group.name, instance=site.index, entry_mm=site.xyz, issues=faults))
    if len(used_walls) != len(walls) or len(used_rings) != len(rings):
        issues.append("unmatched_native_faces")
    matched = sum(not s["issues"] for s in sites)
    return dict(status="review_only" if sites and matched == len(sites) and not issues else "hold",
                production_release=False, total=len(sites), matched=matched, sites=sites, issues=issues,
                expected_volume_mm3=part.volume_mm3, measured_volume_mm3=volume, epsilon_mm=_EPS)
