"""Piecewise axial withdrawal through an assembly with independently parked doors."""
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .pivot_context import PivotContext
from .slot_layout import Length, Position


class WithdrawalMove(Strict):
    axis: Literal["X", "Y", "Z"]
    distance_mm: Position

    @model_validator(mode="after")
    def nonzero(self):
        if abs(self.distance_mm) < .001:
            raise ValueError("withdrawal move must be at least 0.001 mm")
        return self


class ParkedRoute(Strict):
    name: Label
    payload: list[Label] = Field(min_length=1, max_length=12, description="引用随载荷移动的全部 keepouts 分块，其他块固定")
    parked_deg: dict[Label, Position] = Field(description="所有门组自保存位起的有符号停门角，按右手定则")
    moves: list[WithdrawalMove] = Field(default_factory=list, max_length=5,
        description="抽出前按序执行的直提或横移动作，世界坐标有符号增量")
    exit_direction: Literal["+X", "-X", "+Y", "-Y", "+Z", "-Z"]
    exit_plane_mm: Position = Field(description="沿抽出轴的世界坐标，位于所有载荷块前方")
    overrun_mm: Length = Field(ge=.001, description="载荷最后一面越过出口的余程")


class PivotWithdrawal(Strict):
    basis: Label
    context: PivotContext
    routes: list[ParkedRoute] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def registration(self):
        groups = {g.name: g.turn_deg for g in self.context.motion.groups}
        if len({r.name.casefold() for r in self.routes}) != len(self.routes):
            raise ValueError("duplicate withdrawal route")
        count = 0
        for route in self.routes:
            if len(set(route.payload)) != len(route.payload) or set(route.payload)-self.context.keepouts.keys():
                raise ValueError("expected distinct registered payload blocks")
            if route.parked_deg.keys() != groups.keys() or any(
                    not min(0., turn) <= route.parked_deg[k] <= max(0., turn) for k, turn in groups.items()):
                raise ValueError("specify one in-range parking angle per group")
            count += (len(route.moves)+1)*len(route.payload)
            # Check the exit plane before loading any STEP solids.
            list(segments(route, {k: self.context.keepouts[k].bounds_mm for k in route.payload}))
        if count > 192:
            raise ValueError("at most 192 swept blocks per request")
        return self


def segments(route, boxes):
    """Yield each exact translated box envelope for an axis-parallel leg."""
    offset = [0., 0., 0.]
    for move in [*route.moves, None]:
        start = offset.copy()
        if move:
            axis = "XYZ".index(move.axis)
            offset[axis] += move.distance_mm
        else:
            axis = "XYZ".index(route.exit_direction[1])
            sign = 1 if route.exit_direction[0] == "+" else -1
            limits = [sign*(p[axis]+start[axis]) for box in boxes.values() for p in box]
            exit_at = sign*route.exit_plane_mm
            if max(limits) > exit_at+1e-6:
                raise ValueError("exit plane must be ahead of the complete payload before withdrawal")
            offset[axis] += sign*(exit_at-min(limits)+route.overrun_mm)
        swept = {}
        for key, (lo, hi) in boxes.items():
            swept[key] = ([x+min(a, b) for x, a, b in zip(lo, start, offset)],
                          [x+max(a, b) for x, a, b in zip(hi, start, offset)])
        yield dict(axis="XYZ"[axis], start_mm=start, end_mm=offset.copy(), swept_mm=swept)
