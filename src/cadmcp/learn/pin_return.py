"""Bound a premature -X pin return anywhere during one +Z refill of a straight train."""
import math

from ..ir.assembly_resolve import translate
from .step_pair import _boolean_overlap, _mounted, _require_solid

_EPS = 1e-6
_SEARCH_MM = .005


def _box(shape):
    from OCP.Bnd import Bnd_Box
    from OCP.BRepBndLib import BRepBndLib

    box = Bnd_Box()
    BRepBndLib.AddOptimal_s(_require_solid(shape), box, False, True)
    if box.IsVoid() or box.IsOpen():
        raise ValueError("expected a bounded solid")
    lo, hi = box.CornerMin().Coord(), box.CornerMax().Coord()
    if any(not math.isfinite(v) or abs(v) > 1e8 for v in (*lo, *hi)) or any(
            a >= b for a, b in zip(lo, hi, strict=True)):
        raise ValueError("invalid solid bounds")
    return lo, hi


def _bound(box, swept, stroke, margin):
    lo, hi = box
    lower, upper = swept
    # Separable bounds: the pin's Y/Z coordinates cannot change under
    # return. Otherwise, keep the complete X projection of the product.
    for axis in (1, 2):
        gap = max(lo[axis]-upper[axis], lower[axis]-hi[axis])
        if gap > margin:
            return dict(axis="XYZ"[axis], gap_mm=gap, clearance_lower_mm=stroke, opened_bound=True)
    gap = lo[0]-upper[0]
    if lower[0]-hi[0] > margin:
        return dict(axis="X", gap_mm=lower[0]-hi[0], clearance_lower_mm=stroke, opened_bound=True)
    return dict(axis="X", gap_mm=gap, clearance_lower_mm=max(0., min(stroke, gap-margin)),
                opened_bound=gap > margin)


def _positions(work, boxes, pitch, count):
    # A center pose and a few other probes per possible occurrence. A miss
    # here never contributes to the lower bound, including at the endpoints.
    for piece in range(1, count+1):
        start = work[0][2]-piece*pitch
        end = work[1][2]-piece*pitch
        clips = [(max(0., lo[2]-end), min(pitch, hi[2]-start)) for lo, hi in boxes.values()]
        intervals = [(a, b) for a, b in clips if a < b]
        for phase in (.5, .25, .75, .125, .875, 0., 1.):
            for a, b in intervals:
                yield piece, a+(b-a)*phase


def _witness(product, opened, piece, pitch, travel, drop):
    offset = travel-piece*pitch
    target = _mounted(product, translate(0., 0., offset)[:3], copy=False)
    overlap, reverse = {}, {}
    for name, body in opened.items():
        pin = _mounted(body, translate(-drop, 0., 0.)[:3], copy=False)
        volume, _ = _boolean_overlap(pin, target)
        if volume <= _EPS:
            continue
        other, _ = _boolean_overlap(target, pin)
        if other <= _EPS or not math.isclose(volume, other, rel_tol=1e-4, abs_tol=_EPS):
            raise ValueError("inconsistent pin overlap witness")
        overlap[name], reverse[name] = volume, other
    if overlap:
        return dict(piece=piece, travel_mm=travel, return_mm=drop, product_delta_z_mm=offset,
                    pin_delta_x_mm=-drop, overlap_mm3=overlap, reverse_overlap_mm3=reverse)


def inspect_pin_return(product, opened, pitch_mm, count, retract_mm, pin_error_mm, running_gap_mm):
    """Use nominal fully retracted pins and the product in its destination pose.

    Piece n starts at -n*pitch relative to the product and travels one pitch.
    Relative pin errors are bounded independently along each axis, including
    size error. No rotation, load, timing or non-product obstacles are covered.
    """
    dims = (pitch_mm, retract_mm, pin_error_mm, running_gap_mm)
    if (type(count) is not int or not 1 <= count <= 64 or
            any(type(v) not in (int, float) or not 0 <= v <= 1e6 for v in dims) or
            min(pitch_mm, retract_mm) <= 0 or not isinstance(opened, dict) or
            not 1 <= len(opened) <= 8 or any(not isinstance(k, str) or not k.strip() for k in opened)):
        raise ValueError("expected nominal opened pins and finite refill dimensions")
    work = _box(product)
    boxes = {name: _box(body) for name, body in opened.items()}
    # The union of the count adjacent closed Z intervals is [-count*pitch,0].
    swept = ((*work[0][:2], work[0][2]-count*pitch_mm), work[1])
    margin = pin_error_mm+running_gap_mm+_EPS
    limits = {name: _bound(box, swept, retract_mm, margin) for name, box in boxes.items()}
    lower = min(row["clearance_lower_mm"] for row in limits.values())
    result = dict(scope="identical_parts_straight_refill_only", status="unresolved",
                  pitch_mm=pitch_mm, count=count, retract_mm=retract_mm, pin_error_mm=pin_error_mm,
                  running_gap_mm=running_gap_mm, numerical_guard_mm=_EPS, swept_box_mm=swept,
                  opened_boxes_mm=boxes, pin_bounds=limits, clearance_lower_mm=lower,
                  opened_bound=all(row["opened_bound"] for row in limits.values()),
                  collision_upper_mm=None, witnesses=[], probes=0, safe_return_verified=False,
                  motion_authorized=False, production_release=False, mechanical_verified=False)
    if lower == retract_mm:
        return dict(result, reason="stroke_within_box_bound")

    def probe(n, travel, drop):
        result["probes"] += 1
        return _witness(product, opened, n, pitch_mm, travel, drop)

    # Search for a positive-volume counterexample, including intermediate
    # returns for pins that could pass completely through a thin workpiece.
    positions = list(dict.fromkeys(_positions(work, boxes, pitch_mm, count)))
    fractions = (1., .5, .25, .75)
    if not lower:
        fractions = (0., *fractions)
    for fraction in fractions:
        drop = lower+(retract_mm-lower)*fraction
        for n, travel in positions:
            if result["probes"] >= 64:
                return dict(result, reason="witness_budget")
            hit = probe(n, travel, drop)
            if not hit:
                continue
            if lower > 0 and drop <= lower:
                raise ValueError("interference contradicts the swept box bound")
            # Narrow only the positive witness. Shape overlap need not be
            # monotonic, so never upgrade the guaranteed clearance on a miss.
            a, b = lower, drop
            for _ in range(16):
                if b-a <= _SEARCH_MM:
                    break
                mid = (a+b)/2
                if better := probe(n, travel, mid):
                    b, hit = mid, better
                else:
                    a = mid
            return dict(result, status="collision", collision_upper_mm=b, witnesses=[hit])
    return dict(result, reason="no_positive_witness")
