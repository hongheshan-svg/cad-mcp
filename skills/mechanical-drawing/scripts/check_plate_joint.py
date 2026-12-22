"""Bound face contact and penetration for orthogonal plate pairs at fixed datums.

All dimensions are in mm. The supplied transform locates the nominal midplane,
with local Z normal to the plate. Mark through-cut rectangles as void, and
enclose holes, fillets or other unmeasured material in uncertainty rectangles.
"""
import argparse
import itertools
import json
import math
from pathlib import Path


def _numbers(values, count):
    if (not isinstance(values, (tuple, list)) or len(values) != count or
            any(type(v) not in (int, float) or not math.isfinite(v) for v in values)):
        raise ValueError(f"expected {count} finite numbers")
    return values


def _axes(matrix):
    """Accept axis permutations and sign changes only, without rescaling."""
    if len(matrix) != 4 or _numbers(matrix[3], 4) != [0, 0, 0, 1]:
        raise ValueError("expected a homogeneous 4x4 transform")
    axes = []
    for row in matrix[:3]:
        x, y, z, shift = _numbers(row, 4)
        direction = [round(v) for v in (x, y, z)]
        if sum(map(abs, direction)) != 1 or math.dist(direction, (x, y, z)) > 1e-10:
            raise ValueError("plate axes must be parallel to assembly axes")
        k = next(i for i, value in enumerate(direction) if value)
        axes.append((k, direction[k], shift))
    permutation = [a[0] for a in axes]
    if sorted(permutation) != [0, 1, 2]:
        raise ValueError("dependent axes")
    inversions = sum(i > j for i, j in itertools.combinations(permutation, 2))
    if math.prod(a[1] for a in axes) != (-1)**inversions:
        raise ValueError("reflected transform")
    return axes


def _plate(spec, thickness, datum):
    axes = _axes(spec["transform_mm"])
    nominal, t = _numbers([spec["nominal_mm"], thickness], 2)
    if min(nominal, t) <= 0 or datum not in ("mid", "-z", "+z"):
        raise ValueError("expected positive thicknesses and a mid, -z or +z datum")
    shift = {"mid": 0, "-z": 1, "+z": -1}[datum] * (t - nominal) / 2
    limits = _numbers(spec["outline_box_mm"], 4)

    def box(rect):
        x, y, u, v = _numbers(rect, 4)
        if not (limits[0] <= x < u <= limits[2] and limits[1] <= y < v <= limits[3]):
            raise ValueError("invalid or out-of-bounds rectangle")
        local = [(x, u), (y, v), (shift - t / 2, shift + t / 2)]
        # Remove round-off from millimetre conversions in native transforms.
        bounds = [sorted(round(offset + sign * p, 8) for p in local[i]) for i, sign, offset in axes]
        if any(lo >= hi for lo, hi in bounds):
            raise ValueError("plate feature below numerical resolution")
        return bounds

    return (box(limits), [box(r) for r in spec["void_mm"]], [box(r) for r in spec["uncertain_mm"]])


def check(data):
    """Return bounds on the intersection, never a fit or assembly approval."""
    plates = data["plates"]
    if len(plates) != 2:
        raise ValueError("expected two plates")
    a, b = [_plate(p, p["thickness_mm"], p["datum"]) for p in plates]
    common = [(max(x, u), min(y, v)) for (x, y), (u, v) in zip(a[0], b[0], strict=True)]
    spans = [round(hi - lo, 8) for lo, hi in common]
    if min(spans) < 0:
        return {"state": "apart", "box_gap_mm": math.hypot(*(min(0, d) for d in spans))}
    if spans.count(0) > 1:
        return {"state": "edge_or_point_review"}
    contact = 0 in spans
    voids, uncertain = a[1] + b[1], a[2] + b[2]
    cells = []
    for k, (lo, hi) in enumerate(common):
        if lo == hi:
            cells.append([(lo, 1)])
            continue
        cuts = sorted({lo, hi, *(v for box in voids + uncertain for v in box[k] if lo < v < hi)})
        cells.append([((s + e) / 2, e - s) for s, e in itertools.pairwise(cuts)])

    known = unknown = 0.
    for cell in itertools.product(*cells):
        def inside(box):
            return all(lo <= coord <= hi for (lo, hi), (coord, _) in zip(box, cell, strict=True))

        if any(map(inside, voids)):
            continue
        value = math.prod(width for _, width in cell)
        if any(map(inside, uncertain)):
            unknown += value
        else:
            known += value
    state = ("contact" if contact else "overlap") if known else "review"
    return {"state": state, "intersection_box_mm": common, "unit": "mm2" if contact else "mm3",
            "lower": known, "upper": known + unknown}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("joint", type=Path)
    try:
        result = check(json.loads(parser.parse_args().joint.read_text(encoding="utf-8-sig")))
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2, allow_nan=False))
