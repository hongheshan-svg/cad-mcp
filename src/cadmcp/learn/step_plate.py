"""Draft a straight-sided plate from the exterior of a single millimetre solid."""
from __future__ import annotations

from collections import Counter, defaultdict
import math
from pathlib import Path

from ..ir import DrawingSpec, PartSpec
from ..ir.profile_clearance import segment_distance
from ..ir.resolve import dist_to_outline, resolve_part
from ..rules import check_part
from ..sleeve_wall import sleeve_walls
from .shoulder_registration import register_shoulders
from .step_rounds import plate_rounds, round_features
from .step_shoulders import (_LIMIT, _AxisView, _parallel, _parse, _ring, _shell_topology,
                             _vector, _wall, measure_step_shoulders)

_EPS = 1e-5


def _polygon(rows, edges, replacements=None):
    points = []
    first = previous = None
    for oriented in edges:
        _, (edge,), raw = rows[oriented]
        a, b, curve = rows[edge][1]
        arc = rows[curve][0] == b"CIRCLE" and replacements and a in replacements and b in replacements
        if not arc and rows[curve][0] != b"LINE":
            raise ValueError("plate perimeter must contain only lines")
        if raw.endswith(b",.F.)"):
            a, b = b, a
        if first is None:
            first = a
        if previous is not None and a != previous:
            raise ValueError("disconnected plate edge")
        previous = b
        if not arc:
            point = (replacements or {}).get(a) or _vector(rows, rows[a][1][0], b"CARTESIAN_POINT")
            points.append((a, point))
    if len(points) < 3 or first != previous or len({v for v, _ in points}) != len(points):
        raise ValueError("invalid plate perimeter")
    return [p for _, p in points]


def _cap(rows, face, z, circles, replacements=None):
    if rows[rows[face][1][-1]][0] != b"PLANE":
        raise ValueError("expected planar plate end")
    outlines = []
    remaining = list(circles)
    for bound in rows[face][1][:-1]:
        loop, = rows[bound][1]
        oriented = rows[loop][1]
        edges = [rows[o][1][0] for o in oriented]
        ring = _ring(rows, edges)
        if not ring:
            outlines.append(_polygon(rows, oriented, replacements))
            continue
        center, axis, radius = ring
        hits = [c for c in remaining if math.dist(c[0], center) <= _EPS and abs(c[1]-2*radius) <= _EPS]
        if len(hits) != 1 or abs(abs(axis[2])-1) > 1e-7:
            raise ValueError("unmatched plate end circle")
        remaining.remove(hits[0])
    if remaining or len(outlines) != 1 or any(abs(p[2]-z) > _EPS for p in outlines[0]):
        raise ValueError("plate ends do not match the opening pattern")
    return [tuple(round(n, 6) for n in p[:2]) for p in outlines[0]]


def _through_bores(rows, shell, caps, cylinders):
    """Require the same two half-walls at both ends of every extra bore."""
    if not cylinders:
        return []
    loops, owners, _ = _shell_topology(rows, shell)
    low, high = sorted(caps)
    rims = {}
    for z in (low, high):
        for edges in loops[caps[z]]:
            if len(edges) != 2:
                continue
            wall = _wall(rows, loops, owners, caps[z], edges)
            if not wall or not cylinders.issuperset(wall[4]):
                continue
            center, axis, radius, ends, sides = wall
            other = high if z == low else low
            if (abs(center[2]-z) > _EPS or not _parallel(axis, (0, 0, 1))
                    or len(ends) != 1 or math.dist(ends[0], (*center[:2], other)) > _EPS
                    or any(len(loops[f][0]) != 4 for f in sides)):
                raise ValueError("incomplete through bore")
            pair = frozenset(sides)
            if z in rims.setdefault(pair, {}):
                raise ValueError("duplicate through bore rim")
            rims[pair][z] = (*center[:2], 2*radius)
    remaining = cylinders.copy()
    result = []
    for pair, ends in rims.items():
        if (not remaining.issuperset(pair) or len(ends) != 2
                or math.dist(ends[low], ends[high]) > _EPS):
            raise ValueError("through bore ends disagree")
        remaining.difference_update(pair)
        result.append(ends[high])
    if remaining:
        raise ValueError("unmatched curved plate faces")
    return sorted(result)


def _full_sleeve(rows, shell, loops, owners, bores, low, high, bounds):
    # An independent surface with two open ends has no floor or thread direction.
    if any(len(bounds) != 1 or len(bounds[0]) != 4 for bounds in loops.values()):
        raise ValueError("invalid full sleeve walls")
    free = [e for e, faces in owners.items() if len(faces) == 1]
    if len(free) != 4:
        raise ValueError("invalid full sleeve rims")
    ends = []
    outward = all(rows[f][2].endswith(b",.T.)") for f in loops)
    for z in (low, high):
        rim = [e for e in free if abs(_vector(rows, rows[rows[e][1][0]][1][0], b"CARTESIAN_POINT")[2]-z) <= _EPS]
        wall = _wall(rows, loops, owners, None, rim, outward_sheet=outward)
        if (not wall or not _parallel(wall[1], (0, 0, 1)) or len(wall[3]) != 1
                or math.dist(wall[3][0], (*wall[0][:2], high if z == low else low)) > _EPS):
            raise ValueError("full sleeve does not span plate ends")
        ends.append((*wall[0][:2], 2*wall[2]))
    if math.dist(*ends) > _EPS:
        raise ValueError("full sleeve ends disagree")
    x, y, diameter = ends[0]
    hits = [d for u, v, d in bores if math.hypot(x-u, y-v) <= _EPS and diameter-d > _EPS]
    if not hits and bounds and any(v+diameter/2 < lo-_EPS or v-diameter/2 > hi+_EPS
                                   for v, (lo, hi) in zip((x, y), bounds, strict=True)):
        return dict(shell=shell, center_xy_mm=[x, y], surface_diameter_mm=diameter,
                    span_mm=high-low, excluded_reason="outside_stock_bounds", thread_confirmed=False)
    if len(hits) != 1:
        raise ValueError("full sleeve has no unique smaller bore")
    return dict(shell=shell, center_xy_mm=[x, y], bore_mm=hits[0], surface_diameter_mm=diameter,
                face="both", span_mm=high-low, thread_confirmed=False)


def _surface_evidence(rows, shell, bores, low, high, bounds):
    """Record a separate coaxial sleeve without assigning a thread or cutting it."""
    loops, owners, poles = _shell_topology(rows, shell)
    if not poles and len(loops) == 2:
        return _full_sleeve(rows, shell, loops, owners, bores, low, high, bounds)
    planes = [f for f in loops if rows[rows[f][1][-1]][0] == b"PLANE"]
    if poles or len(loops) != 3 or len(planes) != 1 or len(loops[planes[0]]) != 2:
        raise ValueError("unsupported open shell")
    plane = planes[0]
    rings = [_ring(rows, edges) for edges in loops[plane]]
    if not all(rings):
        raise ValueError("expected concentric sleeve boundaries")
    outer, inner = sorted(range(2), key=lambda i: -rings[i][2])
    center, axis, radius = rings[outer]
    point, normal, bore = rings[inner]
    placement, = rows[rows[plane][1][-1]][1]
    origin, direction, _ = rows[placement][1]
    wall = _wall(rows, loops, owners, plane, loops[plane][outer])
    if (not wall or len(wall[3]) != 1 or not _parallel(axis, (0, 0, 1))
            or not _parallel(normal, axis) or not _parallel(_vector(rows, direction, b"DIRECTION"), axis)
            or abs(_vector(rows, origin, b"CARTESIAN_POINT")[2]-center[2]) > _EPS
            or math.dist(center, point) > _EPS or radius-bore <= _EPS
            or not low+_EPS < center[2] < high-_EPS):
        raise ValueError("invalid coaxial sleeve")
    if (any(len(owners[e]) != 1 for e in loops[plane][inner])
            or any(len(owners[e]) != 2 for e in loops[plane][outer])):
        raise ValueError("invalid sleeve edge ownership")
    free = [e for e in owners if len(owners[e]) == 1 and e not in loops[plane][inner]]
    mouth = _ring(rows, free)
    if (not mouth or not _parallel(mouth[1], axis) or math.dist(mouth[0], wall[3][0]) > _EPS or abs(mouth[2]-radius) > _EPS
            or any(len(loops[f][0]) != 4 for f in wall[4])
            or min(abs(mouth[0][2]-z) for z in (low, high)) > _EPS):
        raise ValueError("sleeve does not reach a plate end")
    hits = [b for b in bores if math.dist(b, (*point[:2], 2*bore)) <= _EPS]
    if len(hits) != 1:
        raise ValueError("sleeve has no unique through bore")
    x, y, diameter = hits[0]
    return dict(shell=shell, center_xy_mm=[x, y], bore_mm=diameter, surface_diameter_mm=2*radius,
                face="top" if mouth[0][2] > center[2] else "bottom", span_mm=math.dist(center, mouth[0]),
                thread_confirmed=False)


def _plate_axes(holes):
    # Cyclic permutations preserve handedness and keep the positive bore axis.
    axes = set()
    for hole in holes:
        for point in (*hole["entries_mm"], *hole["exits_mm"]):
            delta = [a-b for a, b in zip(point, hole["shoulder_mm"], strict=True)]
            active = [i for i, v in enumerate(delta) if abs(v) > _EPS]
            if len(active) != 1:
                raise ValueError("oblique or degenerate plate bore")
            axes.add(active[0])
    if not 1 <= len(axes) <= 2:
        raise ValueError("expected at most two counterbore axes")
    axis = max(axes)
    return ((axis+1) % 3, (axis+2) % 3, axis)


def _source_transform(axes, low):
    return [[int(j == i) for j in axes] + [low if i == axes[2] else 0] for i in range(3)] + [[0, 0, 0, 1]]


def _shared_pilots(holes):
    """Require reciprocal shoulder endpoints on the exact same two half-walls."""
    walls = defaultdict(list)
    for h in holes:
        walls[frozenset(h["inner_faces"])].append(h)
    shared = set()
    for pair in walls.values():
        if len(pair) == 1:
            continue
        if len(pair) != 2:
            raise ValueError("ambiguous shared pilot")
        a, b = pair
        for h, other in ((a, b), (b, a)):
            if (len(h["entries_mm"]) != 1 or len(h["exits_mm"]) != 1
                    or math.dist(h["exits_mm"][0], other["shoulder_mm"]) > _EPS
                    or abs(h["bore_diameter_mm"]-other["bore_diameter_mm"]) > _EPS):
                raise ValueError("inconsistent opposing shoulders")
            shared.add(h["shoulder_face"])
    return shared


def _chamfered_box(rows, caps, sides, bevels, openings):
    """Recover only a complete convex box with one equal-distance chamfer operation."""
    from ..ir.box_chamfers import box_chamfers

    low, high = sorted(caps)
    if len(sides) != 4 or len(bevels) > 12:
        raise ValueError("unsupported side feature")
    polygons = list(sides)
    for z in (low, high):
        polygons.append([(*p, z) for p in _cap(rows, caps[z], z, openings[z])])
    limits = [(round(min(v), 6), round(max(v), 6)) for v in zip(*sum(polygons, []))]
    edges = set()
    sizes = []
    for axis, origin, loop in bevels:
        pts = _polygon(rows, loop)
        if any(abs(sum((x-y)*n for x, y, n in zip(p, origin, axis))) > _EPS for p in pts):
            raise ValueError("edge vertices outside chamfer plane")
        polygons.append(pts)
        key = []
        for i, n in enumerate(axis):
            if abs(n) < 1e-7:
                continue
            if abs(abs(n)-math.sqrt(.5)) > 1e-7:
                raise ValueError("expected equal 45 degree edge chamfers")
            hits = [s for s, x in enumerate(limits[i]) if any(abs(p[i]-x) < _EPS for p in pts)]
            if len(hits) != 1:
                raise ValueError("ambiguous chamfer plane")
            key.append((i, hits[0]))
        if len(key) != 2 or tuple(key) in edges:
            raise ValueError("invalid chamfer edge")
        edges.add(tuple(key))
        sizes.extend(sum(abs(p[i]-limits[i][s]) for i, s in key) for p in pts)
    c = round(sizes[0], 6)
    if any(abs(v-c) > _EPS for v in sizes):
        raise ValueError("unequal chamfer offsets")
    faces, _ = box_chamfers(limits, edges, c)
    for actual in polygons:
        matches = [k for k, poly in faces.items() if len(actual) == len(poly)
                   and any(all(math.dist(p, poly[(start+step*i) % len(poly)]) < _EPS
                               for i, p in enumerate(actual))
                           for start in range(len(poly)) for step in (-1, 1))]
        if len(matches) != 1:
            raise ValueError("chamfer face does not match clipped box")
        del faces[matches[0]]
    if faces:
        raise ValueError("incomplete chamfered box")
    mids = []
    for key in sorted(edges):
        point = [sum(v)/2 for v in limits]
        for i, side in key:
            point[i] = limits[i][side]
        point[2] -= limits[2][0]
        mids.append(tuple(round(x, 7) for x in point))
    (a, b), (u, v), _ = limits
    return [(a, u), (b, u), (b, v), (a, v)], dict(
        feature="chamfer", name="EdgeBreak", edges="points", size=c, points=mids)


def _outline(rows, report):
    holes = report["candidates"]
    classified = {f for c in holes for f in (c["shoulder_face"], *c["outer_faces"], *c["inner_faces"])}
    shell = rows[report["outer_shell"]][1]
    edges = Counter(rows[o][1][0] for f in shell for b in rows[f][1][:-1] for o in rows[rows[b][1][0]][1])
    shared = _shared_pilots(holes)
    if set(edges.values()) != {2} or len(classified) != 5*len(holes)-len(shared):
        raise ValueError("incomplete or shared hole boundaries")
    faces = set(shell) - classified
    if len(holes) == 1 and len(faces) in (4, 6, 8) and sum(
            rows[rows[f][1][-1]][0] == b"PLANE" for f in faces) == 2:
        from .step_disk import disk_outline

        profile, low, high, groups, cuts = disk_outline(rows, report, classified)
        return [], low, high, groups, [], {}, [], None, (profile, cuts), None
    kinds = Counter(rows[rows[f][1][-1]][0] for f in faces)
    solid_hub = kinds[b"CONICAL_SURFACE"] == 6 and kinds[b"CYLINDRICAL_SURFACE"] >= 4
    if (len(holes) >= 2 and kinds[b"PLANE"] == 3 and len(kinds) == 3 and
            (solid_hub or (kinds[b"CONICAL_SURFACE"] == 10 and kinds[b"CYLINDRICAL_SURFACE"] == 6))):
        from .step_flange import flange_outline

        profile, cuts, groups, t, detail, sleeves = flange_outline(rows, report, classified, solid_hub=solid_hub)
        return [], 0., t, groups, sleeves, {}, [], None, (profile, cuts), detail
    caps = {}
    sides = []
    bevels = []
    side_normals = []
    side_caps = {}
    side_axis = None
    cylinders = set()
    for f in faces:
        *bounds, surface = rows[f][1]
        if rows[surface][0] == b"CYLINDRICAL_SURFACE":
            cylinders.add(f)
            continue
        if rows[surface][0] != b"PLANE":
            raise ValueError("unmodelled curved surface")
        placement, = rows[surface][1]
        origin, normal, _ = rows[placement][1]
        axis = _vector(rows, normal, b"DIRECTION")
        if abs(abs(axis[2])-1) < 1e-7:
            z = _vector(rows, origin, b"CARTESIAN_POINT")[2]
            if z in caps:
                raise ValueError("extra coplanar face")
            caps[z] = f
        elif abs(axis[2]) < 1e-7:
            loops = [rows[rows[b][1][0]][1] for b in bounds]
            outlines = [loop for loop in loops if len(loop) >= 3]
            if len(outlines) != 1:
                raise ValueError("expected one straight side perimeter")
            sides.append(outlines[0])
            side_normals.append((axis, _vector(rows, origin, b"CARTESIAN_POINT")))
            if len(bounds) > 1:
                normal = 0 if abs(axis[0]) > abs(axis[1]) else 1
                if not _parallel(axis, (1, 0, 0) if normal == 0 else (0, 1, 0)):
                    raise ValueError("oblique side bore")
                plane = _vector(rows, origin, b"CARTESIAN_POINT")[normal]
                if plane in side_caps or (side_caps and normal != side_axis):
                    raise ValueError("multiple side drilling directions")
                side_axis = normal
                side_caps[plane] = f
        elif len(bounds) == 1:
            bevels.append((axis, _vector(rows, origin, b"CARTESIAN_POINT"), rows[rows[bounds[0]][1][0]][1]))
        else:
            raise ValueError("unsupported side feature")
    if (len(caps) == 3 and not (side_caps or cylinders or shared or report["excluded_open_shells"])):
        from .step_raised import end_pad
        points, low, ledge, groups, pad = end_pad(rows, faces, caps, holes)
        return points, low, ledge, groups, [], {}, [], None, None, pad
    step = None
    if len(caps) == 3 and side_caps and not shared and (not bevels or side_axis == 0):
        level = sorted(caps)[1]
        step = _cap(rows, caps.pop(level), level, [])
    if len(caps) != 2:
        raise ValueError("expected two flat ends normal to Z")
    low, high = sorted(caps)
    replacements, rounds, curved = plate_rounds(rows, report["outer_shell"], caps, cylinders)
    if rounds and side_caps:
        raise ValueError("side drilling on rounded plate requires separate verification")
    cylinders -= curved
    if bevels and not step:
        straight = []
        for (normal, origin), loop in zip(side_normals, sides, strict=True):
            if min(abs(normal[0]), abs(normal[1])) > 1e-7:
                bevels.append((normal, origin, loop))
            else:
                straight.append(loop)
        sides = straight
    sides = [_polygon(rows, loop, replacements) for loop in sides]
    openings = {low: [], high: []}
    groups = defaultdict(list)
    side_rims, side_seats = defaultdict(list), []
    for c in holes:
        entry, = c["entries_mm"]
        end, = c["exits_mm"]
        entry = tuple(entry[i] for i in rows.axes)
        end = tuple(end[i] for i in rows.axes)
        z, other = (high, low) if entry[2] > end[2] else (low, high)
        paired = c["shoulder_face"] in shared
        if abs(entry[2]-end[2]) <= _EPS:
            if len(side_caps) != 2 or paired or abs(entry[side_axis]-end[side_axis]) <= _EPS:
                raise ValueError("unsupported lateral shoulder")
            positive = entry[side_axis] > end[side_axis]
            planes = sorted(side_caps, reverse=positive)
            if math.dist(planes, (entry[side_axis], end[side_axis])) > _EPS:
                raise ValueError("side counterbore must span both outer faces")
            u, v = entry[1-side_axis], entry[2]
            x, y = (u, v) if side_axis == 0 else (v, u)
            for plane, diameter in zip(planes, (c["seat_diameter_mm"], c["bore_diameter_mm"])):
                side_rims[plane].append(((x, y, plane), diameter))
            side_seats.append((x, y, c["seat_diameter_mm"]))
            face = (("left", "right"), ("front", "back"))[side_axis][positive]
            dims = (c["bore_diameter_mm"], c["seat_diameter_mm"], c["observed_depths_mm"][0])
            groups[(face, *(round(d, 6) for d in dims))].append((round(u, 6), round(v-low, 6)))
            continue
        if abs(z-entry[2]) > _EPS or (not paired and abs(other-end[2]) > _EPS):
            raise ValueError("opening must reach both plate ends")
        if paired and not low+_EPS < end[2] < high-_EPS:
            raise ValueError("opposing shoulder outside stock")
        openings[z].append((entry, c["seat_diameter_mm"]))
        if not paired:
            openings[other].append((end, c["bore_diameter_mm"]))
        dims = (c["bore_diameter_mm"], c["seat_diameter_mm"], c["observed_depths_mm"][0])
        groups[("top" if z == high else "bottom", *(round(d, 6) for d in dims))].append(
            tuple(round(x, 6) for x in entry[:2]))
    drill_rows, drill_caps = rows, caps
    if side_seats:
        from .step_counterbores import _opening

        loops, owners, _ = _shell_topology(rows, report["outer_shell"])
        for hole in holes:
            if hole["shoulder_face"] in shared:
                raise ValueError("shared pilots with lateral seats require separate verification")
            axis = _plate_axes([hole])[2]
            for start, key in ((True, "entries_mm"), (False, "exits_mm")):
                point = tuple(hole[key][0][i] for i in rows.axes)
                if _opening(rows, loops, owners, hole, start, point, rows.axes.index(axis)) is None:
                    raise ValueError("unverified counterbore opening")
    if side_caps:
        if len(side_caps) != 2:
            raise ValueError("expected a pair of drilled side faces")
        order = (1, 2, 0) if side_axis == 0 else (2, 0, 1)
        drill_rows = _AxisView(rows.rows, tuple(rows.axes[i] for i in order))
        drill_caps = side_caps
    bores = _through_bores(drill_rows, report["outer_shell"], drill_caps, cylinders)
    if len(bores)+len(holes) > 256 or len(report["excluded_open_shells"]) > 256:
        raise ValueError("too many openings or unmatched surface models")
    if any(set(rows[s][1]).intersection(shell) for s in report["excluded_open_shells"]):
        raise ValueError("open shell shares solid faces")
    stock = None
    if not side_caps:
        stock = [(min(coords), max(coords))
                 for coords in zip(*(p[:2] for side in sides for p in side), strict=True)]
    surfaces = [_surface_evidence(drill_rows, s, bores, *sorted(drill_caps), stock)
                for s in report["excluded_open_shells"]]
    detached = [s for s in surfaces if "excluded_reason" in s]
    sleeves = [s for s in surfaces if "excluded_reason" not in s]
    if len({tuple(s["center_xy_mm"]) for s in sleeves}) != len(sleeves):
        raise ValueError("duplicate coaxial surfaces")
    if side_caps:
        for plane, face in side_caps.items():
            circles = [((x, y, plane), d) for x, y, d in bores]
            wall = _cap(drill_rows, face, plane, circles + side_rims[plane])
            if any(dist_to_outline((x, y), wall) <= d/2 + _EPS for x, y, d in bores + side_seats):
                raise ValueError("side bore touches wall boundary")
        for sleeve in sleeves:
            a, b = sleeve.pop("center_xy_mm")
            u, v = (a, b) if side_axis == 0 else (b, a)
            sleeve.update(center_uv_mm=[u, v-low], axis="XY"[side_axis])
            if sleeve["face"] != "both":
                sleeve["face"] = (("left", "right"), ("front", "back"))[side_axis][sleeve["face"] == "top"]
    for x, y, diameter in bores:
        drill = round(diameter, 6)
        if side_caps:
            u, v = (x, y) if side_axis == 0 else (y, x)
            face = "left" if side_axis == 0 else "front"
            groups[(face, drill, drill, 0)].append((round(u, 6), round(v-low, 6)))
        else:
            for z in (low, high):
                openings[z].append(((x, y, z), diameter))
            groups[("top", drill, drill, 0)].append((round(x, 6), round(y, 6)))
    if bevels and not step:
        if rounds or side_caps or surfaces:
            raise ValueError("unsupported mixed edge treatment")
        points, chamfer = _chamfered_box(rows, caps, sides, bevels, openings)
        return points, low, high, groups, [], {}, [], chamfer, None, None
    bottom, top = [_cap(rows, caps[z], z, openings[z], replacements) for z in (low, high)]
    if step:
        from ..ir.end_step import perimeter
        if rounds or side_seats:
            raise ValueError("unsupported stepped wall features")
        for (normal, origin), wall in zip(side_normals, sides, strict=True):
            if abs(math.hypot(*normal)-1) > 1e-7 or any(
                    abs(sum((x-y)*v for x, y, v in zip(p, origin, normal))) > _EPS for p in wall):
                raise ValueError("misaligned step wall")
        planes = sides+[[(*p, z) for p in pts] for pts, z in ((bottom, low), (step, level), (top, high))]
        if bevels:
            from .step_raised import arm_stock
            points, arm = arm_stock(rows, top, step, side_caps, bevels, low, level, planes)
            return points, low, high, groups, sleeves, rounds, detached, None, None, arm
        detail = dict(depth=round(high-level, 6), floor=perimeter(step),
                      faces=[[(x, y, z-low) for x, y, z in loop] for loop in planes])
        top = perimeter(bottom)
    if side_caps:
        coords = [p[side_axis] for p in top]
        if math.dist(sorted(side_caps), (min(coords), max(coords))) > _EPS:
            raise ValueError("side holes must span both outer planes")
        for a, b in zip(top, top[1:]+top[:1]):
            if any(abs(a[side_axis]-z) < _EPS and abs(b[side_axis]-z) < _EPS for z in side_caps):
                continue
            lo, hi = sorted((a[1-side_axis], b[1-side_axis]))
            if any(lo-d/2 <= (x if side_axis == 0 else y) <= hi+d/2 for x, y, d in bores + side_seats):
                raise ValueError("interrupted side bore path")

    if step:
        return top, low, high, groups, sleeves, rounds, detached, None, None, detail

    def segments(pts):
        return {frozenset(pair) for pair in zip(pts, pts[1:]+pts[:1])}

    if len(top) > 256 or len(set(top)) != len(top):
        raise ValueError("complex or repeated plate vertices")
    lines = list(zip(top, top[1:]+top[:1]))
    for i, (a, b) in enumerate(lines):
        for c, d in lines[i+2:]:
            if a != d and segment_distance(a, b, c, d) < _EPS:
                raise ValueError("self-intersecting plate outline")
    perimeter = segments(top)
    if len(perimeter) != len(top) or segments(bottom) != perimeter or len(sides) != len(top):
        raise ValueError("plate end profiles differ")
    for side in sides:
        line = frozenset((round(x, 6), round(y, 6)) for x, y, _ in side)
        if (len(side) != 4 or line not in perimeter
                or any(not any(math.dist(vertex, (*pt, z)) <= _EPS for vertex in side)
                       for pt in line for z in (low, high))):
            raise ValueError("side walls do not span the plate")
        perimeter.remove(line)
    if sum(a[0]*b[1]-b[0]*a[1] for a, b in zip(top, top[1:]+top[:1])) < 0:
        top.reverse()
    start = top.index(min(top))
    return top[start:]+top[:start], low, high, groups, sleeves, rounds, detached, None, None, None


def draft_plate(path: Path, *, name: str, material: str, material_density_kg_m3: float | None = None):
    with path.open("rb") as stream:
        data = stream.read(_LIMIT + 1)
    report = measure_step_shoulders(data)
    if not report["candidates"] or report["excluded_void_shells"]:
        raise ValueError("expected a counterbored plate without cavities")
    if len(report["candidates"]) > 256:
        raise ValueError("too many shoulder candidates for a plate draft")
    rows, _ = _parse(data)
    axes = _plate_axes(report["candidates"])
    try:
        points, low, high, groups, sleeves, rounds, detached, chamfer, disk, pad = _outline(_AxisView(rows, axes), report)
    except (KeyError, IndexError) as exc:
        raise ValueError("invalid plate face references") from exc
    params = {"Thickness": round(high-low, 6)}
    features = []
    occupied = []
    lateral = {"left", "right", "front", "back"}
    ordered = sorted(groups.items(), key=lambda item: (item[0][0] in lateral, item[0][3] == 0, item[0]))
    for i, ((face, drill, diameter, depth), positions) in enumerate(ordered, 1):
        side = face in lateral
        if not disk and not side and any(dist_to_outline(pt, points) <= diameter/2 for pt in positions):
            raise ValueError("counterbore intersects the outside profile")
        for point in positions:
            for previous, other, other_side, prior_face, pilot, recess_depth in occupied:
                if (point == previous and {face, prior_face} == {"top", "bottom"} and drill == pilot
                        and min(depth, recess_depth) > 0 and depth+recess_depth < high-low-_EPS):
                    continue
                distance = math.dist(point, previous)
                if side != other_side:
                    # The seat envelope bounds the entire stepped hole conservatively.
                    if not side:
                        raise ValueError("unexpected side bore order")
                    distance = abs(point[0]-previous[1 if face in ("left", "right") else 0])
                if distance <= (diameter+other)/2 + _EPS:
                    raise ValueError("overlapping bore envelopes")
            occupied.append((point, diameter, side, face, drill, depth))
        if depth == 0 and diameter == drill:
            features.append(dict(feature="hole", type="simple", name=f"Bores{i}", face=face,
                                 size=drill, depth="through", positions=sorted(positions)))
            continue
        seat, recess = f"Seat{i}", f"Depth{i}"
        params.update({seat: diameter, recess: depth})
        features.append(dict(feature="hole", type="counterbore", name=f"Seats{i}", face=face, size=drill,
                             counterbore=dict(diameter=seat, depth=recess), depth="through", positions=sorted(positions)))
    features.extend(round_features(points, rounds, params["Thickness"]))
    part = dict(kind="part", name=name, part_no=name, title="台阶孔板复核件", material=material, parameters=params,
                base=dict(type="extrude", thickness="Thickness", profile=dict(shape="polygon", points=points)),
                features=features)
    flange = pad if disk and pad else None
    patterns = []
    if flange:
        from .step_flange import recover_patterns

        patterns = recover_patterns(features, params, flange["center"])
        pad = None
        part["title"] = "止口法兰复核件"
        params["HubHeight"] = flange["height"]
        features.insert(0, dict(feature="boss", name="Register", face="top", height="HubHeight",
                                profile=dict(shape="circle", diameter=2*flange["hub"], center=flange["center"])))
        if flange["bore"] is not None:
            features.append(dict(feature="hole", type="simple", name="CenterBore", face="top", size=2*flange["bore"],
                                 depth="through", positions=[flange["center"]]))
    arm = pad if pad and "arm" in pad else None
    if arm:
        pad = None
        params["ArmHeight"] = arm["arm"]
        for f in features:
            if f.get("face") == "left":
                f["at"] = arm["left"]
        features.insert(0, arm["cut"])
        features.append(arm["finish"])
    step = pad if pad and "floor" in pad else None
    if step:
        pad = None
        params["StepDepth"] = step["depth"]
        features.insert(0, dict(feature="pocket", face="top", name="EndStep", depth="StepDepth",
                                profile=dict(shape="polygon", points=step["floor"])))
    if pad:
        params["PadHeight"] = pad["height"]
        features[:0] = pad["features"]
    if disk:
        part["base"]["profile"], cuts = disk
        features.extend(cuts)
    if chamfer:
        (a, u), _, (b, v), _ = points
        if any(dist_to_outline(pt, points) <= diameter/2+chamfer["size"]+_EPS
               for (_, _, diameter, _), positions in groups.items() for pt in positions):
            raise ValueError("opening may intersect a chamfer")
        part["base"]["profile"] = dict(shape="rect", width=b-a, height=v-u, center=((a+b)/2, (u+v)/2))
        features.append(chamfer)
    if material_density_kg_m3 is not None:
        part["material_density_kg_m3"] = material_density_kg_m3
    resolved = resolve_part(PartSpec.model_validate(part))
    if arm:
        from ..ir.arm_plate import arm_geometry
        from .step_raised import verify_planes
        faces, _, _ = arm_geometry(resolved.profile, resolved.thickness, resolved.pockets,
                                   resolved.holes, resolved.finishes)
        verify_planes(faces, arm["faces"])
    if step:
        from ..ir.end_step import resolved_step
        from .step_raised import verify_planes
        verify_planes(resolved_step(resolved)[0], step["faces"])
    if pad:
        from .step_raised import verify_pad
        verify_pad(resolved, pad["faces"])
    if rounds:
        from ..ir.profile_clearance import plate_clearances

        clearances = plate_clearances(resolved)
        if not clearances or any(r["wall_mm"] <= _EPS for r in clearances):
            raise ValueError("hole overlaps rounded plate boundary")
    sign, base = (flange["sign"], flange["base"]) if flange else (1, low)
    if flange:
        from ..ir.flange import flange_geometry

        shape = flange_geometry(resolved.profile, resolved.thickness, resolved.bosses, resolved.holes, resolved.finishes)
        if not shape:
            raise ValueError("unsupported flange clearances")
    registration = register_shoulders(report, resolved)
    if not any(tuple(f["axes"]) == axes and tuple(f["signs"]) == (1, sign, sign)
               and math.dist(f["shift_mm"], (0, 0, -sign*base)) < _EPS for f in registration["frames"]):
        raise ValueError("source-to-draft transform is not registered")
    if not registration["sites"] or not all(s["mouth_matches"] and s["web_matches"] for s in registration["sites"]):
        raise ValueError("draft failed STEP shoulder comparison")
    drawing = dict(kind="drawing", model=name, title_block={"designer": "AI"}, general_tolerance="",
                   general_geometric_tolerance=None, surface_finish=None,
                   notes=["几何复核件，禁止投产。", f"{material} 仅供试算，材料、表面处理及公差待确认。"])
    if arm:
        drawing["notes"].append(f"侧孔仅贯穿支臂宽度 {arm['cut']['profile']['width']:g} mm，复核四条纵棱倒角及孔口余量。")
    if step:
        drawing["notes"].append(f"端部降台 {step['depth']:g} mm，侧孔按低台面剩余壁厚复核。")
    if pad:
        drawing["notes"].append(f"底面台阶孔贯穿 {params['Thickness']:g} mm 基板，凸台另高 {pad['height']:g} mm，核对出口面。")
    if flange:
        if flange["bore"] is None:
            # Preserve the front elevation for the three rim leaders.
            columns = Counter(i.uv[0] for h in resolved.holes if h.cbore for i in h.instances)
            # Prefer a populated column away from the left dimension stack.
            x = max(columns, key=lambda v: (columns[v], -abs(v-shape["center"][0]), v))
            drawing["sections"] = [dict(kind="full", view="left", at=[x])]
            drawing["notes"].append(f"孔从止口端贯穿全高 {shape['total']:g} mm，盘体厚 {high:g} mm。")
        else:
            drawing["notes"].append(f"安装孔仅贯穿 {high:g} mm 盘体，止口另高 {flange['height']:g} mm。")
        drawing["notes"].append(f"安装孔至内外轮廓最小径向余量 {shape['wall']:.3f} mm，核对承载和公差。")
    elif disk:
        rims = "、".join(("顶面" if f["name"] == "TopRim" else "底面") + f"C{f['size']:g}" for f in cuts)
        drawing["notes"].append(f"圆盘外径 Φ{disk[0]['diameter']:g}，外圆倒角{rims or '未检出'}，核对台阶孔方向。")
    if chamfer:
        drawing["notes"].append(f"外棱 {len(chamfer['points'])} 处 C{chamfer['size']:g}，按选边复核，禁止全周套用。")
    findings = check_part(resolved)
    arm_warnings = [f for f in findings if arm and f["rule"] in ("R002", "R003")]
    if arm_warnings:
        drawing["notes"].append(f"支臂板 {len(arm_warnings)} 处孔边距待核，确认配合件孔位及承载要求后再改尺寸。")
    walls = sleeve_walls(resolved, sleeves)
    pending = [r for r in walls if r["assessment"] != "no_trigger"]
    if _shared_pilots(report["candidates"]):
        drawing["notes"].append("正反面沉孔共用底孔，核对两侧台阶深度及中间余厚。")
    if detached:
        drawing["notes"].append(f"板外独立辅助曲面 {len(detached)} 组，未建孔，待核。")
    if pending:
        least = min(r["envelope_wall_mm"] for r in pending)
        drawing["notes"].append(f"按辅助曲面直径作全长包络试算，{len(pending)} 处待核，最小净距 {least:g} mm。")
    if sleeves:
        drawing["notes"].append("同轴辅助曲面未切除，螺纹及深度待原图确认。")
    transform = _source_transform(axes, base)
    transform[axes[1]][1] = transform[axes[2]][2] = sign
    flange_warning = flange and (shape["wall"] < 2. or bool(sleeves))
    part["properties"] = {"CADMCP_STEP_SHA256": report["sha256"], "CADMCP_REVIEW": "hold" if pending or detached or arm_warnings or flange_warning else "review_only",
                          **{f"CADMCP_NOTE_{i}": line for i, line in enumerate(drawing["notes"])}}
    DrawingSpec.model_validate(drawing)
    return dict(part=part, drawing=drawing, coaxial_surfaces=sleeves, sleeve_walls=walls,
                bolt_circles=patterns,
                detached_surfaces=detached,
                status=part["properties"]["CADMCP_REVIEW"],
                registration=registration, findings=findings,
                volume_mm3=resolved.volume_mm3, material_basis="trial_only", solid=report["solid"],
                step_sha256=report["sha256"], source_z_offset_mm=base if axes[2] == 2 and sign == 1 else None,
                thickness_axis="XYZ"[axes[2]], source_from_part_mm=transform,
                production_release=False)
