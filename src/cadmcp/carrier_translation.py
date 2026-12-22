"""Common XY translation of a rigid, fixed-angle carrier with circular and slotted constraints."""
from itertools import combinations, product
import math
from typing import NamedTuple

from pydantic import model_validator

from .ir.common import Strict
from .joint_preload import Nonnegative, Positive, Source


class BoltFit(Strict):
    basis: Source
    shank_max_mm: Positive
    head_max_mm: Positive
    bore_diameter_loss_mm: Nonnegative
    seat_diameter_loss_mm: Nonnegative
    shank_position_error_mm: Nonnegative
    head_position_error_mm: Nonnegative

    @model_validator(mode="after")
    def check_head(self):
        if self.head_max_mm <= self.shank_max_mm:
            raise ValueError("counterbore head must exceed shank diameter")
        return self


class _Zone(NamedTuple):
    name: str
    center: complex
    radius: float
    half_span: float = 0.

    def margin(self, point):
        d = point-self.center
        return self.radius-math.hypot(max(0., abs(d.real)-self.half_span), d.imag)


def _crossings(circles, levels):
    # All slots share one direction. Their straight boundaries are horizontal
    # in this frame. Excess roots from the full circles are filtered below.
    for center, r in circles:
        yield center
        yield center-r
        yield center+r
        for y in levels:
            dy = abs(y-center.imag)
            if dy <= r:
                dx = math.sqrt((r-dy)*(r+dy))
                yield complex(center.real-dx, y)
                yield complex(center.real+dx, y)
    for (a, r), (b, s) in combinations(circles, 2):
        d = abs(b-a)
        if not d or d > r+s or d < abs(r-s):
            continue
        unit = (b-a)/d
        foot = a + unit*((r-s)*(r+s)/d+d)/2
        height = math.sqrt(max(0., (r+s-d)*(r+s+d)*(d-abs(r-s))*(d+abs(r-s))))/(2*d)
        yield foot + 1j*unit*height
        yield foot - 1j*unit*height


def _witness(zones, reserve):
    circles, levels = [], []
    for zone in zones:
        r = zone.radius-reserve
        if r < 0:
            return None
        circles.append((zone.center-zone.half_span, r))
        if zone.half_span:
            circles.append((zone.center+zone.half_span, r))
            levels.extend([zone.center.imag-r, zone.center.imag+r])
    for point in _crossings(circles, levels):
        if all(z.margin(point) >= reserve-1e-11 for z in zones):
            return point
    return None


def _solve(zones, axis, *, check=None):
    # Bisection on uniform radial reserve. Negative reserve is the minimum
    # common relaxation, never a recommended movement for assembly.
    lo = min(z.margin(0j) for z in zones)
    hi = min(z.radius for z in zones)
    point = 0j
    for _ in range(50):
        if hi-lo <= 1e-10:
            break
        mid = (lo+hi)/2
        candidate = _witness(zones, mid)
        if candidate is None:
            hi = mid
        else:
            lo, point = mid, candidate
    zones = check or zones  # Report all ties, including redundant screw constraints.
    lo = min(z.margin(point) for z in zones)
    shift = point*axis
    return dict(status="not_guaranteed" if lo < -1e-8 else "boundary" if lo <= 1e-8 else "positive",
                reserve_mm=lo, shift_xy_mm=[shift.real, shift.imag] if lo > 1e-8 else None,
                limiting=[z.name for z in zones if z.margin(point) <= lo+1e-7])


def _xy(point):
    return complex(*point[:2])


def joint_translation(locators, bolts, limits, fit):
    """All position budgets are radial relative to the installed first pin datum."""
    if not 1 <= len(bolts) <= 16:
        raise ValueError("expected 1 to 16 registered screws per carrier")
    first, slot = locators["seats"]
    a, b = map(_xy, slot["end_centers_mm"])
    axis = (b-a)/abs(b-a)
    pitch = _xy(slot["pin_mm"])-_xy(first["pin_mm"])
    direction = pitch/abs(pitch)
    datum = _xy(first["pin_mm"])-_xy(first["center_mm"])
    zones = [_Zone("round", datum/axis, locators["round_radial_mm"])]
    checks = []
    for i, bolt in enumerate(bolts):
        target = _xy(bolt["center_mm"])
        shank = (bolt["clearance_diameter_mm"]-fit.bore_diameter_loss_mm-fit.shank_max_mm)/2
        head = (bolt["seat_diameter_mm"]-fit.seat_diameter_loss_mm-fit.head_max_mm)/2
        shank -= fit.shank_position_error_mm
        head -= fit.head_position_error_mm
        zones.extend([_Zone(f"shank[{i}]", (target-_xy(bolt["exit_mm"]))/axis, shank),
                      _Zone(f"head[{i}]", (target-_xy(bolt["shoulder_mm"]))/axis, head)])
        checks.append(dict(center_mm=bolt["center_mm"], shank_radius_budget_mm=shank,
                           head_radius_budget_mm=head))
    # A disk containing another disk adds no restriction at any uniform reserve.
    active = [z for i, z in enumerate(zones) if not any(
        abs(z.center-q.center)+q.radius < z.radius or
        (q.center == z.center and q.radius == z.radius and j < i)
        for j, q in enumerate(zones))]
    cases, slots = [], []
    for dx, dy in product(sorted({-limits.pitch_error_mm, limits.pitch_error_mm}),
                          sorted({-limits.transverse_error_mm, limits.transverse_error_mm})):
        center = _xy(slot["pin_mm"])+direction*complex(dx, dy)-(a+b)/2
        constraint = _Zone(f"slot[{len(slots)}]", center/axis, locators["slot_radial_mm"],
                           locators["min_slot_span_mm"]/2)
        slots.append(constraint)
        cases.append(dict(error_mm=[dx, dy], **_solve(active+[constraint], axis, check=zones+[constraint])))
    # Convexity makes the four corners sufficient both for a fixed shift
    # and when a different shift can be chosen after measuring each part.
    worst = min(cases, key=lambda case: case["reserve_mm"])
    return dict(bolts=checks, adjustable_status=worst["status"], adjustable_reserve_mm=worst["reserve_mm"],
                corners=cases, fixed=_solve(active+slots, axis, check=zones+slots), production_release=False)
