"""Nominal external sweep of parallel drives in an existing installed STEP."""
from typing import Literal

from pydantic import Field, model_validator

from .cylinder_tools import RetractedCylinder
from .drawing_delivery import Digest, Label
from .ir.common import Strict
from .jaw_pickup import Pose
from .port_bank import Point
from .slot_layout import Allowance, Length
from .stepped_joint import _rigid_matrix


class BankAxis(Strict):
    occurrence: Label
    pose_mm: Pose = Field(description="识别行程用的缩回气缸到试装系的变换，取定向后的姿态")
    followers: list[Label] = Field(default_factory=list, max_length=24, description="与杆端刚性随动的试装体名称，另核连接和反向间隙")
    reference_mm: Allowance = Field(description="随动件在输入 STEP 中的位置对应的杆伸出量。缸体源文件必须在缩回位")
    work_mm: Length = Field(description="从该参考位沿伸出方向的工作行程，另查两端剩余行程")
    retract_reserve_mm: Allowance | None = Field(None, description="缩回侧单独要求的最小余量")
    extend_reserve_mm: Allowance | None = Field(None, description="伸出侧单独要求的最小余量")


class SeatingHoles(Strict):
    count: int = Field(strict=True, ge=1, le=64)
    member_diameter_mm: Length
    support_diameter_mm: Length
    max_offset_mm: Allowance


class StopSeating(Strict):
    basis: Label
    member: Label
    support: Label
    toward: Literal["+X", "-X", "+Y", "-Y", "+Z", "-Z"]
    max_shift_mm: Length
    min_area_mm2: Length
    holes: SeatingHoles | None = None


class BankStroke(Strict):
    basis: Label
    step: Label
    sha256: Digest
    bounds_mm: dict[Label, tuple[Point, Point]] = Field(min_length=4, max_length=64)
    cylinder: RetractedCylinder
    drives: list[BankAxis] = Field(min_length=1, max_length=8)
    gap_mm: Length
    loss_mm: Allowance = Field(description="每对零件合计的间隙损失上限，包含未单独建模的位姿和尺寸误差")
    sample_limit: int = Field(2048, ge=3, le=8192, strict=True)
    seating: StopSeating | None = None
    export_step: bool = False

    @model_validator(mode="after")
    def check(self):
        if len({d.occurrence for d in self.drives}) != len(self.drives):
            raise ValueError("each drive needs a distinct occurrence")
        followers = [k for d in self.drives for k in d.followers]
        if len(followers) != len(set(followers)) or not set(followers) <= self.bounds_mm.keys():
            raise ValueError("require distinct registered followers")
        if any(lo >= hi for a, b in self.bounds_mm.values() for lo, hi in zip(a, b)):
            raise ValueError("inverted bounds")
        for d in self.drives:
            _rigid_matrix(d.pose_mm)
            if d.reference_mm+d.work_mm > self.cylinder.stroke_mm+1e-8:
                raise ValueError("working range exceeds available stroke")
        if self.seating:
            pair = {self.seating.member, self.seating.support}
            if len(pair) != 2 or not pair <= self.bounds_mm.keys()-set(followers):
                raise ValueError("require two distinct registered fixed members")
        return self
