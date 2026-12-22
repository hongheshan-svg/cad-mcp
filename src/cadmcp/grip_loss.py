"""Time coverage of independent closing-force evidence after a supply failure."""
from typing import Annotated, Literal

from pydantic import Field, StrictInt, model_validator

from .drawing_delivery import Label
from .ir.common import Strict

Time = Annotated[StrictInt, Field(ge=0, le=10**9)]
Nonnegative = Annotated[float, Field(strict=True, ge=0, le=1e9, allow_inf_nan=False)]


class LossCase(Strict):
    basis: Label = Field(description="故障、全程接触与摩擦条件、制停和独立承托时间上界的依据")
    stopped_ms: Time = Field(description="从故障起至工件完全静止，含检测、响应和制动")
    supported_ms: Time = Field(description="从同一故障起至独立承托完成。制停后须静止，无二次搬运")
    vertical_accel_mm_s2: Nonnegative
    horizontal_accel_mm_s2: Nonnegative
    friction_min: float = Field(strict=True, gt=0, le=5, allow_inf_nan=False)

    @model_validator(mode="after")
    def ordered(self):
        if not 0 < self.stopped_ms < self.supported_ms:
            raise ValueError("require a positive stop time followed by independent support")
        return self

    def phase_duty(self, duty, *, stopping):
        # A supply failure can occur in motion. Do not inherit normal
        # equalisation or assume the brake is already applied at t=0.
        return duty.model_copy(update=dict(
            friction_min=min(self.friction_min, duty.friction_min), share_max=1.,
            vertical_accel_mm_s2=max(self.vertical_accel_mm_s2, duty.vertical_accel_mm_s2) if stopping else 0.,
            horizontal_accel_mm_s2=max(self.horizontal_accel_mm_s2, duty.horizontal_accel_mm_s2) if stopping else 0.))


class ForcePeriod(Strict):
    until_ms: Time = Field(description="自故障起的区间终点。首段始于零，其后紧接前段终点，须覆盖交界瞬间")
    low_N: Nonnegative
    high_N: Nonnegative

    @model_validator(mode="after")
    def ordered(self):
        if self.low_N > self.high_N:
            raise ValueError("reversed residual preload bounds")
        return self


class Retention(Strict):
    mechanism: Label = Field(description="故障后实际维持闭合力的装置及状态")
    basis: Label = Field(description="实装行程及全工况下每指预紧力上下界依据，含切换、泄漏及衰减")
    evidence: Literal["bounded", "trial", "nominal"]
    projection_limit_mm: float = Field(strict=True, gt=0, le=1e9, allow_inf_nan=False)
    periods: list[ForcePeriod] = Field(min_length=1, max_length=64,
                                       description="全时段各单指预紧力界限，未加水平偏载。不能填两指合力或瞬时采样值")

    @model_validator(mode="after")
    def ordered(self):
        start = 0
        for period in self.periods:
            if period.until_ms <= start:
                raise ValueError("force periods must advance strictly from zero")
            start = period.until_ms
        return self

    def split(self, case):
        start = 0
        for period in self.periods:
            end = min(period.until_ms, case.supported_ms)
            if start < case.stopped_ms:
                yield "stopping", start, min(end, case.stopped_ms), period
            if end > case.stopped_ms:
                yield "holding", max(start, case.stopped_ms), end, period
            if end == case.supported_ms:
                break
            start = end
