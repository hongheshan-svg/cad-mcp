"""Recover vertical quarter-rounds from both end loops of a STEP plate."""
import math

from ..ir.resolve import polygon_fillet_geometry
from .step_shoulders import _circle, _shell_topology, _vector

_EPS = 1e-5


def plate_rounds(rows, shell, caps, cylinders):
    """Map each tangent vertex to the original sharp vertex, leaving hole walls untouched."""
    loops, owners, _ = _shell_topology(rows, shell)
    low, high = sorted(caps)
    cap_edges = {z: {e for loop in loops[f] if len(loop) > 2 for e in loop} for z, f in caps.items()}
    arcs = {e for edges in cap_edges.values() for e in edges if rows[rows[e][1][2]][0] == b"CIRCLE"}
    if not arcs:
        return {}, {}, set()
    adjacent = {f for e in arcs for f in owners[e] if f not in caps.values()}
    if not adjacent <= cylinders or len(arcs) != 2*len(adjacent):
        raise ValueError("expected one round wall joining each pair of plate arcs")

    def point(v):
        return _vector(rows, rows[v][1][0], b"CARTESIAN_POINT")

    replacements, rounds = {}, {}
    for face in sorted(adjacent):
        center, axis, radius = _circle(rows, rows[face][1][-1])
        if (len(loops[face]) != 1 or len(loops[face][0]) != 4 or abs(abs(axis[2])-1) > 1e-7
                or not rows[face][2].endswith((b",.T.)", b",.F.)"))):
            raise ValueError("expected vertical round wall")
        edges = set(loops[face][0])
        seams = edges - arcs
        if len(seams) != 2 or any(rows[rows[e][1][2]][0] != b"LINE" for e in seams):
            raise ValueError("invalid round seams")
        vertices = {}
        for z in (low, high):
            rim = edges & arcs & cap_edges[z]
            if len(rim) != 1:
                raise ValueError("missing plate round rim")
            edge, = rim
            va, vb, curve = rows[edge][1]
            c, n, r = _circle(rows, curve)
            a, b = point(va), point(vb)
            cross = (a[0]-c[0])*(b[1]-c[1]) - (a[1]-c[1])*(b[0]-c[0])
            if not rows[edge][2].endswith((b",.T.)", b",.F.)")):
                raise ValueError("unknown round edge orientation")
            sense = 1 if rows[edge][2].endswith(b",.T.)") else -1
            if (math.dist(c, (*center[:2], z)) > _EPS or abs(r-radius) > _EPS
                    or abs(abs(n[2])-1) > 1e-7 or abs(a[2]-z) > _EPS or abs(b[2]-z) > _EPS
                    or abs(math.dist(a, c)-r) > _EPS or abs(math.dist(b, c)-r) > _EPS
                    or abs(math.dist(a, b)-math.sqrt(2)*r) > _EPS or cross*n[2]*sense <= 0):
                raise ValueError("expected minor quarter-circle on both plate ends")
            vertices[z] = {va, vb}
        for e in seams:
            u, v, _ = rows[e][1]
            if u in vertices[high]:
                u, v = v, u
            if u not in vertices[low] or v not in vertices[high] or math.dist(point(u)[:2], point(v)[:2]) > _EPS:
                raise ValueError("round seams must join corresponding rim vertices")
            vertices[low].remove(u)
            vertices[high].remove(v)
        corner = tuple(round(a[i]+b[i]-c[i], 6) for i in (0, 1))
        if corner in rounds:
            raise ValueError("duplicate plate round")
        rounds[corner] = (round(radius, 6), (a[:2], b[:2]), rows[face][2].endswith(b",.T.)"))
        for e in edges & arcs:
            for v in rows[e][1][:2]:
                if v in replacements:
                    raise ValueError("shared round endpoint")
                replacements[v] = (*corner, point(v)[2])
    return replacements, rounds, adjacent


def round_features(points, rounds, thickness):
    groups = {}
    for corner, (radius, tangents, convex) in sorted(rounds.items()):
        geo = polygon_fillet_geometry(points, corner, radius)
        if not geo or not all(any(math.dist(t, p) < _EPS for p in geo[1]) for t in tangents):
            raise ValueError("round must be tangent to both straight sides")
        i = points.index(corner)
        a, b = points[i-1], points[(i+1) % len(points)]
        turn = (corner[0]-a[0])*(b[1]-corner[1]) - (corner[1]-a[1])*(b[0]-corner[0])
        if (turn > 0) != convex:
            raise ValueError("round wall orientation contradicts perimeter")
        groups.setdefault(radius, []).append((*corner, thickness/2))
    return [dict(feature="fillet", name=f"Rounds{i}", edges="points", size=r, points=sites)
            for i, (r, sites) in enumerate(groups.items(), 1)]
