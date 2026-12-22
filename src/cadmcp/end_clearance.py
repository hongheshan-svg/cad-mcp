"""Symmetric end clearance with a preserved middle section."""
import math
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .paired_span import Point
from .ring_plate import RingFile
from .slot_layout import Allowance, Length, Position
from .step_change import SpanResize


class InsetMember(Strict):
    body: Label
    stations_mm: tuple[Position, Position] = Field(description="中段两边用于缩短的等截面切分位置，按轴坐标升序")
    guard_mm: Length = Field(ge=.001)
    low_followers: list[Label] = Field(default_factory=list, max_length=24)
    high_followers: list[Label] = Field(default_factory=list, max_length=24)


class EndClearance(Strict):
    basis: Label
    scene: RingFile
    bounds_mm: dict[Label, tuple[Point, Point]] = Field(min_length=3, max_length=48)
    axis: Literal["X", "Y", "Z"]
    low_stop: Label
    high_stop: Label
    members: list[InsetMember] = Field(min_length=1, max_length=4)
    clearance_mm: Length = Field(ge=.001)
    loss_mm: Allowance
    increment_mm: Length = Field(ge=.001, description="单端内收量步长")
    max_inset_mm: Length = Field(description="单端最大允许内收量")
    export_trial: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def check(self):
        registered = self.bounds_mm.keys()
        selected = [self.low_stop, self.high_stop]
        for m in self.members:
            selected.extend([m.body, *m.low_followers, *m.high_followers])
        if (len(selected) != len(set(selected)) or not set(selected) <= registered
                or len(set(map(str.casefold, registered))) != len(registered)):
            raise ValueError("expected distinct registered bodies")
        if any(a >= b for lo, hi in self.bounds_mm.values() for a, b in zip(lo, hi)):
            raise ValueError("invalid bounds")
        return self


def solve(request, member, boxes):
    """Require a strict net margin at both ends using bounds in the common frame."""
    i = "XYZ".index(request.axis)
    low, high = boxes[member.body]
    for name in (request.low_stop, request.high_stop):
        a, b = boxes[name]
        if any(max(low[j], a[j]) >= min(high[j], b[j]) for j in range(3) if j != i):
            raise ValueError("stop outside transverse projection")
    first = boxes[request.low_stop][1][i]
    last = boxes[request.high_stop][0][i]
    if first >= last or not first < (low[i]+high[i])/2 < last:
        raise ValueError("expected opposite stops bracketing the middle")
    gaps = (low[i]-first, last-high[i])
    demand = request.clearance_mm+request.loss_mm
    deficit = demand+1e-5-min(gaps)
    step = request.increment_mm
    inset = max(0, math.floor(deficit/step)+1)*step
    if inset > request.max_inset_mm+1e-9:
        raise ValueError("required inset exceeds allowed maximum")
    if not inset:
        return [], dict(original_gaps_mm=gaps, inset_mm=0.)
    x, y = member.stations_mm
    edge = member.guard_mm+inset/2
    if x-edge <= low[i] or y+edge >= high[i] or x+edge >= y-edge:
        raise ValueError("need separated, interior constant sections around a preserved band")

    def cut(station, left, right, side):
        return SpanResize(name=side, axis=request.axis, station_mm=station,
                          low_shift_mm=left, high_shift_mm=right, guard_mm=member.guard_mm)

    return [cut(x, inset, 0., "low"), cut(y, 0., -inset, "high")], dict(
        original_gaps_mm=gaps, inset_mm=inset, protected_interval_mm=[x+edge, y-edge])
