"""Continuous separation certificates for a group translating along one world axis."""
from __future__ import annotations

import math
from collections.abc import Mapping
from fractions import Fraction


def _vector(values, size):
    if not isinstance(values, (tuple, list)) or len(values) != size:
        raise ValueError(f"expected {size} coordinates")
    try:
        if not all(type(v) in (float, int) and math.isfinite(v) for v in values):
            raise ValueError("expected finite numeric coordinates")
        # Work in the supplied decimal millimetres. Rounding a translated
        # endpoint before comparison can turn tangency into a positive gap.
        return tuple(Fraction(str(v)) for v in values)
    except OverflowError as exc:
        raise ValueError("coordinate exceeds numeric range") from exc


def _state(gaps):
    gap = max(gaps)
    return "separated" if gap > 0 else "touching" if gap == 0 else "overlapping"


def _pair(box, obstacle, offset, axis):
    # On axis i the boxes intersect iff the translation is in [lo, hi].
    spans = [(obstacle[i] - box[i + 1], obstacle[i + 1] - box[i]) for i in (0, 2, 4)]
    start = [max(lo - d, d - hi) for (lo, hi), d in zip(spans, offset)]
    end = [max(lo, -hi) for lo, hi in spans]
    swept = [max(lo - max(0, d), min(0, d) - hi) for (lo, hi), d in zip(spans, offset)]
    state = _state(swept)
    interval = None
    if state != "separated":
        enter, leave = sorted(1 - limit / offset[axis] for limit in spans[axis])
        interval = [float(max(0, enter)), float(min(1, leave))]
    try:
        gaps = [float(g) for g in swept]
        distance = math.hypot(*(max(0., g) for g in gaps))
    except OverflowError as exc:
        raise ValueError("gap exceeds numeric range") from exc
    if not math.isfinite(distance):
        raise ValueError("distance exceeds numeric range")
    return dict(status="proven_separated" if state == "separated" else "unresolved",
                start_state=_state(start), end_state=_state(end), sweep_state=state,
                interval_t=interval, min_gap_mm=distance, axis_gaps_mm=gaps)


def validate_boxes(components):
    if not isinstance(components, Mapping) or not components or not all(
            isinstance(key, str) and key.strip() == key and key for key in components):
        raise ValueError("expected a mapping of component names to boxes")
    boxes = {name: _vector(box, 6) for name, box in components.items()}
    for name, box in boxes.items():
        if any(box[i] >= box[i + 1] for i in (0, 2, 4)):
            raise ValueError(f"invalid bounds for {name}")
    return boxes


def check_approach(components, moving, offset_mm) -> dict:
    """Check all moving–stationary pairs using final [xmin,xmax,ymin,ymax,zmin,zmax] boxes.

    Translation is (1-t)*offset_mm, 0 <= t <= 1. interval_t includes contact.
    States describe boxes only. Positive axis gaps prove separation. A negative
    value is the translation needed to separate the projected intervals in the
    nearer direction, with a minus sign. min_gap_mm is the nonnegative Euclidean
    lower bound for the solids, conditional on the supplied enclosing boxes.
    """
    boxes = validate_boxes(components)
    if (not isinstance(moving, (tuple, list)) or not moving
            or not all(isinstance(key, str) and key in components for key in moving)
            or len(set(moving)) != len(moving) or len(moving) == len(components)):
        raise ValueError("expected distinct moving components and at least one stationary component")
    offset = _vector(offset_mm, 3)
    axes = [i for i, d in enumerate(offset) if d]
    if len(axes) != 1:
        raise ValueError("expected a nonzero offset along exactly one axis")
    axis, = axes
    stationary = sorted(boxes.keys() - set(moving))
    pairs = [dict(moving=a, stationary=b, **_pair(boxes[a], boxes[b], offset, axis))
             for a in moving for b in stationary]
    proven = sum(row["status"] == "proven_separated" for row in pairs)
    return dict(method="axis_aligned_aabb_sweep",
                status="proven_separated" if proven == len(pairs) else "unresolved",
                axis="xyz"[axis], offset_mm=list(offset_mm), travel_mm=abs(offset_mm[axis]),
                total=len(pairs), proven_separated=proven, unresolved=len(pairs) - proven,
                min_gap_mm=min(row["min_gap_mm"] for row in pairs), pairs=pairs)
