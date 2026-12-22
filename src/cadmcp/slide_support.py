"""Quasi-static gravity projection over the changing contact hull of a sliding part."""
from itertools import pairwise
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .slot_layout import Allowance, Length, Position

_EPS = 1e-7
Point = tuple[Position, Position]


class FlatPatch(Strict):
    low_mm: Point
    high_mm: Point

    @model_validator(mode="after")
    def positive(self):
        if min(b-a for a, b in zip(self.low_mm, self.high_mm)) < .001:
            raise ValueError("use positive-area contact rectangles at least 0.001 mm wide")
        return self


class GravityCase(Strict):
    center_mm: Point = Field(description="初位合重心在支承平面的投影，含工装和载荷")
    uncertainty_mm: tuple[Allowance, Allowance] = Field(description="两轴双向偏移上界")
    margin_mm: Allowance = Field(description="两轴各额外内缩的投影余量")


class SlideSupport(Strict):
    basis: Label = Field(description="共面、重心、载荷及接触区域的来源或假设")
    direction: Literal["+X", "-X", "+Y", "-Y"]
    stroke_mm: Length = Field(ge=.001)
    feet: dict[Label, FlatPatch] = Field(min_length=1, max_length=32, description="随动底面初位，单位 mm")
    seats: dict[Label, FlatPatch] = Field(min_length=1, max_length=32, description="固定等高支承实面，避开孔槽")
    loads: dict[Label, GravityCase] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def budget(self):
        if len(self.feet)*len(self.seats) > 64:
            raise ValueError("at most 64 contact pairs")
        return self


def _contacts(request, axis, sign):
    def along(rect):
        return sorted((sign*rect.low_mm[axis], sign*rect.high_mm[axis]))

    for foot, a in request.feet.items():
        for seat, b in request.seats.items():
            lo = max(a.low_mm[1-axis], b.low_mm[1-axis])
            hi = min(a.high_mm[1-axis], b.high_mm[1-axis])
            x, y = along(a)
            u, v = along(b)
            if hi-lo > _EPS and max(0., u-y) < min(request.stroke_mm, v-x):
                yield (foot, seat, x, y, u, v, lo, hi)


def _edge(points, cross):
    """Rightmost hull point at a transverse ordinate, by an upper monotone chain."""
    hull = []
    for y, x in sorted(points.items()):
        while len(hull) > 1:
            a, b = hull[-2]
            c, d = hull[-1]
            if (d-b)*(y-c) > (x-d)*(c-a):
                break
            hull.pop()
        hull.append((y, x))
    for (a, b), (c, d) in pairwise(hull):
        if a <= cross <= c:
            return b+(d-b)*((cross-a)/(c-a))
    raise ValueError("missing support section")


def _gaps(active, limits, travel):
    # In load coordinates both clipped ends are non-increasing with travel.
    # Each limiting section of the convex hull has the same monotonicity
    # while the active pairs (and hence their transverse coordinates) stay fixed.
    back, front = {}, {}
    for _, _, x, y, u, v, lo, hi in active:
        for t in (lo, hi):
            front[t] = max(front.get(t, -float("inf")), min(y, v-travel))
            back[t] = max(back.get(t, -float("inf")), -max(x, u-travel))
    left, right, low, high = limits
    if not front:
        return "no_contact", None, None
    if low <= min(front)+_EPS or high >= max(front)-_EPS:
        return "transverse_limit", None, None
    rear = min(_edge(back, t)+left for t in (low, high))
    forward = min(_edge(front, t)-right for t in (low, high))
    return "section", rear, forward


def _case(contacts, events, limits):
    holds = []

    def hold(lo, hi, reason):
        holds.append(dict(from_mm=lo, to_mm=hi, reason=reason))

    for pos in events:
        # At a handover, exclude edge-only contacts on BOTH sides.
        active = [r for r in contacts if r[4]-r[3]+_EPS < pos < r[5]-r[2]-_EPS]
        state, rear, front = _gaps(active, limits, pos)
        if state != "section":
            hold(pos, pos, state)
        else:
            if rear <= _EPS:
                hold(pos, pos, "rear_limit")
            if front <= _EPS:
                hold(pos, pos, "forward_limit")

    for a, b in pairwise(events):
        mid = (a+b)/2
        active = [r for r in contacts if r[4]-r[3] < mid < r[5]-r[2]]
        state, rear_a, front_a = _gaps(active, limits, a)
        if state != "section":
            hold(a, b, state)
            continue
        _, rear_b, front_b = _gaps(active, limits, b)
        for i, at_a, at_b, reason in ((1, rear_a, rear_b, "rear_limit"), (2, front_a, front_b, "forward_limit")):
            if max(at_a, at_b) <= _EPS:
                hold(a, b, reason)
            elif min(at_a, at_b) <= _EPS:
                lo, hi = a, b
                while hi-lo > _EPS:
                    center = (lo+hi)/2
                    if (_gaps(active, limits, center)[i] <= _EPS) == (at_a <= _EPS):
                        lo = center
                    else:
                        hi = center
                if i == 1:
                    hold(a, hi, reason)
                else:
                    hold(lo, b, reason)
    holds.sort(key=lambda h: (h["from_mm"], h["to_mm"]))
    first = holds[0]["from_mm"] if holds else None
    return dict(status="hold" if holds else "projection_inside", first_hold_mm=first,
                remaining_stroke_mm=None if first is None else events[-1]-first, holds=holds)


def check_slide_support(request: SlideSupport):
    axis = "XY".index(request.direction[1])
    sign = 1 if request.direction[0] == "+" else -1
    contacts = list(_contacts(request, axis, sign))
    events = {0., request.stroke_mm}
    for _, _, x, y, u, v, _, _ in contacts:
        events.update((max(0., u-y), min(request.stroke_mm, v-x)))
    events = sorted(events)
    results = {}
    for name, load in request.loads.items():
        x = sign*load.center_mm[axis]
        y = load.center_mm[1-axis]
        dx = load.uncertainty_mm[axis]+load.margin_mm
        dy = load.uncertainty_mm[1-axis]+load.margin_mm
        results[name] = _case(contacts, events, (x-dx, x+dx, y-dy, y+dy))
    return dict(basis=request.basis, direction=request.direction, stroke_mm=request.stroke_mm,
                events_mm=events, loads=results,
                contacts=[dict(foot=f, seat=s, enters_mm=u-y, leaves_mm=v-x)
                          for f, s, x, y, u, v, _, _ in contacts],
                status="hold" if any(r["holds"] for r in results.values()) else "projection_inside",
                coverage="coplanar_rectangular_contacts_gravity_only", motion_authorized=False,
                production_release=False, unresolved=["接触压强、承载与挠度", "牵引力、惯性及摩擦", "定位、共面性与通行空间"])
