"""Recover a stepped flange from a closed graph of split coaxial bands."""
from collections import defaultdict
import math

from .step_disk import _bands
from .step_shoulders import _parallel, _ring, _shell_topology, _vector

_EPS = 1e-5


def flange_outline(rows, report, classified, *, solid_hub=False):
    from .step_plate import _through_bores, _surface_evidence

    loops, owners, poles = _shell_topology(rows, report["outer_shell"])
    holes = report["candidates"]
    if (poles or (not solid_hub and report["excluded_open_shells"]) or any(len(v) != 2 for v in owners.values())
            or any(len(loops[f]) != 1 or len(loops[f][0]) != 4
                   for h in holes for f in h["outer_faces"]+h["inner_faces"])):
        raise ValueError("incomplete flange boundaries")
    bands = defaultdict(list)
    planes = {}
    cylinders = set()
    for face in set(loops)-classified:
        surface = rows[face][1][-1]
        kind, refs, _ = rows[surface]
        if solid_hub and kind == b"CYLINDRICAL_SURFACE" and rows[face][2].endswith(b",.F.)"):
            cylinders.add(face)
            continue
        if kind == b"PLANE":
            point, normal, _ = rows[refs[0]][1]
            z = _vector(rows, point, b"CARTESIAN_POINT")[2]
            n = _vector(rows, normal, b"DIRECTION")
            if not _parallel(n, (0, 0, 1)) or z in planes:
                raise ValueError("invalid flange plane")
            rings = {}
            for edges in loops[face]:
                ring = _ring(rows, edges)
                if not ring or abs(ring[0][2]-z) > _EPS or not _parallel(ring[1], (0, 0, 1)):
                    raise ValueError("invalid flange opening")
                rings[frozenset(edges)] = ring
            planes[z] = face, rings, n[2]*(1 if rows[face][2].endswith(b",.T.)") else -1)
        else:
            loop, = loops[face]
            seams = frozenset(e for e in loop if rows[rows[e][1][-1]][0] == b"LINE")
            if (kind not in (b"CYLINDRICAL_SURFACE", b"CONICAL_SURFACE")
                    or len(loop) != 4 or len(set(loop)) != 4 or len(seams) != 2):
                raise ValueError("unexpected flange band")
            bands[seams].append(face)
    if len(planes) != 3 or len(bands) != (5 if solid_hub else 8):
        raise ValueError("unexpected flange band count")
    lower, shoulder, upper = sorted(planes)
    sign = 1 if holes[0]["entries_mm"][0][rows.axes[2]] < shoulder else -1
    if solid_hub:
        sign = -sign
    base, tip = (lower, upper) if sign > 0 else (upper, lower)
    t, total = abs(shoulder-base), upper-lower
    groups = defaultdict(list)
    entry, end = (tip, base) if solid_hub else (base, shoulder)
    for hole in holes:
        for level, key, wall, size in ((entry, "entries_mm", "outer_faces", "seat_diameter_mm"),
                                       (end, "exits_mm", "inner_faces", "bore_diameter_mm")):
            source, = hole[key]
            point = tuple(source[i] for i in rows.axes)
            face, rings, _ = planes[level]
            hit, = [rim for rim, (center, _, radius) in rings.items()
                    if math.dist(center, point) < _EPS and abs(2*radius-hole[size]) < _EPS
                    and {f for edge in rim for f in owners[edge]-{face}} == set(hole[wall])]
            rings.pop(hit)
        dims = hole["bore_diameter_mm"], hole["seat_diameter_mm"], hole["observed_depths_mm"][0]
        face = "top" if solid_hub else "bottom"
        groups[(face, *(round(x, 6) for x in dims))].append((round(point[0], 6), round(sign*point[1], 6)))

    bores = _through_bores(rows, report["outer_shell"], {z: planes[z][0] for z in (lower, upper)}, cylinders)
    for x, y, diameter in bores:
        for z in (lower, upper):
            face, rings, _ = planes[z]
            hit, = [edges for edges, (point, _, radius) in rings.items()
                    if math.dist(point, (x, y, z)) < _EPS and abs(2*radius-diameter) < _EPS
                    and all(owners[e]-{face} <= cylinders for e in edges)]
            rings.pop(hit)
        d = round(diameter, 6)
        groups[("top", d, d, 0.)].append((round(x, 6), round(sign*y, 6)))

    ends = {}
    if len(planes[tip][1]) != (1 if solid_hub else 2):
        raise ValueError("expected concentric hub end")
    cx, cy, _ = next(iter(planes[tip][1].values()))[0]
    for level in (base, shoulder, tip):
        _, rings, n = planes[level]
        if (len(rings) != (1 if solid_hub and level != shoulder else 2) or abs(n*sign-(-1 if level == base else 1)) > _EPS
                or any(math.dist(pt[:2], (cx, cy)) > _EPS for pt, _, _ in rings.values())):
            raise ValueError("invalid flange annulus")
        ends[level] = sorted((ring[2], edges) for edges, ring in rings.items())
    inner, outer = [], []
    for a, ra, ea, b, rb, eb, internal in _bands(rows, report, bands, loops, owners, cx, cy):
        if sign < 0:
            a, ra, ea, b, rb, eb = b, rb, eb, a, ra, ea
        (inner if internal else outer).append(((a-base)*sign, ra, ea, (b-base)*sign, rb, eb))

    def chain(seq, first, last, lo, hi, slopes):
        if len(seq) != len(slopes):
            raise ValueError("unexpected flange section")
        z, (r, rim) = lo, first
        for (a, ra, ea, b, rb, eb), slope in zip(seq, slopes):
            if (ea != rim or abs(a-z) > _EPS or abs(ra-r) > _EPS or abs(rb-ra-slope*(b-a)) > _EPS):
                raise ValueError("flange section discontinuity")
            z, r, rim = b, rb, eb
        if rim != last[1] or abs(r-last[0]) > _EPS or abs(z-hi) > _EPS:
            raise ValueError("flange rim mismatch")

    inner.sort()
    outer.sort()
    if not solid_hub:
        chain(inner, ends[base][0], ends[tip][0], 0, total, [-1, 0, 1])
    chain(outer[:3], ends[base][-1], ends[shoulder][1], 0, t, [1, 0, -1])
    chain(outer[3:], ends[shoulder][0], ends[tip][-1], t, total, [0, -1])
    r, hub = (round(band[1], 6) for band in (outer[1], outer[3]))
    bore = None if solid_hub else round(inner[1][1], 6)
    center = (round(cx, 6), round(sign*cy, 6))
    cuts = []
    edges = [("PlateLower", outer[0], r, 0.), ("PlateUpper", outer[2], r, "Thickness"),
             ("HubRim", outer[4], hub, "Thickness+HubHeight")]
    if inner:
        edges.extend([("BoreLower", inner[0], bore, 0.), ("BoreUpper", inner[2], bore, "Thickness+HubHeight")])
    for name, band, radius, height in edges:
        cuts.append(dict(feature="chamfer", name=name, size=round(band[3]-band[0], 6), edges="points",
                         arc_points=[(center[0]+radius, center[1], height)]))
    detail = dict(sign=sign, base=base, hub=hub, bore=bore, height=round(total-t, 6), center=center)
    sleeves = []
    for shell in report["excluded_open_shells"]:
        bounds = [(v-r, v+r) for v in (cx, cy)]
        evidence = _surface_evidence(rows, shell, bores, lower, upper, bounds)
        if "excluded_reason" in evidence:
            raise ValueError("detached flange sleeve")
        if sign < 0:
            evidence["center_xy_mm"][1] *= -1
            evidence["face"] = {"top": "bottom", "bottom": "top", "both": "both"}[evidence["face"]]
        sleeves.append(evidence)
    return dict(shape="circle", diameter=2*r, center=center), cuts, groups, round(t, 6), detail, sleeves


def measured_circle(points, center):
    """Fit a complete bolt circle about the measured register, never a free centre.

    The error budget covers rounding of the STEP-derived coordinates to 6 decimals.
    A missing, doubled or shifted station keeps the original coordinate list.
    """
    count = len(points)
    if count < 3:
        return None
    cx, cy = center
    radius = round(math.fsum(math.dist(p, center) for p in points)/count, 6)
    if not math.isfinite(radius) or radius <= _EPS:
        return None
    pitch = math.tau/count
    angles = [math.atan2(y-cy, x-cx) for x, y in points]
    phase = math.atan2(math.fsum(math.sin(count*a) for a in angles),
                       math.fsum(math.cos(count*a) for a in angles))/count
    if abs(phase)*radius <= 1e-6:
        phase = 0.
    phase = round(math.degrees(phase % pitch), 10)
    if phase >= 360/count:
        phase = 0.
    observed = {}
    for pt, angle in zip(points, angles):
        i = round((angle-math.radians(phase))/pitch) % count
        a = math.radians(phase+360*i/count)
        error = math.dist(pt, (cx+radius*math.cos(a), cy+radius*math.sin(a)))
        if i in observed or not math.isfinite(error) or error > 2e-6:
            return None
        observed[i] = (pt, error)
    return dict(center_mm=center, pcd_mm=2*radius, count=count, step_deg=360/count,
                start_deg=phase, max_error_mm=max(e for _, e in observed.values()),
                measured_uv_mm=[observed[i][0] for i in range(count)])


def recover_patterns(features, params, center):
    patterns = []
    for feature in features:
        if feature.get("type") not in ("counterbore", "simple"):
            continue
        circle = measured_circle(feature["positions"], center)
        if circle is None:
            continue
        name = feature["name"]
        params[name+"PCD"] = circle["pcd_mm"]
        params[name+"Angle"] = circle["start_deg"]
        feature.pop("positions")
        feature["pattern"] = dict(kind="circular", center=center, radius=name+"PCD/2",
                                  count=circle["count"], start_angle=name+"Angle")
        patterns.append(dict(group=name, **circle))
    return patterns
