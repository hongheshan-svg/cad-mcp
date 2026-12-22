"""Translational fit of a round locator and a straight slot in an assembled XY plane."""
import math
from itertools import product

from .carrier_translation import BoltFit
from .ir.common import Strict
from .joint_preload import Nonnegative, Positive, Source


class LocatorEnvelope(Strict):
    pin_max_mm: Positive
    round_min_mm: Positive
    slot_width_min_mm: Positive
    slot_span_loss_mm: Nonnegative
    pitch_error_mm: Nonnegative
    transverse_error_mm: Nonnegative


class LocatorReview(Strict):
    basis: Source
    limits: LocatorEnvelope | None = None
    bolt_fit: BoltFit | None = None


def _xy(point):
    return complex(*point[:2])


def locator_pair(rows, limits):
    """Each error box corner is tested because distance to a segment is convex."""
    if len(rows) != 2 or {r["kind"] for r in rows} != {"round", "slot"}:
        raise ValueError("expected one verified round opening and one slot")
    first, second = sorted(rows, key=lambda row: row["kind"])
    pitch = _xy(second["pin_mm"])-_xy(first["pin_mm"])
    a, b = map(_xy, second["end_centers_mm"])
    if min(abs(pitch), abs(b-a)) < 1e-6:
        raise ValueError("degenerate locator spacing")
    direction = pitch/abs(pitch)
    axis = (b-a)/abs(b-a)
    relative = axis/direction
    angle = math.degrees(math.atan2(abs(relative.imag), abs(relative.real)))
    offset = pitch-((a+b)/2-_xy(first["center_mm"]))
    result = dict(pin_pitch_mm=abs(pitch), slot_span_mm=abs(b-a), slot_angle_to_pitch_deg=angle,
                  aligned=angle <= 1e-6, seats=[first, second], status="missing_limits")
    if limits is None:
        return result

    span = abs(b-a)-limits.slot_span_loss_mm
    if span <= 0:
        raise ValueError("slot span loss consumes the entire straight travel")
    rc = (limits.round_min_mm-limits.pin_max_mm)/2
    sc = (limits.slot_width_min_mm-limits.pin_max_mm)/2
    errors = []
    for dx, dy in product((-limits.pitch_error_mm, limits.pitch_error_mm),
                          (-limits.transverse_error_mm, limits.transverse_error_mm)):
        v = (offset+direction*complex(dx, dy))/axis
        distance = math.hypot(max(0., abs(v.real)-span/2), v.imag)
        errors.append((distance, dx, dy))
    worst, longitudinal, transverse = max(errors)
    # A common translation may use the round hole clearance, but cannot cure
    # an oversized pin in either opening. Do not add clearance for other joints.
    residual = rc+sc-worst
    def status(value):
        return "interference_possible" if value < -1e-9 else "zero_margin" if value <= 1e-9 else "positive_margin"

    tightest = min(rc, sc, residual)
    result.update(round_radial_mm=rc, slot_radial_mm=sc, min_slot_span_mm=span,
                  worst_center_distance_to_segment_mm=worst, worst_error_mm=[longitudinal, transverse],
                  centered_round_slot_margin_mm=sc-worst, combined_margin_mm=residual,
                  centered_status=status(min(rc, sc-worst)), status=status(tightest),
                  required_translation_mm=max(0., worst-sc) if tightest >= -1e-9 else None)
    return result
