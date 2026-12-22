"""Inverse sizing of a two-pin pitch screw against surveyed mounting rows."""
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .jaw_pickup import Coordinate, Length
from .pitch_link import pose, reach
from .ring_plate import RingFile


class AnchorBolt(Strict):
    basis: Label
    shank_mm: Length
    head_diameter_mm: Length
    head_height_mm: Length
    tool_diameter_mm: Length
    approach_mm: Length


class PitchDesign(Strict):
    basis: Label
    link: RingFile
    travel_deg: tuple[Coordinate, Coordinate]
    rows_y_mm: list[Coordinate] = Field(min_length=1, max_length=4)
    increment_mm: Length
    extension_limit_mm: Length
    axial_reserve_mm: Length
    sleeve_envelope_mm: Length = Field(description="螺母全转相外包直径")
    seat_gap_mm: Length = Field(description="活动件至座板最低面的净距要求，含误差")
    bolt: AnchorBolt
    gauge_number: Label
    gauge_material: Label

    @model_validator(mode="after")
    def limits(self):
        if not -120 <= self.travel_deg[0] < 0 < self.travel_deg[1] <= 120:
            raise ValueError("pitch interval must straddle zero")
        if len(self.rows_y_mm) != len(set(self.rows_y_mm)):
            raise ValueError("repeated mounting row")
        return self


def size_rod(spec, q, origin, anchor, sleeve):
    """Extend the threaded end only. Do not move the eye or reduce engagement."""
    short, far = q.rod_band_mm
    minimum = q.engagement_mm + spec.axial_reserve_mm
    curve = reach(origin, q.moving_yz_mm, anchor, spec.travel_deg, q.rod_band_mm, sleeve,
                  q.end_loss_mm, minimum)
    delta = math.ceil(curve["extra_rod_band_mm"]/spec.increment_mm)*spec.increment_mm
    band = (short, far+delta)
    changed = reach(origin, q.moving_yz_mm, anchor, spec.travel_deg, band, sleeve, q.end_loss_mm, minimum)
    issues = []
    if curve["dead_centres_deg"]:
        issues.append("dead_centre")
    if curve["short_span_deficit_mm"] > 0:
        issues.append("short_end_unreachable")
    if delta > spec.extension_limit_mm:
        issues.append("extension_limit")
    if not changed["covers_engagement"]:
        issues.append("insufficient_engagement")
    return dict(required_extension_mm=curve["extra_rod_band_mm"], extension_mm=delta,
                minimum_with_reserve_mm=minimum, rod_band_mm=band, original=curve, revised=changed,
                issues=issues)


def plane_proof(origin, pin, anchor, travel, span_min, plane, envelopes, required, *, budget=4096):
    """Lower-bound clearance over every angle to a fixed upper half space.

    Each envelope gives (moving origin, local axial min/max, vertical half-size).
    A cylindrical cover uses its radius as half-size, independent of clocking.
    """
    radius = math.dist(origin, pin)
    if span_min <= 0 or not envelopes:
        raise ValueError("a positive minimum span and covers are required")
    pending = [tuple(travel)]
    calls = 0
    certified = math.inf
    while pending:
        if calls >= budget:
            return dict(proven=False, reason="budget", calls=calls, interval_deg=pending[-1])
        a, b = pending.pop()
        mid = (a+b)/2
        state = pose(origin, pin, anchor, mid)
        calls += 1
        # The chord limits pin travel. Normalizing two direction vectors of
        # lengths >= span_min changes their distance by at most 1/span_min.
        shift = 2*radius*math.sin(math.radians(b-a)/4)
        unit_shift = min(2., shift/span_min)
        theta = math.radians(state["rod_deg"])
        s, c = math.sin(theta), abs(math.cos(theta))
        lower = math.inf
        for key, (moving, low, high, half) in envelopes.items():
            z = state["pin_yz_mm"][1] if moving else anchor[1]
            gap = plane-z-max(low*s, high*s)-half*c
            if gap <= required+1e-5:
                return dict(proven=False, reason="envelope", calls=calls, angle_deg=mid,
                            member=key, envelope_gap_mm=gap)
            arm = math.hypot(max(abs(low), abs(high)), half)
            lower = min(lower, gap-arm*unit_shift-(shift if moving else 0.))
        if lower > required+1e-5:
            certified = min(certified, lower)
        elif b-a < 1e-6:
            return dict(proven=False, reason="resolution", calls=calls, interval_deg=[a, b])
        else:
            pending.extend(((mid, b), (a, mid)))
    return dict(proven=True, calls=calls, lower_bound_mm=certified)
