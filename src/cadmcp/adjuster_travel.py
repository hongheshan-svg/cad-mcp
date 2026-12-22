"""Axial travel of a captive adjuster with a slotted, tapped slider.

Positive travel moves the slider toward the screw head. Distances inside
the slider run from its entry face toward the tip, in the opposite direction.
"""
from decimal import Decimal
from typing import Annotated

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .selection_order import screening_only
from .slot_layout import Allowance, Length, Position


def _d(value):
    return Decimal(str(value))


class AdjusterSlot(Strict):
    width_mm: Length = Field(description="各平行圆端槽保证的最小宽度")
    center_distance_mm: Length = Field(description="槽两端圆心距下限")
    rod_diameter_mm: Length = Field(description="穿槽锁紧杆的最大外径")
    transverse_offset_mm: Allowance = Field(description="含误差的横向偏心绝对值上界")
    axial_error_mm: Allowance = Field(description="每排相对槽中心的独立轴向位置误差上界")
    gap_mm: Allowance = Field(description="锁紧杆到槽壁要求的单侧余量")


class AdjusterScrew(Strict):
    code: Label
    length_mm: Length = Field(description="头下至实体尖端的名义总长")
    length_error_mm: Allowance = Field(description="头下长度双向偏差绝对值")
    underhead_loss_mm: Allowance = Field(description="自头下量至首个完整外牙，含光杆段，取上限")
    tip_loss_mm: Allowance = Field(description="自尖端量至完整外牙，含倒角和不完整牙，取上限")

    @model_validator(mode="after")
    def check_thread(self):
        if (_d(self.length_mm) - _d(self.length_error_mm)
                <= _d(self.underhead_loss_mm) + _d(self.tip_loss_mm)):
            raise ValueError("最短杆扣除两端损失后须有完整螺纹")
        return self


class AdjusterTravel(Strict):
    basis: Label
    target_mm: tuple[Position, Position] = Field(description="滑块朝钉头为正，要求同一组锁紧孔覆盖整个区间")
    mechanism_mm: tuple[Position, Position] = Field(description="已扣机构限位及外部干涉余量的位移区间")
    seat_to_entry_mm: Length = Field(description="零位头下止推面至滑块螺孔入口的轴向距离")
    head_float_mm: Allowance = Field(description="头部离开头下止推面、远离滑块的最大浮动量")
    stack_error_mm: Allowance = Field(description="座面至孔口距离双向误差上界，不重复计浮动和杆长偏差")
    thread_window_mm: tuple[Allowance, Length] = Field(description="由孔口向内量的连续有效内牙起止深度，扣除缺牙及公差")
    min_engagement_mm: Length = Field(description="工况要求的最小完整啮合长度")
    tip_limit_mm: Length = Field(description="尖端发生首次接触的深度下界，所有候选共用保守端形")
    end_reserve_mm: Allowance = Field(description="尖端距禁入位置的最小轴向余量")
    slot: AdjusterSlot
    layouts: dict[Label, Annotated[list[Position], Field(min_length=1, max_length=32)]] = Field(
        min_length=1, max_length=32, description="每种装法同时使用的固定排心相对零位槽中心的有向偏移，重复列只列一次")
    candidates: list[AdjusterScrew] = Field(min_length=1, max_length=32)
    thread_basis: Label | None = None
    load_basis: Label | None = None

    @model_validator(mode="after")
    def check_ranges(self):
        if self.target_mm[0] >= self.target_mm[1] or self.mechanism_mm[0] >= self.mechanism_mm[1]:
            raise ValueError("目标和机构位移区间均须递增")
        if not self.thread_window_mm[0] < self.thread_window_mm[1] <= self.tip_limit_mm:
            raise ValueError("连续内牙窗须递增且不超过尖端禁入位置")
        if self.stack_error_mm >= self.seat_to_entry_mm:
            raise ValueError("零位座面至入口最小距离须为正")
        if len({s.code for s in self.candidates}) != len(self.candidates):
            raise ValueError("候选螺钉代号重复")
        min_pitch = _d(self.slot.rod_diameter_mm) + 2 * _d(self.slot.axial_error_mm)
        for rows in self.layouts.values():
            ordered = sorted(map(_d, rows))
            if any(b - a < min_pitch for a, b in zip(ordered, ordered[1:])):
                raise ValueError("计入独立位置误差后同槽不同排的锁紧杆不能重叠")
        return self


def _interval(lo, hi):
    return [float(lo), float(hi)] if lo <= hi else None


def _layouts(req):
    slot = req.slot
    radius = (_d(slot.width_mm) - _d(slot.rod_diameter_mm)) / 2 - _d(slot.gap_mm)
    offset = _d(slot.transverse_offset_mm)
    if radius < offset:
        return {name: None for name in req.layouts}, "transverse_clearance"
    reach = (_d(slot.center_distance_mm) / 2 + ((radius - offset) * (radius + offset)).sqrt()
             - _d(slot.axial_error_mm))
    limits = {}
    for name, rows in req.layouts.items():
        lo, hi = _d(max(rows)) - reach, _d(min(rows)) + reach
        limits[name] = (lo, hi) if lo <= hi else None
    return limits, None if any(limits.values()) else "row_spacing_or_error"


def _compare(req, screw, layouts):
    target_lo, target_hi = map(_d, req.target_mm)
    stop_lo, stop_hi = map(_d, req.mechanism_mm)
    start, end = map(_d, req.thread_window_mm)
    need = _d(req.min_engagement_mm)
    near = _d(req.seat_to_entry_mm) - _d(req.stack_error_mm)
    far = _d(req.seat_to_entry_mm) + _d(req.stack_error_mm) + _d(req.head_float_mm)
    length, tol = _d(screw.length_mm), _d(screw.length_error_mm)
    first, last = _d(screw.underhead_loss_mm), _d(screw.tip_loss_mm)
    tip = _d(req.tip_limit_mm) - _d(req.end_reserve_mm)

    # At shift x and zero-position stack g, full male threads occupy
    # [x + first - g, x + L - last - g]. Both intervals must be long
    # enough and each right end must reach the other left end plus need.
    lower = dict(mechanism=stop_lo, tip_thread=far + start + need + last - length + tol)
    upper = dict(mechanism=stop_hi, seat=near, underhead_thread=near + end - need - first,
                 tip_clearance=near + tip - length - tol)
    lo, hi = max(lower.values()), min(upper.values())
    capacities = dict(internal_thread=end - start, external_thread=length - tol - first - last)
    short = [key for key, size in capacities.items() if size < need]
    spans, matching = {}, []
    for name, bounds in layouts.items():
        spans[name] = None
        if short or bounds is None:
            continue
        a, b = max(lo, bounds[0]), min(hi, bounds[1])
        spans[name] = _interval(a, b)
        if a <= target_lo and b >= target_hi:
            matching.append(name)

    # Invert the same constraints at the requested endpoints. A length
    # change cannot repair insufficient female threads or a bad layout.
    min_length = max(first + need, far + start + need - target_lo) + last + tol
    max_length = near + tip - target_hi - tol
    length_only = (capacities["internal_thread"] >= need and stop_lo <= target_lo
                   and target_hi <= min(stop_hi, near, upper["underhead_thread"])
                   and any(v and v[0] <= target_lo and v[1] >= target_hi for v in layouts.values()))
    engagement = max(Decimal(0), min(*capacities.values(), length - tol - last - far + target_lo - start,
                                     end - first + near - target_hi))
    return dict(code=screw.code, length_mm=screw.length_mm, matching_layouts=matching,
                intervals_mm=spans, insufficient_thread=short,
                lower_limits_mm={k: float(v) for k, v in lower.items()},
                upper_limits_mm={k: float(v) for k, v in upper.items()},
                target_length_range_mm=_interval(min_length, max_length) if length_only else None,
                target_min_engagement_mm=float(engagement),
                target_min_end_gap_mm=float(_d(req.tip_limit_mm) - length - tol + near - target_hi))


@screening_only
def plan_adjuster_travel(request: AdjusterTravel) -> dict:
    """Screen the target with one fixed row set throughout, including both float limits."""
    layouts, reason = _layouts(request)
    rows = [_compare(request, screw, layouts) for screw in request.candidates]
    matches = [row["code"] for row in rows if row["matching_layouts"]]
    holds = ["assembly_path_and_retention", "head_clearance_and_thrust", "manual_review"]
    if not request.thread_basis:
        holds.append("thread_compatibility_unverified")
    if not request.load_basis:
        holds.append("required_engagement_unverified")
    if not request.end_reserve_mm:
        holds.append("zero_end_reserve")
    if not matches:
        holds.append(reason or "no_single_layout_covers_target")
    return dict(ok=True, geometry_only=True, status="hold", holds=holds, request=request.model_dump(mode="json"),
                layouts={name: _interval(*v) if v else None for name, v in layouts.items()},
                candidates=rows, matching_codes=matches)
