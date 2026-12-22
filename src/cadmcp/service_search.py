"""Search a bounded displacement lattice for a rigid service move."""
from __future__ import annotations

from fractions import Fraction
from heapq import heappop, heappush
from itertools import count
from math import ceil, floor, isfinite, lcm, sqrt
from typing import Literal

from pydantic import Field, model_validator

from .approach import _vector, validate_boxes
from .drawing_scope import spec_digest
from .ir import AssemblySpec
from .ir.common import Strict
from .selection_order import screening_only
from .service_route import Box, Label, Point, ServicePath, ServiceScene, _shift, _space, _trial
from .slot_layout import Allowance, Length


class ContactTrial(Strict):
    moving: Label
    stationary: Label
    mode: Literal["separate", "slide"] = Field(default="separate", description="首步脱离，或仅作沿面滑动试算")


class SlideOpening(Strict):
    """Coplanar circular footprint and a round or axis-aligned obround opening."""
    moving: Label
    stationary: Label
    center_mm: Point
    face_radius_mm: Length
    slot_start_mm: Point
    slot_end_mm: Point
    opening_radius_mm: Length
    margin_mm: Allowance

    def normal_axis(self, boxes):
        a, b = boxes[self.moving], boxes[self.stationary]
        p, q = self.slot_start_mm, self.slot_end_mm
        axes = [i for i in range(3) if self.center_mm[i] == p[i] == q[i] and
                (a[2*i] == b[2*i+1] == p[i] or a[2*i+1] == b[2*i] == p[i])]
        if (len(axes) != 1 or sum(x != y for x, y in zip(p, q)) > 1
                or any(not box[2*i] <= value <= box[2*i+1] for box, point in
                       [(a, self.center_mm), (b, p), (b, q)] for i, value in enumerate(point))):
            raise ValueError("expected a coplanar end face and axis-aligned slot on opposing box faces")
        return axes[0]


class ServiceSearch(ServiceScene):
    travel_mm: Box = Field(description="累计位移上下界，按 X、Y、Z 依次给出，含零点，锁定轴填 0,0")
    target_mm: Box = Field(description="累计位移的目标区间，必须排除原位")
    pitch_mm: tuple[Length, Length, Length]
    cost_per_mm: tuple[Length, Length, Length]
    turn_cost: Allowance
    trace_contacts: list[ContactTrial] = Field(
        default_factory=list, description="仅供诊断，允许跟踪原有相切，始终待核")
    openings: list[SlideOpening] = Field(default_factory=list, max_length=64)
    max_states: int = Field(default=20000, gt=0, le=100000, strict=True)

    @model_validator(mode="after")
    def validate_search(self):
        def contains_origin(box):
            return all(box[i] <= 0 <= box[i+1] for i in (0, 2, 4))

        if not contains_origin(self.travel_mm) or contains_origin(self.target_mm):
            raise ValueError("travel must include zero and the goal must exclude it")
        for i in (0, 2, 4):
            if not self.travel_mm[i] <= self.target_mm[i] <= self.target_mm[i+1] <= self.travel_mm[i+1]:
                raise ValueError("target must be ordered and inside travel")
        pairs = {(item.moving, item.stationary) for item in self.trace_contacts}
        if len(pairs) != len(self.trace_contacts) or any(
                a not in self.moving or b not in self.components or b in self.moving for a, b in pairs):
            raise ValueError("trace contacts must be distinct moving/stationary pairs")
        for slot in self.openings:
            if (slot.moving, slot.stationary) not in pairs:
                raise ValueError("opening requires an explicitly traced contact pair")
            slot.normal_axis(self.components)
        return self


def _openings(request, pitch):
    # Scale rational millimetres once, so tangencies stay exact in the edge loop.
    for slot in request.openings:
        axis = slot.normal_axis(request.components)
        p, q, center = (_vector(x, 3) for x in (slot.slot_start_mm, slot.slot_end_mm, slot.center_mm))
        r, s, margin = _vector((slot.face_radius_mm, slot.opening_radius_mm, slot.margin_mm), 3)
        scale = lcm(*(v.denominator for v in (*p, *q, *center, *pitch, r, s, margin)))
        spans = [(i, int(pitch[i]*scale), int((min(p[i], q[i])-center[i])*scale),
                  int((max(p[i], q[i])-center[i])*scale)) for i in range(3) if i != axis]
        yield axis, spans, scale, int((r+s)*scale), int((r+s+margin)*scale)


def _footprints(start, end, openings):
    # Both centreline segments are axis aligned, so the interval distances
    # in the plane attain their minima simultaneously, including mid-stroke.
    for index, (axis, spans, scale, radius, limit) in enumerate(openings):
        if min(start[axis], end[axis]) > 0 or max(start[axis], end[axis]) < 0:
            continue
        squared = 0
        for i, step, low, high in spans:
            a, b = start[i]*step, end[i]*step
            squared += max(0, low-max(a, b), min(a, b)-high)**2
        yield index, squared <= radius**2 or squared < limit**2, (sqrt(Fraction(squared, scale**2))-float(Fraction(radius, scale)))


def _limits(box, pitch):
    coords = _vector(box, 6)
    return tuple((ceil(coords[i*2]/d), floor(coords[i*2+1]/d)) for i, d in enumerate(pitch))


def _obstacles(request, boxes, pitch):
    # Each pair forbids a box of translations. Keep closed and open bounds
    # separately so a thin solid entirely BETWEEN grid points still blocks an edge.
    traced = {(item.moving, item.stationary): item.mode for item in request.trace_contacts}
    contacts, overlaps, obstacles = set(), [], []
    for a in request.moving:
        for b in sorted(boxes.keys()-set(request.moving)):
            spans = [((boxes[b][2*i]-boxes[a][2*i+1])/d, (boxes[b][2*i+1]-boxes[a][2*i])/d)
                     for i, d in enumerate(pitch)]
            if all(lo < 0 < hi for lo, hi in spans):
                overlaps.append((a, b))
            elif all(lo <= 0 <= hi for lo, hi in spans):
                contacts.add((a, b))
            mode = traced.get((a, b))
            obstacles.append((tuple((ceil(lo), floor(hi)) for lo, hi in spans),
                              tuple((floor(lo)+1, ceil(hi)-1) for lo, hi in spans) if mode else None, mode))
    return obstacles, contacts, overlaps


def _edge_clear(start, end, obstacles):
    low = tuple(map(min, start, end))
    high = tuple(map(max, start, end))

    def hit(bounds):
        return all(low[i] <= hi and high[i] >= lo for i, (lo, hi) in enumerate(bounds))

    for closed, interior, mode in obstacles:
        if not hit(closed):
            continue
        # Initial surface contact may only persist or separate. Neither
        # penetration nor re-contact after a separation can be traced.
        if interior is None or hit(interior) or any(not lo <= x <= hi for x, (lo, hi) in zip(start, closed)):
            return False
        if mode == "separate" and all(lo <= x <= hi for x, (lo, hi) in zip(end, closed)):
            return False
    return True


def _terminal_clear(request, boxes, offset):
    fixed = boxes.keys()-set(request.moving)
    # Use a frame attached to the work point, including for stationary openings.
    for space in request.spaces:
        moving = space.owner in request.moving
        d = tuple(-v for v in offset) if moving else offset
        scene = {name: _shift(box, d) if (name in fixed) == moving else box for name, box in boxes.items()}
        if _space(space, scene)["hits"]:
            return False
    return True


def _segments(key, previous, pitch):
    turns = [key[0]]
    while key in previous:
        prior = previous[key]
        if prior[1] != key[1]:
            turns.append(prior[0])
        key = prior
    turns.reverse()
    return [tuple((y-x)*d for x, y, d in zip(a, b, pitch)) for a, b in zip(turns, turns[1:])]


def _search(request: ServiceSearch) -> dict:
    """A* with last direction in the state and a weighted Manhattan lower bound."""
    boxes = validate_boxes(request.components)
    pitch = _vector(request.pitch_mm, 3)
    rates = _vector(request.cost_per_mm, 3)
    bend = Fraction(str(request.turn_cost))
    price = tuple(p*r for p, r in zip(pitch, rates))
    travel, goal = (_limits(b, pitch) for b in (request.travel_mm, request.target_mm))
    obstacles, contacts, overlaps = _obstacles(request, boxes, pitch)
    openings = list(_openings(request, pitch))
    traced = {(item.moving, item.stationary) for item in request.trace_contacts}
    result = dict(ok=True, status="hold", production_release=False, selected=None, trial=None,
                  request_sha256=spec_digest(request.model_dump(mode="json")), basis=request.basis,
                  unconfirmed=request.unconfirmed, initial_contacts=sorted(contacts), initial_overlaps=overlaps,
                  states=0, rejected_endpoints=0)
    if overlaps:
        return dict(result, reason="initial_overlap")
    if traced - contacts:
        return dict(result, reason="contact_mismatch")
    if contacts - traced:
        return dict(result, reason="initial_contact")
    if any(lo > hi for lo, hi in goal):
        return dict(result, reason="target_off_grid")

    def heuristic(pt):
        return sum(max(0, lo-x, x-hi)*p for x, (lo, hi), p in zip(pt, goal, price))

    origin = ((0, 0, 0), None)
    serial = count()
    pending = [(heuristic(origin[0]), heuristic(origin[0]), next(serial), origin)]
    best, previous, rejected = {origin: Fraction(0)}, {}, set()
    # Bound the work for very large assemblies independently of grid size.
    budget = 0
    while pending:
        total, remaining, _, key = heappop(pending)
        spent = best[key]
        if total != spent + remaining:
            continue
        if result["states"] >= request.max_states:
            return dict(result, reason="search_limit")
        result["states"] += 1
        pt, last = key
        if not remaining and pt not in rejected:
            budget += len(boxes)*len(request.spaces)
            if budget > 5_000_000:
                return dict(result, reason="search_limit")
            if _terminal_clear(request, boxes, tuple(x*d for x, d in zip(pt, pitch))):
                steps = _segments(key, previous, pitch)
                if len(steps) > 32 or any(abs(x) > 1_000_000 for step in steps for x in step):
                    return dict(result, reason="route_limit")
                values = [tuple(map(float, step)) for step in steps]
                if any(_vector(v, 3) != step for v, step in zip(values, steps)):
                    return dict(result, reason="precision_limit")
                path = ServicePath(name="ServiceTrial", steps_mm=values, cost=0)
                trial = _trial(request, path, boxes)
                start = (0, 0, 0)
                for row, step in zip(trial["steps"], steps):
                    end = tuple(a+int(x/d) for a, x, d in zip(start, step, pitch))
                    row["opening_gaps_mm"] = {str(i): gap for i, _, gap in _footprints(start, end, openings)}
                    start = end
                trial["cost"] = float(spent)
                result.update(trial=trial, steps_mm=values)
                if trial["geometry_clear"] and not contacts and not request.unconfirmed:
                    result.update(status="review_only", selected=path.name)
                return dict(result, reason="found" if result["selected"] else "conditional")
            rejected.add(pt)
            result["rejected_endpoints"] += 1
        for axis, (lo, hi) in enumerate(travel):
            for sign in (-1, 1):
                if not lo <= pt[axis]+sign <= hi:
                    continue
                dest = pt[:axis] + (pt[axis]+sign,) + pt[axis+1:]
                direction = (axis, sign) if bend else axis
                child = (dest, direction)
                cost = spent + price[axis] + (bend if last is not None and last != direction else 0)
                if child in best and cost >= best[child]:
                    continue
                budget += len(obstacles) + len(openings)
                if budget > 5_000_000:
                    return dict(result, reason="search_limit")
                if not _edge_clear(pt, dest, obstacles):
                    continue
                if any(blocked for _, blocked, _ in _footprints(pt, dest, openings)):
                    continue
                previous[child], best[child] = key, cost
                h = heuristic(dest)
                heappush(pending, (cost+h, h, next(serial), child))
    return dict(result, reason="grid_exhausted")


@screening_only
def search_service_route(request: ServiceSearch, saved: AssemblySpec | None = None) -> dict:
    """Optionally prepare isolated diagnostic poses from a saved, fixed assembly."""
    if saved is None:
        return _search(request)
    if saved.mounting_sites or saved.insert_sites or saved.parameter_links or saved.bom_extras:
        raise ValueError("use an isolated static assembly without linked sites or BOM extras")
    ids = {c.id for c in saved.components}
    if len(ids) != len(saved.components) or ids != request.components.keys():
        raise ValueError("assembly IDs must match all declared envelopes one to one")
    for c in saved.components:
        p = c.place
        if (c.array or not p or p.mode != "fixed" or p.align != "CS_Origin" or p.to != "ASM.CS_Origin"
                or not all(type(v) in (int, float) and isfinite(v) for v in (*p.rotate, *p.offset))):
            raise ValueError("explicit fixed numeric assembly placements required")
    result = _search(request)
    source = spec_digest(saved.model_dump(mode="json"))
    result.update(saved_sha256=source, diagnostic_assemblies=[])
    if not result["trial"]:
        return result
    for index, row in enumerate(result["trial"]["steps"], 1):
        pose = saved.model_copy(deep=True)
        pose.name = f"{saved.name}_Trial{index:02d}"
        pose.part_no = f"{saved.part_no}-T{index:02d}"
        pose.title = f"{saved.title} 撤离试算 {index}"
        pose.properties.update(ReviewStatus="HOLD，姿态复核，禁止投产", RouteBasis=result["request_sha256"],
                               SourceAssembly=source)
        delta = _vector(row["at_mm"], 3)
        for c in pose.components:
            if c.id in request.moving:
                c.place.offset = tuple(float(x+d) for x, d in zip(_vector(c.place.offset, 3), delta))
        result["diagnostic_assemblies"].append(AssemblySpec.model_validate(pose.model_dump()).model_dump(mode="json"))
    return result
