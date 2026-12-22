"""Bounded edge milling proposal in backing coordinates. Dimensions in mm."""
from math import dist, hypot, sumprod
from decimal import Decimal, ROUND_CEILING

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .slot_layout import Allowance, Length, Position


class NeighborRelief(Strict):
    instance: Label
    basis: Label
    blank_index: int = Field(strict=True, ge=0, le=63)
    side: tuple[Position, Position, Position] = Field(description="基板系中朝向座板的待铣侧外法向")
    entry: tuple[Position, Position, Position] = Field(description="进刀端外法向，进给方向与之相反")
    radius_mm: Length
    increment_mm: Length
    max_depth_mm: Length
    max_reach_mm: Length = Field(description="从进刀端至禁入区的距离，含刀具半径")
    allowance_mm: Allowance = Field(description="另留的单侧加工及配准误差")
    thread_major_mm: Length
    min_thread_wall_mm: Length

    @model_validator(mode="after")
    def check(self):
        if (abs(hypot(*self.side)-1) > 1e-10 or abs(hypot(*self.entry)-1) > 1e-10
                or abs(sumprod(self.side, self.entry)) > 1e-10):
            raise ValueError("expected perpendicular unit side and entry vectors")
        if self.max_depth_mm >= self.radius_mm or self.increment_mm > self.max_depth_mm:
            raise ValueError("bound milling depth below tool radius and cover at least one step")
        return self


def plan_pass(q, mount, stock, seats, target):
    """Project onto the tool frame. Keep a full radius beyond the straight cut."""
    x, y = q.side, q.entry
    axis = [x[i-2]*y[i-1]-x[i-1]*y[i-2] for i in range(3)]
    if min(dist(mount["inward"], a) for a in (axis, [-v for v in axis])) > 1e-8:
        raise ValueError("tool axis must parallel the registered tapped holes")
    if any(q.thread_major_mm < s["pilot_mm"] for s in mount["sites"]):
        raise ValueError("thread envelope cannot be smaller than the pilot")
    low, high = stock
    separation = target+q.allowance_mm
    def rounded(value):
        # Suppress only sub-nanometre coordinate noise at the grid boundary.
        step = Decimal(str(q.increment_mm))
        return float((Decimal(str(round(value, 9)))/step).to_integral_value(rounding=ROUND_CEILING)*step)

    depth = rounded(high[0]-min(box[0][0] for box in seats.values())+separation)
    run = rounded(high[1]-min(box[0][1] for box in seats.values())+separation)
    plane = high[0]-depth
    walls = [plane-sumprod(x, s["tap_entry_mm"])-q.thread_major_mm/2-q.allowance_mm
             for s in mount["sites"]]
    issues = [name for name, failed in (
        ("depth_limit", not 0 < depth <= q.max_depth_mm or plane <= low[0]),
        ("protected_end", run <= 0 or run+q.radius_mm > min(q.max_reach_mm, high[1]-low[1])),
        ("thread_wall", min(walls) < q.min_thread_wall_mm),
    ) if failed]
    return dict(issues=issues, depth_mm=depth, straight_run_mm=run, reach_mm=run+q.radius_mm,
                plane_mm=plane, stop_mm=high[1]-run, tool_axis=axis, thread_walls_mm=walls,
                required_gap_mm=target, trial_gap_mm=separation, affected_seats=list(seats))
