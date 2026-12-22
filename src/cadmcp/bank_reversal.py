"""Transfer from a retracted rod through a double-shoulder joint into a captive fork."""
import math

from pydantic import Field, model_validator

from .bank_pickup import BankPickup
from .bank_stroke import BankAxis, StopSeating
from .cylinder_tools import RetractedCylinder
from .drawing_delivery import Digest, Label
from .fork_drive import ForkDriveSetup
from .guide_screw_check import RouteExport
from .ir.common import Strict
from .jaw_pickup import Pose
from .port_bank import Point
from .rod_coupling import Metric
from .slot_layout import Allowance, Length
from .stepped_joint import _rigid_matrix


class ReversingAxis(BankAxis):
    work_mm: Length | None = Field(None, description="指定工作位移，或省略并由 pickup 静态配准反算。两者同时提供则复核差异")
    followers: list[Label] = Field(default_factory=list, max_length=24,
                                   description="与取料座一起平移的实体，包含取料座。杆端与该组之间允许挡肩空程")
    fork: Label
    joint_pose_mm: Pose
    through_axis: Point = Field(description="取料座贯通槽方向，装配系内垂直于气缸伸出方向的单位矢量")


class FloorRelief(Strict):
    basis: Label
    cutter_radius_mm: Length
    increment_mm: Length
    max_depth_mm: Length
    min_floor_web_mm: Length = Field(description="新矩形槽底之后沿驱动轴向要求连续保留的最小材料厚度")


class GuidePlacement(Strict):
    occurrence: Label
    backing: Label
    rail_pose_mm: Pose
    block_pose_mm: Pose = Field(description="与取料座同一参考位下的滑块装配位姿")


class BankGuides(Strict):
    basis: Label
    rail: RouteExport
    block: RouteExport
    mounts: list[GuidePlacement] = Field(min_length=1, max_length=8)
    end_reserve_mm: Length = Field(description="轨条两端各自要求的几何余量，含位置误差及止挡所需空间")
    max_offset_mm: Allowance
    rail_count: int = Field(ge=2, le=64, strict=True)
    rail_counterbore_mm: Length
    rail_clearance_mm: Length
    backing_pilot_mm: Length
    block_bore_mm: Length
    fork_clearance_mm: Length

    @model_validator(mode="after")
    def distinct(self):
        if self.rail.sha256 == self.block.sha256 or self.rail.native_sha256 == self.block.native_sha256:
            raise ValueError("rail and block require distinct sources")
        if not self.rail_counterbore_mm > self.rail_clearance_mm > self.backing_pilot_mm:
            raise ValueError("inconsistent counterbore and pilot diameters")
        if self.fork_clearance_mm <= self.block_bore_mm:
            raise ValueError("fork clearance must exceed block bore")
        for d in self.mounts:
            _rigid_matrix(d.rail_pose_mm)
            _rigid_matrix(d.block_pose_mm)
        return self


class DamperPlacement(Strict):
    occurrence: Label
    seat: Label
    stop: Label
    damper_pose_mm: Pose = Field(description="三实体缓冲器在取料座参考位置的装配姿态，本地 +Y 指向自由头")
    collar_pose_mm: Pose


class BankDampers(Strict):
    basis: Label
    damper: RouteExport
    collar: RouteExport
    mounts: list[DamperPlacement] = Field(min_length=1, max_length=8)
    compression_mm: tuple[Length, Length] = Field(description="试算允许压缩区间，不从型号或简模推断额定值")
    min_collar_gap_mm: Length
    error_mm: Allowance
    max_nut_shift_mm: Allowance

    @model_validator(mode="after")
    def distinct(self):
        if self.damper.sha256 == self.collar.sha256 or self.damper.native_sha256 == self.collar.native_sha256:
            raise ValueError("damper and collar require distinct sources")
        if self.compression_mm[0] > self.compression_mm[1]:
            raise ValueError("reversed compression limits")
        for d in self.mounts:
            _rigid_matrix(d.damper_pose_mm)
            _rigid_matrix(d.collar_pose_mm)
        return self


class CoupledTravel(Strict):
    gap_mm: Length
    loss_mm: Allowance = Field(description="外部零件对的净距损失上限，不含已建模的挡肩空程")
    sample_limit: int = Field(2048, ge=3, le=8192, strict=True)
    seating: StopSeating | None = None
    guides: BankGuides | None = None
    dampers: BankDampers | None = None


class RailHoleFit(Strict):
    basis: Label
    support: Label = Field(description="试装内固定支承座，轨条局部 +Z 沿伸出，底面沿 -Y")
    hole_count: int = Field(ge=2, le=64, strict=True)
    pilot_mm: Length
    shank_mm: Length
    head_mm: Length
    radial_loss_mm: Allowance
    increment_mm: Length = Field(description="保留孔列的端部加长量试算步距，不代表供货规格")
    max_extension_mm: Length
    export_step: bool = False

    @model_validator(mode="after")
    def ordered(self):
        if not self.pilot_mm < self.shank_mm < self.head_mm or self.increment_mm < .001:
            raise ValueError("require increasing pilot, shank and head and a resolvable length increment")
        return self


class BankTransfer(Strict):
    basis: Label
    source_head: Label = Field(description="执行转送的头，对应 pickup 中的起点工位")
    destination_head: Label = Field(description="提供目标工位的另一头，仍用起点头检查转送")
    backing: Label = Field(description="试装中的横移基板，须与横移导轨组的基板同形同位")
    fork: Label = Field(description="试装中的横移推件，须与驱动组安装后的叉件同形同位")
    drive: ForkDriveSetup
    rail_fit: RailHoleFit | None = None


class BankReversal(Strict):
    basis: Label
    step: Label
    sha256: Digest
    bounds_mm: dict[Label, tuple[Point, Point]] = Field(min_length=4, max_length=64)
    cylinder: RetractedCylinder
    joint: RouteExport
    drives: list[ReversingAxis] = Field(min_length=1, max_length=8)
    rod_thread: Metric
    tip_sample_mm: Length
    external_length_mm: Length
    min_patch_mm2: Length = Field(description="每个传力方向合计接触面积下限，仅作几何预筛")
    floor_gap_mm: Length
    neck_clearance_mm: Length = Field(description="颈部到贯通槽的最小单侧净距，含径向误差和预留")
    axial_loss_mm: Allowance
    relief: FloorRelief | None = None
    pickup: BankPickup | None = None
    transfer: BankTransfer | None = None
    travel: CoupledTravel | None = None
    export_step: bool = False

    @model_validator(mode="after")
    def check(self):
        if len({d.occurrence for d in self.drives}) != len(self.drives):
            raise ValueError("duplicate drive occurrence")
        members = [k for d in self.drives for k in d.followers]
        if self.pickup:
            by_name = {d.occurrence: d for d in self.drives}
            if (len(self.pickup.heads) != len(by_name)
                    or {h.occurrence for h in self.pickup.heads} != set(by_name)):
                raise ValueError("require a pickup head for every drive")
            if any(h.plate not in by_name[h.occurrence].followers for h in self.pickup.heads):
                raise ValueError("cup plate must travel with its own head")
        elif any(d.work_mm is None for d in self.drives):
            raise ValueError("require work_mm or product pickup registration")
        if len(members) != len(set(members)) or not set(members) <= self.bounds_mm.keys():
            raise ValueError("require unique registered followers")
        if t := self.transfer:
            heads = {t.source_head, t.destination_head}
            if not self.pickup or len(heads) != 2 or not heads <= {d.occurrence for d in self.drives}:
                raise ValueError("transfer requires two distinct registered heads")
            fixed = {t.backing, t.fork}
            if not t.drive.guide or len(fixed) != 2 or not fixed <= self.bounds_mm.keys()-set(members):
                raise ValueError("require transverse guide and fixed backing and fork in bank")
            if fit := t.rail_fit:
                guide = t.drive.guide
                if fit.support not in self.bounds_mm.keys()-fixed-set(members) or not guide.stop_mount:
                    raise ValueError("rail trial needs a distinct support and mounted stop")
                if guide.shoulder_trial or guide.twin_refit:
                    raise ValueError("check the unchanged slide before combining separate design trials")
                fixed.add(fit.support)
            if self.travel and self.travel.seating and self.travel.seating.member in fixed:
                raise ValueError("cannot reseat transverse drive members")
        if any(lo >= hi for a, b in self.bounds_mm.values() for lo, hi in zip(a, b)):
            raise ValueError("inverted bounds")
        if self.travel:
            names = {f"coupler/{i}" for i in range(len(self.drives))}
            if dampers := self.travel.dampers:
                by_name = {d.occurrence: d for d in self.drives}
                if len(dampers.mounts) != len(by_name) or {m.occurrence for m in dampers.mounts} != set(by_name):
                    raise ValueError("require one damper placement per drive")
                for m in dampers.mounts:
                    d = by_name[m.occurrence]
                    if m.seat not in d.followers or m.seat == d.fork or m.stop not in self.bounds_mm.keys()-set(members):
                        raise ValueError("require a distinct carried damper seat and a stationary stop")
            if guides := self.travel.guides:
                if (len(guides.mounts) != len(self.drives)
                        or {m.occurrence for m in guides.mounts} != {d.occurrence for d in self.drives}):
                    raise ValueError("require one guide placement per drive")
                fixed = self.bounds_mm.keys()-set(members)
                if any(m.backing not in fixed or (self.travel.seating and
                       m.backing == self.travel.seating.member) for m in guides.mounts):
                    raise ValueError("require stationary rail backing")
                names.update(f"{role}/{i}" for role in ("rail", "block") for i in range(len(self.drives)))
            if len(self.bounds_mm)+len(names) > 64 or names.intersection(self.bounds_mm):
                raise ValueError("require room and unique names for installed couplers and guides")
            if seat := self.travel.seating:
                pair = {seat.member, seat.support}
                if len(pair) != 2 or not pair <= self.bounds_mm.keys()-set(members):
                    raise ValueError("require two distinct registered fixed members")
        for d in self.drives:
            _rigid_matrix(d.pose_mm)
            _rigid_matrix(d.joint_pose_mm)
            if d.fork not in d.followers or abs(math.hypot(*d.through_axis)-1) > 1e-9:
                raise ValueError("require a carried fork and unit through axis")
        return self
