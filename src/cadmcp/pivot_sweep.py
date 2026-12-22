"""Independent angular travel of rigid groups about parallel, registered axes."""
import math
from itertools import product
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .paired_span import Point
from .ring_plate import RingFile
from .slot_layout import Allowance, Length


class SwingGroup(Strict):
    name: Label
    members: list[Label] = Field(min_length=1, max_length=48)
    pivot_mm: Point = Field(description="转轴上任一点，装配坐标 mm")
    turn_deg: float = Field(strict=True, ge=-180., le=180., description="从保存位起按右手定则转过的角度")


class PivotSweep(Strict):
    basis: Label
    scene: RingFile
    bounds_mm: dict[Label, tuple[Point, Point]] = Field(min_length=2, max_length=48)
    axis: Literal["X", "Y", "Z"]
    groups: list[SwingGroup] = Field(min_length=1, max_length=8)
    clearance_mm: Length = Field(ge=.001)
    loss_mm: Allowance
    inspect_seats: bool = Field(default=False, strict=True,
                                description="复核零位贴合面积及开启分离趋势，不豁免接触")
    pair_budget: int = Field(default=65, ge=5, le=513, strict=True,
                             description="每对实体允许的精确测姿次数。整次请求至多 3200 次")

    @model_validator(mode="after")
    def registration(self):
        names = self.bounds_mm.keys()
        members = [k for g in self.groups for k in g.members]
        if (len(set(map(str.casefold, names))) != len(names) or len(set(members)) != len(members)
                or not set(members) <= names or len({g.name.casefold() for g in self.groups}) != len(self.groups)
                or (len(self.groups) == 1 and len(members) == len(names))):
            raise ValueError("expected distinct registered members and relative motion")
        if any(a >= b for lo, hi in self.bounds_mm.values() for a, b in zip(lo, hi)):
            raise ValueError("invalid body bounds")
        if any(not math.isfinite(g.turn_deg) or abs(g.turn_deg) < .001 for g in self.groups):
            raise ValueError("turn must be at least 0.001 degree")
        return self


def transform(axis, pivot, deg):
    """Rigid transform about the given line in world coordinates (right handed)."""
    u, v = (axis+1) % 3, (axis+2) % 3
    c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
    matrix = [[float(i == j) for j in range(4)] for i in range(3)]
    matrix[u][u], matrix[u][v] = c, -s
    matrix[v][u], matrix[v][v] = s, c
    matrix[u][3] = pivot[u]*(1-c)+pivot[v]*s
    matrix[v][3] = pivot[v]*(1-c)-pivot[u]*s
    return matrix


def swept_box(box, axis, pivot, interval):
    """Exact coordinate extrema of the rotating box including interior cardinal angles."""
    u, v = (axis+1) % 3, (axis+2) % 3
    low, high = sorted(map(math.radians, interval))
    lo, hi = map(list, box)
    lo[u] = lo[v] = math.inf
    hi[u] = hi[v] = -math.inf
    reach = 0.
    for x, y in product((point[u] for point in box), (point[v] for point in box)):
        x, y = x-pivot[u], y-pivot[v]
        r, t = math.hypot(x, y), math.atan2(y, x)
        reach = max(r, reach)
        quarter = math.pi/2
        a, b = t+low, t+high
        turns = range(math.ceil(a/quarter), math.floor(b/quarter)+1)
        for theta in [a, b, *(k*quarter for k in turns)]:
            for i, value in ((u, math.cos(theta)), (v, math.sin(theta))):
                p = pivot[i]+r*value
                lo[i], hi[i] = min(lo[i], p), max(hi[i], p)
    return (lo, hi), reach
