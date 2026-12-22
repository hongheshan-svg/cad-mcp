"""Common one-axis translation through a mixture of X and Y round-ended slots."""
from __future__ import annotations

from decimal import Decimal

from .slot_travel import _interval, _mm


_DIMENSIONS = ("width_mm", "center_distance_mm", "rod_diameter_mm", "dx_mm", "dy_mm")
_FIELDS = {"axis", *_DIMENSIONS}


def directed_slot_travel(slots: list[dict], axis: str, moving: str) -> dict:
    """Return signed travel of the moving plate or rod group along one XY axis.

    Each slot axis runs between its end-arc centers. Initial dx_mm and dy_mm
    always mean rod center minus slot midpoint in the shared XY frame. The
    other coordinate stays fixed. The closed interval allows contact and
    assumes perpendicular round rods, rigid translation and nominal geometry.
    Indices identify the zero-based input rows that limit the requested motion.
    """
    if axis not in ("x", "y"):
        raise ValueError("axis must be x or y")
    if moving not in ("plate", "rods"):
        raise ValueError("moving must be plate or rods")
    if not isinstance(slots, (list, tuple)) or not slots:
        raise ValueError("expected at least one slot")

    rows, bounds = [], []
    for index, slot in enumerate(slots):
        if not isinstance(slot, dict) or slot.keys() != _FIELDS:
            raise ValueError(f"slot {index} requires axis, {', '.join(_DIMENSIONS)}")
        if slot["axis"] not in ("x", "y"):
            raise ValueError(f"slot {index} axis must be x or y")
        width, pitch, diameter, dx, dy = (_mm(slot[key], key) for key in _DIMENSIONS)
        if min(width, pitch, diameter) <= 0:
            raise ValueError(f"slot {index} requires positive width, center distance and rod diameter")
        offset, fixed = (dx, dy) if axis == "x" else (dy, dx)
        parallel = slot["axis"] == axis
        half = pitch / 2
        radius = (width - diameter) / 2
        # In a transverse slice the straight segment absorbs any fixed offset
        # up to its end. Only the excess uses up the circular end clearance.
        distance = abs(fixed) if parallel else max(Decimal(0), abs(fixed) - half)
        row = dict(index=index, axis=slot["axis"], parallel=parallel,
                   half_straight_mm=float(half), radial_clearance_mm=float(radius),
                   fixed_distance_mm=float(distance), arc_allowance_mm=None, interval_mm=None)
        rows.append(row)
        if radius < 0:
            row["reason"] = "rod_too_large"
            continue
        if distance > radius:
            row["reason"] = "transverse_offset" if parallel else "axial_offset"
            continue
        arc = ((radius - distance) * (radius + distance)).sqrt()
        reach = half + arc if parallel else arc
        center = offset if moving == "plate" else -offset
        low, high = center - reach, center + reach
        row.update(arc_allowance_mm=float(arc), interval_mm=_interval(low, high))
        bounds.append((low, high))

    result = dict(geometry_only=True, axis=axis, moving=moving, slots=rows,
                  interval_mm=None, span_mm=0.0, zero_feasible=False)
    if len(bounds) != len(rows):
        return dict(result, reason="slot_infeasible")
    low = max(lo for lo, _ in bounds)
    high = min(hi for _, hi in bounds)
    if low > high:
        return dict(result, reason="disjoint_intervals")
    return dict(result, interval_mm=_interval(low, high), span_mm=float(high - low),
                zero_feasible=low <= 0 <= high,
                lower_limit_slots=[i for i, (lo, _) in enumerate(bounds) if lo == low],
                upper_limit_slots=[i for i, (_, hi) in enumerate(bounds) if hi == high])
