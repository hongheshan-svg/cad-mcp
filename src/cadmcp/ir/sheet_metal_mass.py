"""Flat window and fork plates, and folded channels with independent cuts."""
from __future__ import annotations

import math
from itertools import combinations

from .resolve import _hole_volume, face_plane


def slotted_angle(p):
    """One constant-section bend, with through slots clear of the bend tangents."""
    if (p.base_type != "sheet_metal" or p.tray or len(p.bends) != 1 or not p.holes
            or p.profile.shape != "rect" or p.profile.data["corner_radius"] or p.pockets or p.bosses
            or len(p.finishes) > 1 or any(f["type"] not in {"chamfer", "fillet"}
                                        or f["edges"] != "sheet_metal_free_corners" for f in p.finishes)):
        return None
    bend, = p.bends
    if bend["expect_z"] is None or bend["radius"] <= 0:
        return None
    edge, t = bend["edge"], p.thickness
    x0, x1, y0, y1 = p.profile.bbox2d
    cross = 1 if edge in ("front", "back") else 0
    sign = 1 if edge in ("front", "left") else -1
    start = ((x0, y0) if sign == 1 else (x1, y1))[cross]
    span = (x1-x0, y1-y0)[cross]
    tangent = t + bend["radius"]
    corner = p.finishes[0]["size"] if p.finishes else 0.
    if (min(span, bend["length"]) <= tangent+corner or (x1-x0 if cross else y1-y0) <= 2*corner):
        return None
    count = 0
    for h in p.holes:
        if (not h.slot or not h.through or h.depth != t or h.at is not None
                or h.face not in ("top", "bottom", edge) or h.cbore or h.csink or h.drill_point_depth):
            return None
        for i in h.instances:
            a, b, r = h.capsule(i)
            for point in (a, b):
                if h.face == edge:
                    reach = point[1] if bend["direction"] == "up" else t-point[1]
                else:
                    reach = sign*(point[cross]-start)
                if reach-r <= tangent:
                    return None
            count += 1
    if count > 128:
        return None
    return dict(edge=edge, cross=cross, start=start, sign=sign, span=span, slots=count)


def window_plan(p):
    if (p.base_type in {"sheet_metal", "extrude"} and p.profile and p.pockets
            and not (p.bends or p.bosses or p.gear or p.tube_stock or p.cylinder_seat or p.casting or p.tray)):
        plan = window_geometry(p.profile, p.thickness, p.pockets, p.holes, p.finishes)
        if plan and math.isclose(plan["volume"], p.volume_mm3, rel_tol=1e-9, abs_tol=1e-6):
            return plan


def window_geometry(profile, thickness, pockets, holes, finishes):
    """Flat rectangular stock, independent through windows/notches and upright rounds.

    Count the occupied quadrants at each corner *after* cutting. A concave
    fillet restores material. Decline intersecting or only partly known cuts.
    """
    if (profile.shape != "rect" or profile.data["corner_radius"] or not pockets
            or any(pk["face"] != "top" or pk["at"] is not None or not pk["through"]
                   or pk["depth"] != thickness or pk["profile"].shape != "rect"
                   or pk.get("entry_flare") for pk in pockets)):
        return None
    left, right, bottom, top = profile.bbox2d
    cuts, rounded, bores = [], [], []
    for pk in pockets:
        box = pk["profile"].bbox2d
        a, b, c, d = box
        edge = min(a-left, right-b, c-bottom, top-d)
        if (edge < 0 or (a == left and b == right) or (c == bottom and d == top)
                or any(a <= v and b >= u and c <= z and d >= w for u, v, w, z in cuts)):
            return None
        if pk["profile"].data["corner_radius"]:
            if edge == 0:
                return None
            rounded.append(box)
        cuts.append(box)

    def gap(x, y, box):
        a, b, c, d = box
        return math.hypot(max(0., a-x, x-b), max(0., c-y, y-d))

    for h in holes:
        if (not h.through or h.depth != thickness or h.at is not None or h.face != "top"
                or h.type not in {"simple", "tapped", "clearance", "countersink"}
                or h.slot or h.cbore or h.drill_point_depth or h.intermediate_recesses
                or h.drill_point_exit_depth is not None
                or h.csink and not 0 < (h.csink-h.drill)/2 <= thickness+1e-8):
            return None
        radius = (h.csink or h.drill)/2
        for inst in h.instances:
            x, y = inst.xyz[:2]
            if (min(x-left, right-x, y-bottom, top-y) <= radius
                    or any(gap(x, y, box) <= radius for box in cuts)
                    or any(math.hypot(x-u, y-v) <= radius+r for u, v, r in bores)):
                return None
            bores.append((x, y, radius))

    quadrants = {(-1, -1), (-1, 1), (1, -1), (1, 1)}
    rounds, patches = {}, []
    area = profile.area - math.fsum(pk["profile"].area for pk in pockets)
    for f in finishes:
        if f["type"] != "fillet" or f["edges"] != "points" or not f["edge_points"]:
            return None
        r = f["size"]
        for x, y, z in f["edge_points"]:
            if (abs(z-thickness/2) > 1e-7 or (x, y) in rounds
                    or any(max(abs(x-u), abs(y-v)) <= r+s for u, v, s in patches)):
                return None
            # No other wall or rounded window may enter the local square.
            occupied = set()
            for i, (a, b, c, d) in enumerate([profile.bbox2d, *cuts]):
                if a >= x+r or b <= x-r or c >= y+r or d <= y-r:
                    continue
                if ((a, b, c, d) in rounded or any(0 < abs(v) < r for v in (a-x, b-x, c-y, d-y))):
                    return None
                inside = {(u, v) for u, v in quadrants if a < x+u*r/2 < b and c < y+v*r/2 < d}
                occupied = occupied - inside if i else inside
            if len(occupied) not in (1, 3):
                return None
            (dx, dy), = occupied if len(occupied) == 1 else quadrants - occupied
            patch = (*sorted((x, x+dx*r)), *sorted((y, y+dy*r)))
            if any(gap(u, v, patch) <= s for u, v, s in bores):
                return None
            area += (len(occupied)-2) * (1-math.pi/4) * r*r
            rounds[x, y] = r
            patches.append((x, y, r))
    return dict(rounds=rounds, volume=area*thickness-math.fsum(_hole_volume(h) for h in holes))


def fork_volume(profile, thickness, pocket, holes, finishes):
    """Rectangular flat stock with a +Y through notch and independent inner slots.

    Accept only straight-wall breakout, four rounded corners, rounded lips and
    one or two rounds on opposite outside loops. Do not remove the cutter overtravel.
    """
    pr = pocket["profile"]
    if (profile.shape != "rect" or profile.data["corner_radius"] or pr.shape != "slot"
            or pocket["face"] != "top" or not pocket["through"] or pocket["at"] is not None
            or pr.data["angle"] % 180 != 90 or len(finishes) not in (3, 4)
            or any(f["type"] != "fillet" for f in finishes)):
        return None
    corners, lips, *rounds = finishes
    if (corners["edges"] != "points" or lips["edges"] != "points"
            or any(f["edges"] not in ("top_outer", "bottom_outer") for f in rounds)
            or len({f["edges"] for f in rounds}) != len(rounds)):
        return None
    left, right, low, high = profile.bbox2d
    a, b, bottom, _ = pr.bbox2d
    c, l = corners["size"], lips["size"]
    radii = [f["size"] for f in rounds]
    e = max(radii)
    radius = pr.data["width"] / 2
    span, height = right - left, high - low
    inset = high - bottom - radius
    if not (0 < min(radii) and e <= min(c, l) and sum(radii) < thickness and l < inset <= pr.data["length"] - 2 * radius + 1e-8
            and min(a - left, right - b) > c + l and 2*c < height and bottom > low + 2*e):
        return None
    if ({tuple(pt) for pt in corners["edge_points"]} !=
            {(x, y, thickness/2) for x in (left, right) for y in (low, high)}
            or {tuple(pt) for pt in lips["edge_points"]} != {(x, high, thickness/2) for x in (a, b)}):
        return None
    # Bound each vertical inner slot away from the notch, corners and outer round.
    boxes = []
    for h in holes:
        if not (h.slot and h.slot["angle"] % 180 == 90 and h.through and h.face == "top" and h.depth == thickness):
            return None
        w = h.slot["width"] / 2
        t = w + h.slot["length"] / 2
        for inst in h.instances:
            x, y = inst.uv
            dx = max(0, left+c - (x-w), x+w - (right-c))
            dy = max(0, low+c - (y-t), y+t - (high-c))
            if not (math.hypot(dx, dy) < c-e and (x+w < a-l or b+l < x-w or y+t < bottom-e)):
                return None
            boxes.append((x, y, w, t))
    if any(abs(x-u) <= w+s and abs(y-v) <= t+h
           for (x, y, w, t), (u, v, s, h) in combinations(boxes, 2)):
        return None
    pi = math.pi
    area = span*height - (4-pi)*(c*c + l*l/2) - 2*radius*inset - pi*radius**2/2
    perimeter = 2*(span+height) - (4-pi)*(2*c+l) + (pi-2)*radius + 2*inset
    # Integrate P*s - pi*s² over a quarter-round of radius e, with
    # inward offset s = e - sqrt(e² - z²). The internal slots stay sharp.
    removed = sum(perimeter*r**2*(1-pi/4) - pi*r**3*(5/3-pi/2) for r in radii)
    return area*thickness - removed - sum(_hole_volume(h) for h in holes)


def _quarter_circle_strip(radius, cutoff):
    if cutoff >= radius:
        return 0.0
    return (radius * radius * math.acos(cutoff / radius) - cutoff * math.sqrt(radius * radius - cutoff * cutoff)) / 2


def flange_area_90(length, radius, thickness):
    """Net folded section added to the outer base length, independent of flat-stock K."""
    outer = radius + thickness
    return (length - 2 * outer) * thickness + math.pi / 4 * (outer**2 - radius**2)


def folded_channel_volume(profile, box, thickness, bends, holes, pockets):
    """Measure a constant folded section with full-height rectangular notches and round flange holes."""
    if thickness <= 0 or profile.shape != "rect" or profile.data["corner_radius"] or not 1 <= len(bends) <= 2:
        return None
    by_edge = {bend["edge"]: bend for bend in bends}
    if len(by_edge) != len(bends) or any(bend["direction"] != "up" or bend["expect_z"] is None or bend["radius"] < 0
                                       for bend in bends):
        return None
    edges = set(by_edge)
    opposite = {"left": "right", "right": "left", "front": "back", "back": "front"}
    if edges <= {"left", "right"}:
        cross, axis = 0, 1
    elif edges <= {"front", "back"}:
        cross, axis = 1, 0
    else:
        return None
    stock_width = box.size[cross]
    axial_min = (box.xmin, box.ymin)[axis]
    axial_max = (box.xmax, box.ymax)[axis]
    outer = {edge: bend["radius"] + thickness for edge, bend in by_edge.items()}
    if stock_width <= sum(outer.values()):
        return None

    area = stock_width * thickness
    for bend in bends:
        area += flange_area_90(bend["length"], bend["radius"], thickness)
    volume = area * (axial_max - axial_min)

    cuts = []
    for pocket in pockets:
        edge = pocket["face"]
        bend = by_edge.get(edge)
        if bend is None or pocket["through"] or (pocket["at"] is not None
                                                  and not math.isclose(pocket["at"], face_plane(edge, box), abs_tol=1e-8)):
            return None
        start, end, bottom, top = pocket["profile"].bbox2d
        if (not math.isclose(pocket["profile"].area, (end - start) * (top - bottom), abs_tol=1e-8)
                or bottom > box.zmin or top < bend["length"]):
            return None
        depth = pocket["depth"]
        if not 0 < depth <= stock_width - outer.get(opposite[edge], 0.):
            return None
        start, end = max(start, axial_min), min(end, axial_max)
        if end <= start:
            continue
        reach = outer[edge]
        cutoff = max(0., reach - depth)
        clipped = ((bend["length"] - reach) * min(thickness, depth) + max(0., depth - reach) * thickness
                   + _quarter_circle_strip(reach, cutoff) - _quarter_circle_strip(bend["radius"], cutoff))
        volume -= clipped * (end - start)
        cuts.append((edge, start, end, depth))
    for (edge_a, lo_a, hi_a, depth_a), (edge_b, lo_b, hi_b, depth_b) in combinations(cuts, 2):
        if max(lo_a, lo_b) < min(hi_a, hi_b) and (edge_a == edge_b or depth_a + depth_b > stock_width):
            return None

    circles = []
    for hole in holes:
        bend = by_edge.get(hole.face)
        if (bend is None or hole.at is not None or not hole.through or hole.slot or hole.cbore or hole.csink
                or hole.type not in {"simple", "clearance"}):
            return None
        radius = hole.drill / 2
        for instance in hole.instances:
            offset, height = instance.uv
            if (offset - radius < axial_min or offset + radius > axial_max
                    or height - radius < outer[hole.face] or height + radius > bend["length"]):
                return None
            if any(edge == hole.face and offset + radius > lo and offset - radius < hi for edge, lo, hi, _ in cuts):
                return None
            if any(edge == hole.face and math.dist(instance.uv, center) < radius + other
                   for edge, center, other in circles):
                return None
            circles.append((hole.face, instance.uv, radius))
        volume -= _hole_volume(hole)
    return volume
