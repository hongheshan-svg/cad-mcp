"""Measure a fitting's actual shoulder at the registered assembly pose."""
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .jaw_pickup import Pose
from .ring_plate import RingFile
from .slot_layout import Allowance, Length, Position
from .stepped_joint import _rigid_matrix


class FixedNeighbor(Strict):
    part: RingFile
    pose: Pose
    angle_deg: float = Field(strict=True, gt=-360, lt=360, description="相对保存姿态，绕 outward 轴右手旋转角度")
    error_mm: Allowance = Field(description="两件相对姿态、位置及几何误差的合计距离上界")

    @model_validator(mode="after")
    def frame(self):
        _rigid_matrix(self.pose)
        return self


class PortSeat(Strict):
    basis: Label
    host: RingFile
    fitting: RingFile
    host_pose: Pose
    fitting_pose: Pose
    center_mm: tuple[Position, Position, Position]
    outward: Literal["+X", "-X", "+Y", "-Y", "+Z", "-Z"]
    nominal_diameter_mm: Length
    neighbors: dict[Label, FixedNeighbor] = Field(default_factory=dict, max_length=8,
        description="选填。固定邻件在指定角度下，查找从退至孔口到保存深度始终干涉的证据。")

    @model_validator(mode="after")
    def frames(self):
        _rigid_matrix(self.host_pose)
        _rigid_matrix(self.fitting_pose)
        return self
