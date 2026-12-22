"""Measure one-dimensional fit from two selected STEP planar faces with two circular rims."""
import argparse
import hashlib
import json
import math
from pathlib import Path

from .step_plate import _polygon
from .step_shoulders import _LIMIT, _millimetre_binding, _parse, _ring, _shell_topology, _vector

_EPS = 1e-6


def measure_face(data, face):
    rows, solids = _parse(data)
    if len(solids) != 1 or rows[solids[0]][0] != b"MANIFOLD_SOLID_BREP":
        raise ValueError("expected a single manifold solid")
    solid, = solids
    binding = _millimetre_binding(rows, [(k, refs[-1]) for k, (kind, refs, _) in rows.items()
                                         if kind == b"ADVANCED_BREP_SHAPE_REPRESENTATION" and solid in refs[:-1]])
    shell, = rows[solid][1]
    if rows[shell][0] != b"CLOSED_SHELL":
        raise ValueError("expected a closed shell")
    loops, owners, _ = _shell_topology(rows, shell)
    if face not in loops or len(loops[face]) != 3:
        raise ValueError("expected one outline and two circular rims on the selected face")
    surface = rows[face][1][-1]
    if rows[surface][0] != b"PLANE":
        raise ValueError("expected a planar face")
    frame, = rows[surface][1]
    if rows[frame][0] != b"AXIS2_PLACEMENT_3D":
        raise ValueError("expected explicit plane placement")
    point, direction, _ = rows[frame][1]
    origin = _vector(rows, point, b"CARTESIAN_POINT")
    normal = _vector(rows, direction, b"DIRECTION")
    n = max(range(3), key=lambda i: abs(normal[i]))
    if any(abs(abs(v) - int(i == n)) > _EPS for i, v in enumerate(normal)):
        raise ValueError("expected a coordinate plane")
    sense = rows[face][2]
    if not sense.endswith((b",.T.)", b",.F.)")):
        raise ValueError("missing face orientation")
    outward = [0, 0, 0]
    outward[n] = round(normal[n]) * (1 if sense.endswith(b",.T.)") else -1)
    rings, outlines = [], []
    for edges, bound in zip(loops[face], rows[face][1][:-1], strict=True):
        if any(len(owners[e]) != 2 for e in edges):
            raise ValueError("unshared or non-manifold rim edge")
        ring = _ring(rows, edges)
        if ring:
            center, axis, radius = ring
            if any(abs(abs(v) - int(i == n)) > _EPS for i, v in enumerate(axis)):
                raise ValueError("rim axis not normal to selected face")
            rings.append((center, radius))
        else:
            loop, = rows[bound][1]
            outlines.append(_polygon(rows, rows[loop][1]))
    if len(rings) != 2 or len(outlines) != 1:
        raise ValueError("expected two rings and one straight-edged outline")
    outline, = outlines
    if len(outline) > 256:
        raise ValueError("outline exceeds convexity check limit")
    (a, r), (b, s) = rings
    if any(abs(p[n] - origin[n]) > _EPS for p in [a, b, *outline]):
        raise ValueError("rim or outline off selected plane")
    span = max(range(3), key=lambda i: abs(a[i] - b[i]))
    if span == n or any(abs(a[i] - b[i]) > _EPS for i in range(3) if i != span):
        raise ValueError("expected axis-aligned rim centers")
    t = 3 - n - span
    # Every vertex and each entire circle must lie inside each convex edge half-plane.
    signs = set()
    samples = rings + [(vertex, 0.) for vertex in outline]
    for p, q in zip(outline, outline[1:] + outline[:1]):
        u, v = q[span] - p[span], q[t] - p[t]
        length = math.hypot(u, v)
        if length <= _EPS:
            raise ValueError("degenerate edge")
        for c, radius in samples:
            distance = (u*(c[t] - p[t]) - v*(c[span] - p[span])) / length
            if radius and abs(distance) <= radius + _EPS:
                raise ValueError("rim crosses outline")
            if abs(distance) > _EPS:
                signs.add(distance > 0)
    if len(signs) != 1 or abs(a[span] - b[span]) <= r + s + _EPS:
        raise ValueError("nonconvex outline or overlapping rims")
    rings.sort(key=lambda pair: pair[0][span])
    coords = [p[span] for p in outline]
    return dict(sha256=hashlib.sha256(data).hexdigest(), face=face, unit=binding, axis="xyz"[span],
                outward=outward, limits_mm=[min(coords), max(coords)],
                centers_mm=[c for c, _ in rings],
                diameters_mm=[2*radius for _, radius in rings])


def compare_faces(receiver, insert):
    def positions(face):
        i = "xyz".index(face["axis"])
        return [c[i] for c in face["centers_mm"]]

    a, b = positions(receiver)
    c, d = positions(insert)
    if abs((b-a) - (d-c)) > _EPS:
        raise ValueError("rim pitches differ")
    low, high = receiver["limits_mm"]
    cases = []
    for sign, first in ((1, c), (-1, d)):
        offset = a - sign*first
        start, end = sorted(offset + sign*x for x in insert["limits_mm"])
        gaps = [start - low, high - end]
        cases.append(dict(sign=sign, offset_mm=offset, projected_mm=[start, end], gaps_mm=gaps,
                          status="overrun" if min(gaps) < -_EPS else "contact" if min(gaps) <= _EPS else "clear"))
    return dict(receiver=receiver, insert=insert, pitch_mm=b-a, cases=cases,
                scope="selected_face_span_only", production_release=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for role in ("receiver", "insert"):
        parser.add_argument(role, type=Path)
        parser.add_argument(role + "_face", type=int)
    parser.add_argument("--approach-mm", type=float,
                        help="check nominal solids and a straight approach with optional Open CASCADE")
    args = parser.parse_args()

    def read(path):
        with path.open("rb") as stream:
            return stream.read(_LIMIT + 1)

    try:
        a, b = read(args.receiver), read(args.insert)
        if args.approach_mm is None:
            report = compare_faces(measure_face(a, args.receiver_face), measure_face(b, args.insert_face))
        else:
            from .step_pair import check_pair
            report = check_pair(a, args.receiver_face, b, args.insert_face, args.approach_mm)
        print(json.dumps(report, indent=2, allow_nan=False))
    except ImportError as exc:
        parser.error(f"solid check requires cadquery-ocp-novtk ({exc})")
    except (OSError, ValueError, KeyError, IndexError, RuntimeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
