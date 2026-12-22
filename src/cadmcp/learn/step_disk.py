"""Coaxial counterbored disks with complete split rings and optional 45 degree rims."""
import math
from collections import defaultdict

from .step_shoulders import _angle_scale, _circle, _parallel, _ring, _shell_topology, _vector

_EPS = 1e-5
_Z = (0, 0, 1)


def disk_outline(rows, report, classified):
    hole, = report["candidates"]
    loops, owners, poles = _shell_topology(rows, report["outer_shell"])
    if poles or report["excluded_open_shells"] or any(len(v) != 2 for v in owners.values()):
        raise ValueError("incomplete disk boundaries")
    if any(len(loops[f]) != 1 or len(loops[f][0]) != 4 for f in classified-{hole["shoulder_face"]}):
        raise ValueError("interrupted disk bore")
    entry, = hole["entries_mm"]
    exit_point, = hole["exits_mm"]
    start, end = [tuple(p[i] for i in rows.axes) for p in (entry, exit_point)]
    low, high = sorted((start[2], end[2]))
    cx, cy = start[:2]
    caps, bands = {}, defaultdict(list)
    for f in set(loops)-classified:
        surface = rows[f][1][-1]
        kind, refs, _ = rows[surface]
        if kind == b"PLANE":
            placement, = refs
            point, normal, _ = rows[placement][1]
            z = _vector(rows, point, b"CARTESIAN_POINT")[2]
            if not _parallel(_vector(rows, normal, b"DIRECTION"), _Z) or len(loops[f]) != 2:
                raise ValueError("expected annular disk end")
            opening = start if abs(z-start[2]) < _EPS else end
            if abs(z-opening[2]) > _EPS or opening in caps:
                raise ValueError("unexpected disk end")
            inner = opening == start
            diameter = hole["seat_diameter_mm" if inner else "bore_diameter_mm"]
            rims = [_ring(rows, edges) for edges in loops[f]]
            if any(not r or math.dist(r[0], opening) > _EPS or not _parallel(r[1], _Z) for r in rims):
                raise ValueError("invalid annular disk end")
            i = int(rims[1][2] < rims[0][2])
            if (abs(2*rims[i][2]-diameter) > _EPS or rims[1-i][2] <= diameter/2+_EPS
                    or {a for e in loops[f][i] for a in owners[e]-{f}}
                    != set(hole["outer_faces" if inner else "inner_faces"])):
                raise ValueError("unmatched disk opening")
            caps[opening] = frozenset(loops[f][1-i])
            continue
        if (kind not in (b"CYLINDRICAL_SURFACE", b"CONICAL_SURFACE")
                or not rows[f][2].endswith(b",.T.)") or len(loops[f]) != 1 or len(loops[f][0]) != 4):
            raise ValueError("unsupported disk surface")
        lines = frozenset(e for e in loops[f][0] if rows[rows[e][1][-1]][0] == b"LINE")
        if len(lines) != 2 or len(set(loops[f][0])) != 4:
            raise ValueError("expected two disk seams")
        bands[lines].append(f)
    if len(caps) != 2 or not 1 <= len(bands) <= 3:
        raise ValueError("incomplete disk profile")
    cylinder = None
    bevels = {}
    for a, ra, ea, b, rb, eb, _ in _bands(rows, report, bands, loops, owners, cx, cy):
        if abs(ra-rb) < _EPS:
            if cylinder:
                raise ValueError("multiple disk cylinders")
            cylinder = (ra, ea, eb)
        else:
            side = int(ra > rb)
            if side in bevels:
                raise ValueError("duplicate disk bevel")
            bevels[side] = (eb if side else ea, ea if side else eb, round(b-a, 6))
    if not cylinder:
        raise ValueError("missing disk cylinder")
    radius, *edges = cylinder
    cuts = []
    for side, cap in enumerate(sorted(caps, key=lambda p: p[2])):
        outer, inner, size = bevels.get(side, (edges[side], edges[side], 0))
        if caps[cap] != outer or edges[side] != inner:
            raise ValueError("unconnected disk profile")
        if size:
            cuts.append(dict(feature="chamfer", name=("BottomRim", "TopRim")[side], edges="points",
                             size=size, arc_points=[(round(cx+radius, 6), round(cy, 6), round(side*(high-low), 6))]))
    drill, seat, depth = (round(v, 6) for v in (hole["bore_diameter_mm"], hole["seat_diameter_mm"],
                                               hole["observed_depths_mm"][0]))
    center = (round(cx, 6), round(cy, 6))
    if radius-max((f["size"] for f in cuts), default=0) <= seat/2+_EPS:
        raise ValueError("disk chamfer may intersect seat")
    profile = dict(shape="circle", diameter=round(2*radius, 6), center=center)
    groups = {("top" if start[2] > end[2] else "bottom", drill, seat, depth): [center]}
    return profile, low, high, groups, cuts


def _bands(rows, report, bands, loops, owners, cx, cy):
    for seams, pair in bands.items():
        if len(set(pair)) != 2 or any(owners[e] != set(pair) for e in seams):
            raise ValueError("unpaired disk seams")
        arcs = defaultdict(list)
        for f in pair:
            for e in loops[f][0]:
                if e not in seams:
                    adjacent, = owners[e]-{f}
                    # An annulus is one face, an adjacent band has two halves.
                    group = next((key for key, fs in bands.items() if adjacent in fs), adjacent)
                    arcs[group].append(e)
        rings = []
        for edges in arcs.values():
            ring = _ring(rows, edges)
            if not ring or not _parallel(ring[1], _Z) or math.dist(ring[0][:2], (cx, cy)) > _EPS:
                raise ValueError("incomplete coaxial band")
            rings.append((ring[0][2], ring[2], frozenset(edges)))
        (a, ra, ea), (b, rb, eb) = sorted(rings)
        if b-a <= _EPS:
            raise ValueError("empty disk band")
        for seam in seams:
            v, w, _ = rows[seam][1]
            if v == w or not all(len({v, w} & set(rows[e][1][:2])) == 1 for e in ea | eb):
                raise ValueError("disconnected disk seam")
            p, q = (_vector(rows, rows[t][1][0], b"CARTESIAN_POINT") for t in (v, w))
            if abs(math.dist(p, q)-math.hypot(b-a, rb-ra)) > _EPS:
                raise ValueError("twisted disk seam")
        for f in pair:
            s = rows[f][1][-1]
            kind, refs, raw = rows[s]
            if abs(ra-rb) < _EPS:
                origin, axis, radius = _circle(rows, s)
                if (kind != b"CYLINDRICAL_SURFACE" or not _parallel(axis, _Z)
                        or math.dist(origin[:2], (cx, cy)) > _EPS or abs(radius-ra) > _EPS):
                    raise ValueError("invalid disk cylinder")
            else:
                if kind != b"CONICAL_SURFACE":
                    raise ValueError("missing disk cone")
                o, n, _ = rows[refs[0]][1]
                origin = _vector(rows, o, b"CARTESIAN_POINT")
                axis = _vector(rows, n, b"DIRECTION")
                _, r, angle = raw[:-1].rsplit(b",", 2)
                if (not _parallel(axis, _Z) or math.dist(origin[:2], (cx, cy)) > _EPS
                        or not math.isclose(float(angle)*_angle_scale(rows, report["length_binding"]["context"]), math.pi/4, abs_tol=1e-8)
                        or not float(r) > 0
                        or not all(abs(float(r)+(z-origin[2])*axis[2]-rad) < _EPS
                                   for z, rad in ((a, ra), (b, rb)))):
                    raise ValueError("expected matching 45 degree disk cone")
        senses = {rows[f][2].endswith(b",.F.)") for f in pair}
        if len(senses) != 1:
            raise ValueError("opposite half-band senses")
        yield a, ra, ea, b, rb, eb, senses.pop()
