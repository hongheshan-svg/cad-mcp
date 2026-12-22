"""Geometric translation limits for parallel, round-ended slots and round rods.

All rods translate together along the slot axes without rotation. Contact is
allowed at the boundary. This does not check loaded travel, head clearance,
preload, strength, tolerances or interference with the rest of the assembly.
"""
from __future__ import annotations

import math
from decimal import Decimal


_FIELDS = ("width_mm", "center_distance_mm", "rod_diameter_mm", "axial_offset_mm", "transverse_offset_mm")


def _mm(value, field: str) -> Decimal:
    if type(value) not in (int, float):
        raise ValueError(f"{field} must be a finite number")
    # Compare nominal dimensions as entered. For example, (6.6 - 6) / 2
    # must allow a 0.3 mm transverse offset exactly at the contact limit.
    number = Decimal(str(value))
    if not math.isfinite(float(number)):
        raise ValueError(f"{field} must be a finite number")
    return number


def _interval(lo: Decimal, hi: Decimal) -> list[float]:
    if not all(math.isfinite(float(x)) for x in (lo, hi, hi - lo)):
        raise ValueError("translation outside finite range")
    return [float(lo), float(hi)]


def _outside_segment(r: Decimal, radius: Decimal, distance: Decimal, depth: Decimal) -> tuple[float, float]:
    """Volume and centroid scale along the vector from end center to rod center."""
    if distance <= radius - r:
        return 0., 0.
    if distance >= radius + r:
        scale = 1.
        volume = math.pi * float(r * r * depth)
    else:
        # The rod fits the strip. Its portion behind the end center is
        # contained in the disk translated back to that center's axial station.
        # Subtract the slot's circular cap from the rod cap at the common chord.
        diff, total = radius - r, radius + r
        x = (diff * total + distance * distance) / (2 * distance)
        y = ((total - distance) * (total + distance)
             * (distance - diff) * (distance + diff)).sqrt() / (2 * distance)

        def cap(a, t):
            theta = math.atan2(float(y), float(t))
            if theta < .001:  # avoid cancellation near internal tangency
                return float(a * a) * theta**3 * (2 / 3 - 2 * theta**2 / 15)
            return float(a * a) * (theta - math.sin(theta) * math.cos(theta))

        # The two caps have the same chord. Their first moments relative
        # to their own centers (2*y**3/3) cancel in the difference.
        rod_cap = cap(r, x - distance)
        area = rod_cap - cap(radius, x)
        volume = area * float(depth)
        scale = rod_cap / area if area > 0 else 0.
    if not math.isfinite(volume) or volume <= 0:
        raise ValueError("slot overlap outside numeric resolution")
    return volume, scale


def _plate_sweep(slots: list[dict], request: dict) -> dict:
    """Fixed rods, pure axial plate translation, isolated constant-section slots."""
    keys = ("lower_mm", "upper_mm", "engagement_mm", "reserve_mm")
    if not isinstance(request, dict) or set(request) != set(keys):
        raise ValueError(f"plate_sweep requires {', '.join(keys)}")
    lo, hi, depth, reserve = (_mm(request[k], k) for k in keys)
    if lo > hi or depth <= 0 or reserve < 0:
        raise ValueError("ordered plate limits, positive engagement and nonnegative reserve required")
    lower, upper, rows = [], [], []
    for i, slot in enumerate(slots):
        w, pitch, diameter, axial, b = (_mm(slot[k], k) for k in _FIELDS)
        r, radius = diameter / 2, w / 2
        c = radius - r - reserve
        if c < abs(b):
            raise ValueError(f"slot {i} lacks lateral clearance for reserve; lengthening cannot fix it")
        reach = pitch / 2 + ((c - b) * (c + b)).sqrt()
        lower.append(axial - reach)
        upper.append(axial + reach)
        # Positive plate motion moves the rod toward the negative slot end.
        negative = max(Decimal(0), hi - upper[-1])
        positive = max(Decimal(0), lower[-1] - lo)
        volumes = []
        for shift in (lo, hi):
            over = max(Decimal(0), abs(axial - shift) - pitch / 2)
            distance = (over * over + b * b).sqrt()
            volumes.append(_outside_segment(r, radius, distance, depth)[0])
        _, revised = _interval(Decimal(0), pitch + positive + negative)
        rows.append(dict(index=i, endpoint_overlap_mm3=volumes,
                         extend_negative_end_mm=float(negative), extend_positive_end_mm=float(positive),
                         revised_center_distance_mm=revised,
                         midpoint_shift_mm=float((positive - negative) / 2)))
    low, high = max(lower), min(upper)
    return dict(plate_interval_mm=_interval(low, high) if low <= high else None,
                covers_requested_range=low <= lo and hi <= high, slots=rows,
                geometry_only=True, production_release=False)


def plate_travel_probes(slots: list[dict], margin_mm: float) -> list[dict]:
    """Plan discrete CAD checks for a moving plate with fixed round gauges.

    Slot indices follow the input order. Outside probes deliberately intersect
    the limiting slots and must be kept separate from deliverable assemblies.
    """
    margin = float(_mm(margin_mm, "margin_mm"))
    result = common_slot_travel(slots)
    if not result["zero_feasible"]:
        raise ValueError("installed position must be feasible")
    high, low = (-v for v in result["interval_mm"])
    if not 0 < margin < (high - low) / 2:
        raise ValueError("margin must be positive and less than half the travel")
    values = [low - margin, low + margin, high - margin, high + margin]
    if not (all(map(math.isfinite, values)) and values[0] < low < values[1] < values[2] < high < values[3]):
        raise ValueError("probe positions must be finite and distinguishable")
    probes = []
    for name, dz in zip(("Installed", "LowerInside", "UpperInside", "LowerOutside", "UpperOutside"),
                        (0., values[1], values[2], values[0], values[3]), strict=True):
        hits = [row["index"] for row in result["slots"]
                if not row["interval_mm"][0] <= -dz <= row["interval_mm"][1]]
        probes.append(dict(name=name, plate_shift_mm=dz, expected_hit_slots=hits))
    return probes


def common_slot_travel(slots: list[dict]) -> dict:
    """Intersect the allowable signed displacements of all rods, in mm.

    Each row specifies width_mm, center_distance_mm (distance between end-arc
    centers, not overall slot length), rod_diameter_mm, axial_offset_mm and
    transverse_offset_mm. Offsets are initial rod center minus slot midpoint in
    one common directed frame. Positive displacement adds to the axial offset.
    Negate and reverse the endpoints for a moving slotted plate with fixed rods.

    An empty intersection has interval_mm=None. A single point is feasible
    contact with no sliding range. Slot indices are zero-based.
    """
    return _common_travel(slots, allow_round=False)


def _common_travel(slots, *, allow_round):
    """A measured round bore is the zero-pitch limit of a capsule."""
    if not isinstance(slots, (list, tuple)) or not slots:
        raise ValueError("expected at least one slot")
    rows, bounds = [], []
    for index, slot in enumerate(slots):
        if not isinstance(slot, dict) or set(slot) != set(_FIELDS):
            raise ValueError(f"slot {index} requires {', '.join(_FIELDS)}")
        width, pitch, diameter, axial, transverse = (_mm(slot[key], key) for key in _FIELDS)
        if min(width, diameter) <= 0 or pitch < 0 or (pitch == 0 and not allow_round):
            raise ValueError(f"slot {index} requires positive width, center distance and rod diameter")
        radius = (width - diameter) / 2
        half = pitch / 2
        row = dict(index=index, half_straight_mm=float(half), radial_clearance_mm=float(radius),
                   interval_mm=None, arc_allowance_mm=None)
        rows.append(row)
        if radius < 0:
            row["reason"] = "rod_too_large"
            continue
        if abs(transverse) > radius:
            row["reason"] = "transverse_offset"
            continue
        # The admissible rod centers form a capsule with the same centerline
        # and radius reduced by the rod radius. Slice it at the measured offset.
        arc = ((radius - transverse) * (radius + transverse)).sqrt()
        reach = half + arc
        low, high = -axial - reach, -axial + reach
        row.update(arc_allowance_mm=float(arc), interval_mm=_interval(low, high))
        bounds.append((low, high))

    result = dict(geometry_only=True, interval_mm=None, span_mm=0.0, zero_feasible=False, slots=rows)
    if len(bounds) != len(rows):
        return dict(result, reason="slot_infeasible")
    low = max(pair[0] for pair in bounds)
    high = min(pair[1] for pair in bounds)
    if low > high:
        return dict(result, reason="disjoint_intervals")
    return dict(result, interval_mm=_interval(low, high), span_mm=float(high - low),
                zero_feasible=low <= 0 <= high,
                lower_limit_slots=[i for i, (lo, _) in enumerate(bounds) if lo == low],
                upper_limit_slots=[i for i, (_, hi) in enumerate(bounds) if hi == high])
