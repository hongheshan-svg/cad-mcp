"""Piston travel and wall overlap for an open fork with opposing shoulders."""
from typing import Literal

from pydantic import Field, model_validator

from .channel_plate import BackingNeighbor
from .cylinder_tools import RetractedCylinder
from .drawing_delivery import Digest, Label
from .guide_screw_check import RouteExport
from .ir.common import Strict
from .jaw_pickup import Pose
from .rod_coupling import CouplingCase, Metric, coupling_windows
from .slot_layout import Allowance, Length, Position
from .standards import ext_thread
from .stepped_joint import _rigid_matrix
from .twin_guide import TwinRefit


class StopMount(Strict):
    step: Label
    sha256: Digest
    backing_from_part_mm: Pose
    advance_mm: Position = Field(description="仅止挡螺栓朝移动板的试调量，正值减小间隙，锁母不动")

    @model_validator(mode="after")
    def check(self):
        _rigid_matrix(self.backing_from_part_mm)
        return self


class RailProfileWindow(Strict):
    basis: Label = Field(description="滑块相对轨条横截面内的平移试算范围依据，不包含转角")
    lateral_mm: float = Field(strict=True, gt=1e-5, le=10000, allow_inf_nan=False,
                              description="沿叉口方向的双向平移上限")
    vertical_mm: float = Field(strict=True, gt=1e-5, le=10000, allow_inf_nan=False,
                               description="沿伸出方向与叉口方向叉积的双向平移上限")


class ShoulderDesign(Strict):
    source_part: dict = Field(description="与原板 STEP 对应的完整 PartSpec。须含已确认的孔与螺纹规格")
    travel_axis: Literal["+x", "-x", "+y", "-y"] = Field(description="在原零件草图内沿伸出方向的有符号坐标轴，板顶面朝驱动系 +Y")
    name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
    part_no: Label
    title: Label
    scale: Length


class ShoulderTrial(Strict):
    basis: Label = Field(description="滑块侧靠面、参考肩高、毛坯与避让依据。仅试算一体新制板")
    height_mm: Length = Field(description="从滑块安装面量起的总肩高，含原槽深")
    pad_length_mm: Length = Field(description="沿行程以每只滑块外形中点对称留料的长度")
    pad_width_mm: Length = Field(description="从原接触侧壁向槽外留料的宽度")
    clearance_mm: Length = Field(description="新增材料到原导轨和止挡组要求的净距")
    min_bore_gap_mm: Allowance = Field(0, description="新增材料到既有完整圆柱孔段的净距下限。即使填零也不允许相切")
    design: ShoulderDesign | None = None
    export_step: bool = False


class ForkGuide(Strict):
    basis: Label = Field(description="刚性随动组、顶层装配实位、导轨预留、止挡误差和压缩依据")
    rail: RouteExport
    block: RouteExport
    stop: RouteExport
    stop_body_count: int = Field(strict=True, ge=1, le=8)
    stop_mount: StopMount | None = None
    shoulder_trial: ShoulderTrial | None = None
    twin_refit: TwinRefit | None = Field(None, description="按原基板、支承座和止挡位置试算双滑块替代导轨及两片式转接件")
    profile_check: RailProfileWindow | None = Field(
        None, description="对零点重叠的滑块复核截面、轨孔引起的体积变化和横截面内调位能否消除冲突")
    backing_from_rail_mm: Pose
    backing_from_blocks_mm: list[Pose] = Field(min_length=1, max_length=8)
    backing_from_stop_mm: Pose
    step: Label = Field(description="与叉件和全部滑块刚性随动的基板单实体 STEP，使用基板坐标系")
    sha256: Digest
    toward: Literal["retract", "extend"]
    guide_reserve_mm: Allowance
    guide_error_mm: Allowance
    stop_error_mm: Allowance = Field(description="止挡位置双向误差上界")
    overrun_mm: Allowance = Field(description="首次接触后最大附加位移，含缓冲压缩和结构变形")
    operating_clearance_mm: Allowance = Field(description="工作目标与最早接触位置间的最小保留距离")

    @model_validator(mode="after")
    def check(self):
        for pose in [self.backing_from_rail_mm, self.backing_from_stop_mm, *self.backing_from_blocks_mm]:
            _rigid_matrix(pose)
        if len({f.native_sha256 for f in (self.rail, self.block, self.stop)}) != 3:
            raise ValueError("guide, block and stop require distinct sources")
        if self.stop_mount and self.stop_body_count != 2:
            raise ValueError("stop adjustment requires a separate bolt and nut")
        if self.twin_refit and len(self.backing_from_blocks_mm) != 2:
            raise ValueError("twin refit requires two installed blocks")
        return self


class ForkDriveSetup(Strict):
    basis: Label = Field(description="位姿、接头实体来源、外牙和行程依据，拟合或试验值须注明")
    fork: BackingNeighbor
    cylinder: RetractedCylinder
    backing_from_cylinder_mm: Pose
    joint_step: Label = Field(description="基板坐标系内已定位的单实体接头 STEP，可为标明的试验体")
    joint_sha256: Digest
    tip_sample_mm: Length
    external_length_mm: Length
    rod_thread: Metric
    joint_thread: Metric | None = None
    nut_thread: Metric | None = None
    retract_reserve_mm: Allowance
    extend_reserve_mm: Allowance
    drive_error_mm: Allowance = Field(description="气缸、端位及叉肩换向的合计单侧轴向误差，不含伸入量误差")
    cases: dict[Label, CouplingCase] = Field(min_length=1, max_length=24)
    try_midpoint: bool = Field(False, description="仅在共同伸入范围有宽度时复量中点，保持接头与锁母贴合")
    guide: ForkGuide | None = None

    @model_validator(mode="after")
    def check(self):
        _rigid_matrix(self.backing_from_cylinder_mm)
        if not self.fork.fork_joint or not self.fork.fork_joint.shoulders:
            raise ValueError("fork drive requires both shoulders")
        if self.external_length_mm > self.tip_sample_mm:
            raise ValueError("sample the entire specified external thread")
        for size in (self.rod_thread, self.joint_thread, self.nut_thread):
            if size:
                d, pitch, *_ = ext_thread(size)
                if not 0 < pitch < d/2:
                    raise ValueError("invalid thread pitch")
        return self


class ForkDrive(ForkDriveSetup):
    travel_mm: tuple[Position, Position] = Field(description="以当前叉件为零，沿缸伸出方向为正的两端目标位移")

    @model_validator(mode="after")
    def ordered(self):
        lo, hi = self.travel_mm
        if not lo <= 0 <= hi or lo == hi:
            raise ValueError("ordered travel must include the reference fork position")
        return self


def drive_budget(q, geometry, tip_to_entry, direction, span):
    """Measure travel from the fork datum. Reverse direction takes up the opposite gap."""
    j = q.fork.fork_joint
    low = span[0]-j.window_mm[0]
    high = j.window_mm[1]-span[1]
    if direction not in (-1, 1) or min(low, high) <= j.axial_loss_mm:
        raise ValueError("need an oriented, free fork window")
    rear, front = (high, low) if direction == 1 else (low, high)
    seating = tip_to_entry+geometry["projection_mm"]
    extensions = [seating+q.travel_mm[0]-rear, seating+q.travel_mm[1]+front]
    stroke = q.cylinder.stroke_mm
    cases, common = coupling_windows(q.cases, q, stroke, geometry, extensions)
    for name, row in cases.items():
        error = q.drive_error_mm+q.cases[name].projection_error_mm
        start = q.retract_reserve_mm+error
        end = stroke-q.extend_reserve_mm-error
        row["remaining_mm"] = [extensions[0]-start, end-extensions[1]]
        a, b = start-seating+rear, end-seating-front
        row["available_fork_travel_mm"] = [a, b] if a <= b else None
    return dict(tip_to_entry_mm=tip_to_entry, seating_extension_mm=seating,
                reversal_gaps_mm=[rear, front], lost_motion_mm=rear+front,
                requested_fork_travel_mm=list(q.travel_mm), required_extensions_mm=extensions,
                stroke_mm=stroke, cases=cases, shared_projection=common)
