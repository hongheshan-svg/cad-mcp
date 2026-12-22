"""Tolerance budgets for a tangential slide and radial floating register."""
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .jaw_pickup import Coordinate, Length
from .port_order import FixedPart

Point = tuple[Coordinate, Coordinate]
Limits = tuple[Length, Length]


class SlideRegister(Strict):
    basis: Label = Field(description="定位基准、拟用紧固件、工况及未证实的行程和公差")
    guide: FixedPart
    frame: FixedPart
    slide: FixedPart
    block: FixedPart
    pin: FixedPart
    mount_centers_mm: list[Point] = Field(min_length=2, max_length=16, description="原位同轴的安装孔，沉孔开向负Z")
    shank_mm: Length
    head_mm: Length
    mount_error_mm: Length = Field(description="座边、孔位、紧固件、移位及装配误差的单侧总预算")
    min_gap_mm: Length
    grid_mm: Length
    min_support_mm2: float = Field(strict=True, gt=0, le=1e9, allow_inf_nan=False)
    pivot_mm: Point
    radius_mm: Length = Field(description="销轴名义回转半径，零位沿正Y")
    half_angle_deg: float = Field(strict=True, gt=0, le=60, allow_inf_nan=False)
    motion_gap_mm: Length = Field(description="除指定滑动面外的外部净距要求，含运动偏差")
    axial_error_mm: Length
    min_straight_mm: Length
    bore_limits_mm: Limits = Field(description="滑块通孔试算上下界，需另核图样")
    pin_options_mm: dict[Label, Limits] = Field(min_length=1, max_length=24, description="销端直径下界、上界")
    trial_key: Label
    eccentricity_mm: Length
    min_radial_gap_mm: Length
    other_play_mm: Length = Field(description="销孔以外全部折算至 X 的总回差上界，含滑块、丝杆与传动")
    max_reversal_deg: float = Field(strict=True, gt=0, le=10, allow_inf_nan=False)
    include_step: bool = False

    @model_validator(mode="after")
    def check(self):
        if (self.head_mm <= self.shank_mm or self.trial_key not in self.pin_options_mm
                or any(a > b for a, b in (self.bore_limits_mm, *self.pin_options_mm.values()))):
            raise ValueError("expected ordered limits, a larger head and an explicit pin trial")
        if any(math.dist(a, b) < self.head_mm for i, a in enumerate(self.mount_centers_mm)
               for b in self.mount_centers_mm[:i]):
            raise ValueError("duplicate or overlapping mounting sites")
        return self


def mount_window(q, interference, concentric_gap, guard):
    reserve = q.min_gap_mm+q.mount_error_mm+guard
    low, high = max(0., interference+reserve), concentric_gap-reserve
    begin, end = math.ceil(low/q.grid_mm), math.floor(high/q.grid_mm)
    result = dict(required_shift_mm=low, maximum_shift_mm=high, grid_count=max(0, end-begin+1))
    if begin <= end:
        # Equalize the two residual margins before snapping to the installation grid.
        mid = round((interference+concentric_gap)/(2*q.grid_mm))
        shift = min(end, max(begin, mid))*q.grid_mm
        result.update(shift_y_mm=shift, edge_lower_mm=shift-interference-q.mount_error_mm,
                      mount_lower_mm=concentric_gap-shift-q.mount_error_mm)
    return result


def pin_window(q, nominal, guard):
    # For the entire target interval, |dx/dθ| >= R cos(half_angle).
    # Only a bound on reversal inside this interval, not angular accuracy.
    derivative = q.radius_mm*math.cos(math.radians(q.half_angle_deg))
    lo, hi = q.bore_limits_mm
    upper = min(nominal, lo-2*(q.min_radial_gap_mm+q.eccentricity_mm+guard))
    lower = hi+q.other_play_mm-derivative*math.radians(q.max_reversal_deg)
    rows = {}
    for key, (a, b) in q.pin_options_mm.items():
        gap = (lo-b)/2-q.eccentricity_mm
        play = hi-a+q.other_play_mm
        issues = []
        if b > nominal+1e-7:
            issues.append("requires_larger_stock")
        if b > lo-2*(q.min_radial_gap_mm+q.eccentricity_mm+guard):
            issues.append("radial_fit")
        if a < lower:
            issues.append("reversal")
        rows[key] = dict(limits_mm=[a, b], radial_gap_lower_mm=gap, total_play_mm=play,
                         reversal_upper_deg=math.degrees(play/derivative) if gap >= 0 else None, issues=issues)
    return dict(pin_min_mm=lower, pin_max_mm=upper, candidates=rows, derivative_lower_mm_per_rad=derivative)
