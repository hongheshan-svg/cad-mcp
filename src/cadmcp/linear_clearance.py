"""Single-axis operating sweep with optional relocation of one stationary item."""
from __future__ import annotations

import math
from fractions import Fraction
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from .approach import _pair, validate_boxes
from .drawing_scope import spec_digest

_Name = Annotated[str, Field(pattern=r"\S")]
_Mm = Annotated[float, Field(ge=-1e9, le=1e9)]
_Positive = Annotated[float, Field(gt=0, le=1e9)]
_Box = Annotated[list[_Mm], Field(min_length=6, max_length=6)]


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False, revalidate_instances="always")


class Relocation(_Record):
    """Try grid steps from zero along one specified direction."""
    basis: _Name
    stationary: _Name
    axis: Literal["X", "Y", "Z"]
    direction: Literal["+", "-"]
    step_mm: _Positive
    max_shift_mm: _Positive
    clearance_mm: _Positive


class LinearSweep(_Record):
    basis: _Name
    axis: Literal["X", "Y", "Z"]
    limits_mm: list[_Mm] = Field(min_length=2, max_length=2)
    zero_boxes_mm: dict[_Name, _Box]
    moving: list[_Name] = Field(min_length=1)
    stationary: list[_Name] = Field(min_length=1)
    sampled_mm: list[_Mm] = Field(default_factory=list)
    padding_mm: Annotated[float, Field(ge=0, le=1e9)] = 0.
    relocation: Relocation | None = None


def _mm(x):
    return Fraction(str(x))


def _shift(box, dim, low, high):
    out = list(box)
    out[2*dim] += low
    out[2*dim+1] += high
    return out


def _gap2(a, b, omit=None):
    return sum(max(0, b[i]-a[i+1], a[i]-b[i+1])**2 for i in (0, 2, 4) if i != omit)


def _relocate(spec, swept):
    """Exclude all grid points violating clearance, including fixed neighbours.

    Per pair the forbidden region is an open interval. With rational input,
    all projected gaps on the grid are integer multiples of 1/den. Find the
    largest such gap strictly inside the forbidden radius without rounding a
    square root. Equality with the requested clearance is acceptable.
    """
    target = swept[spec.stationary]
    i = 2*"XYZ".index(spec.axis)
    step = _mm(spec.step_mm)
    limit = _mm(spec.max_shift_mm) // step
    distance2 = _mm(spec.clearance_mm)**2
    sign = 1 if spec.direction == "+" else -1
    exclusions = []
    others = {k: box for k, box in swept.items() if k != spec.stationary}
    for name, box in others.items():
        radius2 = distance2 - _gap2(target, box, omit=i)
        if radius2 <= 0:
            continue
        a, b = box[i]-target[i+1], box[i+1]-target[i]
        if sign < 0:
            a, b = -b, -a
        den = math.lcm(a.denominator, b.denominator, step.denominator)
        gap = Fraction(math.isqrt(math.ceil(radius2*den*den)-1), den)
        first = max(0, math.ceil((a-gap)/step))
        last = min(limit, (b+gap)//step)
        if first <= last:
            exclusions.append((first, last, name))
    choice = 0
    for first, last, _ in sorted(exclusions):
        if first > choice:
            break
        choice = max(choice, last+1)
    report = dict(stationary=spec.stationary, excluded_steps=[
        dict(first=a, last=b, obstacle=name) for a, b, name in sorted(exclusions)], trial=None)
    if choice <= limit:
        dx = sign*choice*step
        moved = _shift(target, i//2, dx, dx)
        gap2, nearest = min((_gap2(moved, box), name) for name, box in others.items())
        if gap2 < distance2:
            raise ValueError("candidate failed independent distance check")
        report["trial"] = dict(steps=choice, shift_mm=float(dx), axis=spec.axis,
                               box_mm=list(map(float, moved)), min_gap_mm=math.sqrt(gap2),
                               nearest=nearest, requires_native_recheck=True)
    return report


def plan_linear_clearance(request: LinearSweep | dict) -> dict:
    """Schedule checks missed by the supplied samples; contact is unresolved."""
    req = LinearSweep.model_validate(request)
    boxes = validate_boxes(req.zero_boxes_mm)
    if req.padding_mm:
        pad = _mm(req.padding_mm)
        boxes = {name: tuple(x+pad if i % 2 else x-pad for i, x in enumerate(box))
                 for name, box in boxes.items()}
    names = req.moving + req.stationary
    if set(names) != boxes.keys() or len(set(names)) != len(names):
        raise ValueError("partition all boxes into distinct moving and stationary instances")
    if req.relocation and req.relocation.stationary not in req.stationary:
        raise ValueError("only a declared stationary item can be relocated")
    low, high = map(_mm, req.limits_mm)
    sampled = set(map(_mm, req.sampled_mm))
    if (low >= high or len(sampled) != len(req.sampled_mm)
            or any(not low <= t <= high for t in sampled)):
        raise ValueError("expected increasing limits and distinct samples within travel")
    axis = "XYZ".index(req.axis)
    i = 2*axis
    offset = [Fraction(0)]*3
    offset[axis] = low-high
    swept = boxes.copy()
    candidates, distances = [], []
    for moving in sorted(req.moving):
        box = boxes[moving]
        end = _shift(box, axis, high, high)
        swept[moving] = _shift(box, axis, low, high)
        for fixed in sorted(req.stationary):
            obstacle = boxes[fixed]
            pair = _pair(end, obstacle, offset, axis)
            if pair["status"] == "proven_separated":
                distances.append((pair["min_gap_mm"], moving, fixed))
                continue
            enter = max(low, obstacle[i]-box[i+1])
            leave = min(high, obstacle[i+1]-box[i])
            # Samples at the boundary alone may miss positive overlap inside.
            seen = sorted(t for t in sampled if enter <= t <= leave)
            interior = any(enter < t < leave for t in seen)
            needed = not seen or (leave > enter and not interior)
            candidate = dict(moving=moving, stationary=fixed, interval_mm=[float(enter), float(leave)],
                             state=pair["sweep_state"], sampled_mm=list(map(float, seen)),
                             check_mm=float((enter+leave)/2) if needed else None)
            candidates.append(candidate)
    nearest = None
    if distances:
        distance, moving, fixed = min(distances)
        nearest = dict(moving=moving, stationary=fixed, min_gap_mm=distance)
    return dict(status="hold", production_release=False, request_sha256=spec_digest(req.model_dump(mode="json")),
                method="axis_aligned_aabb_sweep", total=len(distances)+len(candidates),
                separated=len(distances), nearest_separated=nearest, unresolved=candidates,
                missed_intervals=sum(p["check_mm"] is not None for p in candidates),
                suggested_mm=sorted({p["check_mm"] for p in candidates if p["check_mm"] is not None}),
                relocation=_relocate(req.relocation, swept) if req.relocation else None)
