"""Paired local station captures for a no-wrist, vertical lift and drop trial."""
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .ir.common import Strict
from .jaw_pickup import Pose
from .port_bank import Point
from .screw_motion import ScrewPath
from .slot_layout import Allowance, Length, Position
from .stepped_joint import _rigid_matrix


class LandingFixture(Strict):
    source: RouteExport
    pose_mm: Pose


class LandingSite(Strict):
    station: Label
    origin_world_mm: Point = Field(description="工件共用功能轴心，局部坐标系与整机轴向相同")
    saved_mm: dict[Label, Pose] = Field(min_length=1, max_length=4, description="工件各件原保存位姿，相对本工位轴心")
    fixed: dict[Label, LandingFixture] = Field(min_length=1, max_length=8)
    support: Label

    @model_validator(mode="after")
    def frames(self):
        if self.support not in self.fixed or self.fixed.keys() & self.saved_mm.keys():
            raise ValueError("require distinct workpiece and fixture names and a registered support")
        for m in [*self.saved_mm.values(), *(f.pose_mm for f in self.fixed.values())]:
            _rigid_matrix(m)
        return self


class LandingStop(Strict):
    component: Label
    fixture: Label
    toward: Literal["+X", "-X", "+Y", "-Y"]
    limit_mm: Length = Field(description="允许试算的最大侧移量，非执行器行程")


class LandingSection(Strict):
    component: Label
    axis: Literal["X", "Y"]
    stations_mm: list[Position] = Field(min_length=1, max_length=16, description="相对落座轴心、侧移前的剖切位置")

    @model_validator(mode="after")
    def ordered(self):
        if sorted(set(self.stations_mm)) != self.stations_mm:
            raise ValueError("require increasing distinct section stations")
        return self


class PusherThread(Strict):
    """Captured rod, locknut and blind receiver. Coordinates use the finish frame."""
    basis: Label
    joint: Label
    rod_tip_mm: Point
    nut_face_mm: Position = Field(description="锁母靠连杆侧端面在运动轴的原坐标")
    nut_height_mm: Length
    major_mm: Length
    lead_mm: Length = Field(description="每整圈轴移，正值，不据此推断旋向")
    external_mm: Length = Field(description="从杆尖至外牙段末端的轴向长度")
    tip_loss_mm: Allowance
    tap_depth_mm: Length = Field(description="接头图样标注的螺纹深度，须另核有效牙")
    travel_error_mm: Allowance = Field(description="接近与越程共用的轴向试算误差上限")
    max_turns: int = Field(ge=1, le=128, strict=True)
    turn_path: ScrewPath | None = Field(None, description="与接头刚性同转的点和障碍物，使用落座工位试调前坐标")

    @model_validator(mode="after")
    def limits(self):
        if self.tip_loss_mm >= self.external_mm or self.nut_height_mm >= self.external_mm:
            raise ValueError("insufficient declared rod length")
        return self


class LandingPusher(Strict):
    basis: Label = Field(description="给出推件初始位姿、联动依据及任何重建几何的来源")
    parts: dict[Label, LandingFixture] = Field(min_length=1, max_length=5)
    pad: Label = Field(description="仅此件对指定工件允许作为初触目标，其他接触均须复核")
    component: Label
    stroke_mm: Length = Field(description="自由态干涉反例的总试算行程上限，不是设定值")
    probe_mm: Length | None = Field(None, description="复开局部 STEP 后在其他接近位置前后分别偏移的总行程")
    thread: PusherThread | None = None

    @model_validator(mode="after")
    def member(self):
        if self.pad not in self.parts:
            raise ValueError("contact pad must be a pusher member")
        if self.thread and (self.thread.joint not in self.parts or self.thread.joint == self.pad):
            raise ValueError("threaded joint must be a separate pusher member")
        if self.probe_mm is not None and self.probe_mm >= self.stroke_mm:
            raise ValueError("probe must be shorter than the trial stroke")
        for part in self.parts.values():
            _rigid_matrix(part.pose_mm)
        return self


class IndexedLanding(Strict):
    basis: Label
    products: dict[Label, RouteExport] = Field(min_length=1, max_length=4)
    start: LandingSite
    finish: LandingSite
    supported: Label = Field(description="以该件沿落座方向的最外平面测接触")
    down: Literal["+Z", "-Z"]
    lift_mm: Length
    slide: LandingStop | None = None
    pusher: LandingPusher | None = None
    section: LandingSection | None = None
    curve_budget: int = Field(1024, ge=1, le=4096, strict=True)
    export_step: bool = False

    @model_validator(mode="after")
    def sites(self):
        if self.start.station == self.finish.station or self.start.origin_world_mm == self.finish.origin_world_mm:
            raise ValueError("need distinct pickup and drop stations")
        if abs(self.start.origin_world_mm[2]-self.finish.origin_world_mm[2]) > 1e-5:
            raise ValueError("landing trial requires a level traverse")
        if (self.products.keys() != self.start.saved_mm.keys() or self.products.keys() != self.finish.saved_mm.keys()
                or self.supported not in self.products):
            raise ValueError("require the same complete product at both stations")
        if self.slide and (self.slide.component not in self.products or self.slide.fixture not in self.finish.fixed
                           or self.slide.fixture == self.finish.support):
            raise ValueError("require a separate registered end stop")
        if self.section and self.section.component not in self.products:
            raise ValueError("section must reference a carried component")
        if self.pusher:
            if self.pusher.probe_mm is not None and not self.export_step:
                raise ValueError("pusher probe requires STEP readback")
            if not self.slide or self.pusher.component not in self.products:
                raise ValueError("pusher needs a registered workpiece and seating stop")
            if self.pusher.parts.keys() & (self.products.keys() | self.finish.fixed.keys()):
                raise ValueError("pusher names must be distinct from drop fixtures and product")
        return self
