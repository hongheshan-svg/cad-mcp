"""Continuous planar fit of a four-flat round head in a rounded square pocket."""
import math
from fractions import Fraction

from pydantic import ConfigDict, Field, TypeAdapter, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .slot_layout import Allowance, Length


class FloatingHead(Strict):
    """Effective worst-case diameters and widths about a shared nominal axis."""

    model_config = ConfigDict(revalidate_instances="always", allow_inf_nan=False)
    basis: Label
    stem_max_mm: Length = Field(description="杆身最大有效直径")
    bore_min_mm: Length = Field(description="通孔最小有效直径")
    head_od_max_mm: Length = Field(description="削边前圆头最大有效直径")
    flats_max_mm: Length = Field(description="两对平行面共用的最大有效对边宽度")
    pocket_min_mm: Length = Field(description="圆角方槽最小有效边长")
    corner_r_max_mm: Allowance = Field(description="方槽最大内角半径")
    rotation_deg: float = Field(strict=True, ge=0, le=180, description="从对正位置向两侧连续转动的角度上界")

    @model_validator(mode="after")
    def check_profile(self):
        if not self.stem_max_mm < self.flats_max_mm < self.head_od_max_mm:
            raise ValueError("要求杆径小于对边宽，且对边宽小于削边前圆径")
        if self.corner_r_max_mm * 2 > self.pocket_min_mm:
            raise ValueError("角半径不能超过方槽半边长")
        return self


def _q(number):
    return Fraction(str(number))


def _head_clearance(head, degrees):
    """Lower bound on the exact support gap, for every angle and direction.

    In one octant the pocket is a square of half-side a expanded by radius r.
    The critical head point is the flat endpoint rotated toward the nearest
    side normal, until it reaches that normal. Other circular-arc points have
    the same radius and are closer to the square. Flat segments follow by
    convexity. Past the alignment angle the swept envelope is a disk.
    """
    half = _q(head.pocket_min_mm) / 2
    r = _q(head.corner_r_max_mm)
    a = half - r
    b = _q(head.flats_max_mm) / 2
    radius = _q(head.head_od_max_mm) / 2
    # Independent upper bounds can produce a bounding square with no arc.
    c2 = min(b * b, radius * radius - b * b)
    if degrees == 0 and c2 <= a * a:
        return half - b
    if a == 0 and c2 < b * b:
        return half - radius
    c = float(b) * math.sqrt(float(c2 / (b * b)))
    angle = min(math.radians(degrees), math.atan2(c, float(b)))
    co, si = math.cos(angle), math.sin(angle)
    u = float(b) * co + c * si
    v = c * co - float(b) * si
    gap = (float(half) - u if v <= float(a)
           else float(r) - math.hypot(u - float(a), v - float(a)))
    # Keep the exact enclosing-disk bound, round uncertain trig results inward.
    guard = 128 * math.ulp(max(head.head_od_max_mm, head.pocket_min_mm))
    return max(half - radius, _q(gap - guard))


def evaluate(head: FloatingHead, travel_mm: float) -> dict:
    """Screen a closed disk of offsets and a symmetric rotation interval."""
    head = FloatingHead.model_validate(head)
    travel = _q(TypeAdapter(Allowance).validate_python(travel_mm))
    stem = (_q(head.bore_min_mm) - _q(head.stem_max_mm)) / 2
    limit = _head_clearance(head, head.rotation_deg)
    issues = []
    if travel > stem:
        issues.append("偏移圆盘超出杆身与通孔径向余量")
    if travel > limit:
        issues.append("不能证明整个偏移圆盘和转角范围内削边圆头均在圆角方槽内")

    angle_limit = None
    if min(stem, _head_clearance(head, 0)) >= travel:
        # Fourfold symmetry covers every orientation by 45 degrees.
        if _head_clearance(head, 45) >= travel:
            angle_limit = 180.0
        else:
            lo, hi = 0.0, 45.0
            for _ in range(48):
                mid = (lo + hi) / 2
                if _head_clearance(head, mid) >= travel:
                    lo = mid
                else:
                    hi = mid
            angle_limit = lo

    return dict(
        passed=not issues, issues=issues, travel_mm=float(travel),
        radial_limit_mm=float(min(stem, limit)), rotation_limit_deg=angle_limit,
        stem_limit_mm=float(stem), head_limit_mm=float(limit),
        pending=["轴向贴合、垫片及锁紧件间隙", "有效尺寸依据、同轴误差和倾斜",
                 "边界贴触、摩擦、载荷及实际复位能力"],
    )
