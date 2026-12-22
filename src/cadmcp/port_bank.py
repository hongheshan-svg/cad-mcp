"""Shared roll and coupled fitting choices for repeated pneumatic drives."""
import math
from typing import Annotated

from pydantic import Field, model_validator

from .channel_plate import HoseOutlet
from .drawing_delivery import Digest, Label
from .guide_screw_check import RouteExport
from .ir.common import Strict
from .jaw_pickup import Coordinate, Pose
from .slot_layout import Allowance, Length
from .stepped_joint import _rigid_matrix

Point = tuple[Coordinate, Coordinate, Coordinate]
Turn = Annotated[float, Field(strict=True, ge=-180, le=180)]


class BankPort(Strict):
    occurrence: Label
    port_mm: Point = Field(description="气缸局部坐标系内的气口环面中心，须由实体唯一复核")
    fitting_pose_mm: Pose = Field(description="历史接头到试装基板系的刚体变换")
    turns_deg: list[Turn] = Field(min_length=1, max_length=12, description="绕气口外法线的预装角增量，按偏好排序")


class BankDrive(Strict):
    occurrence: Label
    seat: Label
    pose_mm: Pose = Field(description="历史缸体到试装基板系的刚体变换")
    ports: list[BankPort] = Field(min_length=1, max_length=6)


class BankFit(Strict):
    """Limits for the complete drive relative to its seat, with separate fitting indexing."""
    basis: Label
    split_offset_mm: Coordinate = Field(description="沿气缸轴正向从轴点量到槽底分界面的有符号距离")
    roll_error_deg: float = Field(strict=True, ge=0, le=90, description="缸体绕轴偏转半角上界")
    radial_play_mm: Allowance = Field(description="每缸相对座板在垂直轴线平面内的最大径向偏移")
    registration_mm: Allowance = Field(description="每缸另计的任意方向定位误差上界，含轴向")
    profile_loss_mm: Allowance = Field(description="每对外轮廓的合计净距损失上界")
    interval_budget: int = Field(15, strict=True, ge=1, le=63)


class PortBank(Strict):
    basis: Label
    base_step: Label
    base_sha256: Digest
    bounds_mm: dict[Label, tuple[Point, Point]] = Field(min_length=1, max_length=60)
    cylinder: RouteExport
    body_count: int = Field(strict=True, ge=1, le=24)
    axis_point_mm: Point
    axis_direction: Point = Field(description="气缸局部系内的单位轴向，正角按右手定则")
    fitting: RouteExport
    stem_mm: Length
    angle_error_deg: float = Field(strict=True, ge=0, le=10)
    neighbor_gap_mm: Length
    outlet: HoseOutlet
    drives: list[BankDrive] = Field(min_length=1, max_length=8)
    fit: BankFit | None = None
    export_step: bool = False

    @model_validator(mode="after")
    def validate_scope(self):
        if abs(math.hypot(*self.axis_direction)-1) > 1e-9:
            raise ValueError("require a unit roll axis")
        if self.outlet.tube_od_mm > self.outlet.mouth_mm:
            raise ValueError("tube exceeds outlet mouth")
        ports = [p for d in self.drives for p in d.ports]
        if len(self.bounds_mm)+len(self.drives)*self.body_count+2*len(ports) > 64:
            raise ValueError("limit the trial to 64 solids")
        if sum(len(p.turns_deg) for p in ports) > 48 or math.prod(len(p.turns_deg) for p in ports) > 512:
            raise ValueError("excessive fitting search")
        names = [d.occurrence for d in self.drives]+[p.occurrence for p in ports]
        if len(set(names)) != len(names):
            raise ValueError("duplicate occurrence")
        for d in self.drives:
            _rigid_matrix(d.pose_mm)
            if d.seat not in self.bounds_mm:
                raise ValueError("unknown seat")
            for p in d.ports:
                _rigid_matrix(p.fitting_pose_mm)
                if len({a % 360 for a in p.turns_deg}) != len(p.turns_deg):
                    raise ValueError("duplicate fitting angle")
        return self
