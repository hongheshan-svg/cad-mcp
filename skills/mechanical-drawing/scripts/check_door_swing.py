"""Screen projected gaps of rectangular door frames about parallel vertical pins.

Work in a common X–Z plan, with +Y vertical. Dimensions are mm. The two
leaves may move independently from closed to their specified outward angles.
The result is a bound on separation along the closed width axis only.
"""
import argparse
import json
import math
from pathlib import Path


def _number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("expected a finite number")
    return value


def _vector(raw):
    if not isinstance(raw, (list, tuple)) or len(raw) != 3:
        raise ValueError("expected three coordinates")
    return tuple(map(_number, raw))


def _leaf(row):
    name = row["instance"]
    if not isinstance(name, str) or not name.strip():
        raise ValueError("missing instance identity")
    normal = row["outward"]
    if normal not in ("+x", "-x", "+z", "-z"):
        raise ValueError("expected outward +x, -x, +z or -z")
    n = 0 if normal[1] == "x" else 2
    w = 2 - n
    sign = 1 if normal[0] == "+" else -1
    low, high = map(_vector, row["bounds_mm"])
    if any(a >= b for a, b in zip(low, high)):
        raise ValueError("empty frame")
    a, b = row["pins"]
    centers = []
    for pin in (a, b):
        direction = _vector(pin["axis"])
        if math.dist(direction, (0, math.copysign(1, direction[1]), 0)) > 1e-9:
            raise ValueError("pin axis must be vertical and normalized")
        centers.append(_vector(pin["center_mm"]))
    bottom, top = sorted(centers, key=lambda c: c[1])
    if not low[1] <= bottom[1] < top[1] <= high[1]:
        raise ValueError("pin stations must be distinct and within frame height")
    if math.hypot(top[0] - bottom[0], top[2] - bottom[2]) > 1e-6:
        raise ValueError("pin centers are not coaxial")
    hinge = bottom[w]
    if low[w] <= hinge <= high[w]:
        raise ValueError("this check requires a pivot outside the frame width")
    sense = 1 if hinge < low[w] else -1
    far = max(abs(low[w] - hinge), abs(high[w] - hinge))
    outer, inner = sorted(sign * (bottom[n] - point[n]) for point in (low, high))
    if outer < 0:
        raise ValueError("pivot must be on or beyond the outer frame face")
    limit = _number(row["opening_deg"])
    if not 0 <= limit <= 90:
        raise ValueError("only outward openings from 0 to 90 degrees are supported")
    # u is distance along the closed leaf, v is depth inwards from the pivot.
    # The largest projection u*cos(t) + v*sin(t) is at the far inner corner.
    angle = min(math.radians(limit), math.atan2(inner, far))
    peak = far * math.cos(angle) + inner * math.sin(angle)
    end = math.radians(limit)
    return dict(instance=name, outward=normal, hinge_mm=hinge, width_direction=sense,
                height_mm=[low[1], high[1]], pin_spacing_mm=top[1] - bottom[1],
                pivot_to_free_edge_mm=far, pivot_to_inner_face_mm=inner, pivot_to_outer_face_mm=outer,
                peak_deg=math.degrees(angle), peak_projection_mm=peak, extra_reach_mm=peak - far,
                outward_beyond_closed_mm=far * math.sin(end) + outer * (1 - math.cos(end)))


def check(data):
    leaves = {}
    for raw in data["leaves"]:
        row = _leaf(raw)
        if row["instance"] in leaves:
            raise ValueError("duplicate instance")
        leaves[row["instance"]] = row
    if not leaves:
        raise ValueError("no door frames supplied")
    pairs = []
    used = set()
    for pair in data["opposing_pairs"]:
        if not isinstance(pair, list) or len(pair) != 2 or any(k not in leaves for k in pair):
            raise ValueError("expected two known frame instances")
        left, right = sorted((leaves[k] for k in pair), key=lambda leaf: leaf["hinge_mm"])
        if (left["outward"] != right["outward"] or left["width_direction"] != 1
                or right["width_direction"] != -1 or right["hinge_mm"] <= left["hinge_mm"]
                or max(row["height_mm"][0] for row in (left, right)) >= min(row["height_mm"][1] for row in (left, right))):
            raise ValueError("expected opposing leaves with common outward direction and overlapping heights")
        if used.intersection(pair):
            raise ValueError("frame already paired")
        used.update(pair)
        span = right["hinge_mm"] - left["hinge_mm"]
        gap = span - left["peak_projection_mm"] - right["peak_projection_mm"]
        pairs.append(dict(first=left["instance"], second=right["instance"], pin_span_mm=span,
                          closed_gap_mm=span - left["pivot_to_free_edge_mm"] - right["pivot_to_free_edge_mm"],
                          minimum_projected_gap_mm=gap, state="separated" if gap > 0 else "review"))
    return dict(leaves=list(leaves.values()), pairs=pairs, unpaired=[k for k in leaves if k not in used])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    args = parser.parse_args()
    print(json.dumps(check(json.loads(args.file.read_text(encoding="utf-8-sig"))),
                     ensure_ascii=False, indent=2, allow_nan=False))
