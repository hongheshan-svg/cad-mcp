"""Screen lower-carriage withdrawal without enlarging a stationary cover."""
import math
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .jaw_pickup import Coordinate, Length
from .pivot_joint import PivotJoint


class PivotRemoval(Strict):
    joint: PivotJoint
    basis: Label = Field(description="保持上层不动、整体下撤的依据、解锁支承前提和未建模件")
    receivers: dict[Label, Label] = Field(description="各主板沉孔对应的下层攻牙件，取 neighbors 名称")
    pilot_mm: Length
    shank_mm: Length = Field(description="含螺纹的杆部最大直径")
    length_mm: Length = Field(description="头下长度上界")
    head_mm: Length
    head_height_mm: Length
    radial_error_mm: Length = Field(description="孔位及取出偏心合计单侧上界")
    axial_error_mm: Length = Field(description="台阶、板厚和位置误差折算的轴向预算")
    barrel_mm: Length = Field(description="工具上段旋转包络直径上界，含接头")
    extension_mm: Length = Field(description="从沉孔底至工具粗部前缘的最短轴向距离")
    drop_mm: Length = Field(description="下层沿世界负 Z 的试算位移")
    overhead_xy_mm: tuple[Coordinate, Coordinate, Coordinate, Coordinate] = Field(
        description="固定上层含突出物的俯视外包矩形 xmin,ymin,xmax,ymax")
    projection_mm: Length = Field(description="含未建模附件的最大下探，起算于主板顶面，额外连接须单独验脱开")
    travel_mm: dict[Literal['+X', '-X', '+Y', '-Y'], Length] = Field(
        min_length=1, description="下层侧移各方向可用行程上限，非配板运动方向")
    grid_mm: Length
    obstacles_mm: dict[Label, tuple[tuple[Coordinate, Coordinate, Coordinate],
                                   tuple[Coordinate, Coordinate, Coordinate]]] = Field(
        max_length=64, description="不随下层移动的其他外部禁入区，世界坐标最小、最大角点")
    include_step: bool = False

    @model_validator(mode="after")
    def check(self):
        a = self.joint.installation
        if not a or not self.receivers or self.receivers.keys() != a.base_tools.keys():
            raise ValueError("provide one receiver for every base tool")
        if any(k not in a.neighbors for k in self.receivers.values()):
            raise ValueError("unknown threaded receiver")
        if any(t.access != "before_seating" for t in a.base_tools.values()):
            raise ValueError("withdrawal cannot satisfy an in-place requirement")
        if not self.pilot_mm < self.shank_mm < self.head_mm or self.barrel_mm < max(
                t.diameter_mm for t in a.base_tools.values()):
            raise ValueError("inconsistent fastener or tool envelope")
        x, y, u, v = self.overhead_xy_mm
        if x >= u or y >= v:
            raise ValueError("expected increasing upper bounds")
        if any(a >= b for box in self.obstacles_mm.values() for a, b in zip(*box)):
            raise ValueError("expected increasing obstacle bounds")
        return self


def screen_travel(q, occupied, margin):
    """Reserve the entire tool column, independent of the height of the upper assembly."""
    result = {}
    for side, available in q.travel_mm.items():
        i, sign = "XY".index(side[1]), 1 if side[0] == "+" else -1
        far = sign*q.overhead_xy_mm[i+(2 if sign > 0 else 0)]
        trailing = min(sign*site["center_mm"][i] for site in occupied.values())
        minimum = far-trailing+max(q.head_mm, q.barrel_mm)/2+q.radial_error_mm+margin
        travel = max(1, math.floor((minimum+1e-6)/q.grid_mm)+1)*q.grid_mm
        shift = [0., 0., -q.drop_mm]
        shift[i] = sign*travel
        result[side] = dict(offset_mm=shift, travel_mm=travel, limit_mm=available,
                            clearance_lower_mm=travel-minimum+margin, issues=(
                                ["travel_limit"] if travel > available+1e-7 else []))
    return result
