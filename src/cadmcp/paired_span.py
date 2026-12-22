"""Redistribute the inner ends of two adjacent parts within a fixed outer span."""
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .ring_plate import RingFile
from .slot_layout import Length, Position
from .step_change import MaterialEdit, SpanResize

Point = tuple[Position, Position, Position]


class SpanEnd(Strict):
    body: Label
    station_mm: Position
    guard_mm: Length = Field(ge=.001)
    following: list[Label] = Field(default_factory=list, max_length=32,
        description="随本件内端移动的独立实体，须有装配依据")
    reliefs: list[MaterialEdit] = Field(default_factory=list, max_length=8,
        description="平衡后装配坐标系内单独试算的去料，不改变外框")


class PairedSpan(Strict):
    basis: Label
    scene: RingFile
    bounds_mm: dict[Label, tuple[Point, Point]] = Field(min_length=2, max_length=48)
    axis: Literal["X", "Y", "Z"]
    low: SpanEnd
    high: SpanEnd
    low_length_mm: Length
    separation_mm: Length = Field(ge=.001)
    center_followers: list[Label] = Field(default_factory=list, max_length=32,
        description="随两件内端间隙中点平移的实体，其余未列名实体保持原位")
    review_distance_mm: Length = Field(default=1., ge=.001,
        description="近距离报告范围，不代表允许间隙")
    export_trial: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def groups(self):
        moves = [self.low.body, self.high.body, *self.low.following, *self.high.following,
                 *self.center_followers]
        keys = self.bounds_mm.keys()
        if (len({k.casefold() for k in keys}) != len(keys) or len(set(moves)) != len(moves)
                or not set(moves) <= keys):
            raise ValueError("use distinct registered bodies in each movement group")
        if any(a >= b for lo, hi in self.bounds_mm.values() for a, b in zip(lo, hi)):
            raise ValueError("invalid body bounds")
        edits = [*self.low.reliefs, *self.high.reliefs]
        if any(e.operation != "remove" for e in edits) or len({e.name.casefold() for e in edits}) != len(edits):
            raise ValueError("expected distinct named relief cuts")
        return self


def partition(request, boxes):
    """Hold both outside planes. Dimension the low side and solve the remaining length."""
    axis = "XYZ".index(request.axis)
    first, last = request.low, request.high
    a, b = (p[axis] for p in boxes[first.body])
    c, d = (p[axis] for p in boxes[last.body])
    if c < b-1e-5:
        raise ValueError("overlapping or reversed starting spans")
    for i in range(3):
        if i != axis and max(boxes[o.body][0][i] for o in (first, last)) >= min(
                boxes[o.body][1][i] for o in (first, last)):
            raise ValueError("parts must overlap in the transverse projection")
    end = a + request.low_length_mm
    start = end + request.separation_mm
    if start >= d:
        raise ValueError("no space for the other member")
    left, right = end-b, start-c
    if min(abs(left), abs(right)) < .001:
        raise ValueError("both inner ends must move by at least 0.001 mm")

    def change(member, low_shift, high_shift):
        return SpanResize(name=member.body, axis=request.axis, station_mm=member.station_mm,
                          guard_mm=member.guard_mm, low_shift_mm=low_shift, high_shift_mm=high_shift)

    return (change(first, 0., left), change(last, right, 0.),
            dict(outer_limits_mm=[a, d], original_lengths_mm=[b-a, d-c],
                 original_separation_mm=c-b, trial_lengths_mm=[end-a, d-start],
                 inner_limits_mm=[end, start], single_change_separation_mm=c-end,
                 separation_mm=start-end, center_shift_mm=(left+right)/2))
