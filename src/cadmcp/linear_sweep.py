"""One translating group relative to one fixed group, in installed coordinates."""
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .slot_layout import Allowance, Length, Position


class LinearSweep(Strict):
    basis: Label
    moving: list[Label] = Field(min_length=1, max_length=128)
    fixed: list[Label] = Field(min_length=1, max_length=128)
    axis: tuple[Position, Position, Position]
    travel_mm: tuple[Position, Position] = Field(description="以保存姿态为零的两端工作位移，须包含零点")
    overrun_mm: tuple[Allowance, Allowance] = Field(description="负向及正向分别向外增加的行程")
    clearance_mm: Length
    uncertainty_mm: Allowance = Field(description="未计入行程的附加相对位置误差上界")
    resolution_mm: Length = Field(description="阻挡时反算行程范围的目标区间宽度")
    budget: int = Field(default=512, strict=True, ge=1, le=2048)
    omitted: list[Label] = Field(max_length=64)

    @model_validator(mode="after")
    def check(self):
        ids = self.moving+self.fixed
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate or overlapping moving and fixed instances")
        if abs(math.hypot(*self.axis)-1) > 1e-10:
            raise ValueError("sweep axis must be a unit vector")
        lo, hi = self.travel_mm
        if not lo <= 0 <= hi or lo == hi:
            raise ValueError("nonempty stroke must include the installed position")
        return self

    def cover(self, names):
        if set(self.moving+self.fixed) != set(names):
            raise ValueError("assign every installed occurrence to exactly one sweep group")


def sweep_report(q, bodies, check):
    """A certified prefix is continuous from zero. A witness need not be the first hit."""
    q.cover(bodies)
    moving = {k: bodies[k] for k in q.moving}
    fixed = {k: bodies[k] for k in q.fixed}
    required = q.clearance_mm+q.uncertainty_mm
    used = 0

    def segment(start, end):
        nonlocal used
        points = [tuple(t*v for v in q.axis) for t in (start, end)]
        result = check(moving, fixed, points, required, q.budget-used)
        used += result["distance_checks"]
        return result

    def side(target, extra, sign):
        end = target+sign*extra
        full = segment(0., end)
        record = dict(requested_end_mm=target, assessed_end_mm=end, path=full,
                      status=full["status"], confirmed_end_mm=None)
        if full["status"] == "clear":
            record["confirmed_end_mm"] = target
            return record
        if full["status"] != "blocked":
            return record

        def witness_t(test):
            return abs(math.sumprod(test["witness"]["offset_mm"], q.axis))

        high = witness_t(full)
        hit = full["witness"]
        low = 0.
        # If the installed pose itself is blocked, no travel is defensible.
        if high > 0:
            zero = segment(0.,0.)
            if zero["status"] != "clear":
                record["at_origin"] = zero["status"]
                return record
        else:
            record["at_origin"] = "blocked"
            return record
        reason = None
        for _ in range(32):
            if high-low <= q.resolution_mm:
                break
            mid = (low+high)/2
            result = segment(sign*low, sign*mid)
            if result["status"] == "clear":
                low = mid
            elif result["status"] == "blocked":
                high = witness_t(result)
                hit = result["witness"]
            else:
                reason = result.get("reason", "unresolved")
                break
        if high-low > q.resolution_mm and not reason:
            reason = "iteration_limit"
        record.update(clear_through_mm=sign*low, blocked_at_mm=sign*high, bracket_width_mm=high-low,
                      limiting_witness=hit, refinement_issue=reason)
        if low >= extra:
            record["confirmed_end_mm"] = sign*min(abs(target), low-extra)
        return record

    negative = side(q.travel_mm[0], q.overrun_mm[0], -1)
    positive = side(q.travel_mm[1], q.overrun_mm[1], 1)
    states = {negative["status"], positive["status"]}
    status = "blocked" if "blocked" in states else "unresolved" if "unresolved" in states else "clear"
    ends = [negative["confirmed_end_mm"], positive["confirmed_end_mm"]]
    return dict(status=status, request=q.model_dump(mode="json"), required_gap_mm=required,
                negative=negative, positive=positive, cross_pairs=len(moving)*len(fixed),
                confirmed_range_mm=None if None in ends else ends, distance_checks=used,
                scope="declared_cross_group_rigid_translation_only", intra_group_verified=False,
                motion_authorized=False, production_release=False)
