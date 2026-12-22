"""Space gauges for a slotted nut on an occupied shaft. No tightening authority."""
import math

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .jaw_pickup import Coordinate, Length
from .port_order import FixedPart
from .ring_plate import RingFile

Point = tuple[Coordinate, Coordinate, Coordinate]


class SideGauge(Strict):
    basis: Label
    across_mm: Length
    opening_mm: Length
    thickness_mm: Length
    width_mm: Length
    length_mm: Length
    nose_mm: Length
    throat_mm: Length
    offset_mm: Length = Field(description="从外端面向内到扳手厚度中面")
    bearing_mm: Length = Field(description="对边每侧要求的最小连续平面接触宽度")

    @model_validator(mode="after")
    def valid(self):
        if not (self.across_mm < self.opening_mm < self.width_mm
                and self.nose_mm+self.throat_mm < self.length_mm
                and self.bearing_mm/2 <= min(self.throat_mm, self.nose_mm)):
            raise ValueError("invalid across-flats gauge")
        return self


class FaceTool(Strict):
    basis: Label
    width_mm: Length
    thickness_mm: Length
    length_mm: Length
    nose_mm: Length = Field(description="从端面向内的试插深度")
    throat_mm: Length = Field(description="从端面到叉口根部的轴向避让")
    openings_mm: list[Length] = Field(min_length=1, max_length=12)
    trial_mm: Length
    required_land_mm: Length
    required_gap_mm: Length
    phase_error_deg: float = Field(ge=0, le=45, allow_inf_nan=False, description="槽向对正偏差绝对上界")
    pull_mm: Length
    holder_diameter_mm: Length
    holder_length_mm: Length
    preserve: Label | None = Field(default=None, description="需原样保留曲面精度的单一周边件键名")
    side: SideGauge | None = None
    part_no: Label
    material: Label


class FaceDrive(FaceTool):
    source: RingFile
    bounds_mm: dict[Label, tuple[Point, Point]] = Field(min_length=2, max_length=32)
    surrounding: dict[Label, FixedPart] = Field(default_factory=dict, max_length=16)
    axis_mm: tuple[Coordinate, Coordinate] = Field(description="世界 X 轴向，输入轴心 Y、Z")
    pilot_mm: Length
    shaft_mm: Length
    include_step: bool = False

    @model_validator(mode="after")
    def valid(self):
        if self.preserve is not None and self.preserve not in self.surrounding:
            raise ValueError("unknown preserved body")
        if not {"nut", "rod"} <= self.bounds_mm.keys() or self.bounds_mm.keys() & self.surrounding.keys():
            raise ValueError("need unique mounted nut and rod")
        if any(any(b <= a for a, b in zip(lo, hi)) for lo, hi in self.bounds_mm.values()):
            raise ValueError("invalid solid binding")
        if not (self.pilot_mm < self.shaft_mm and self.nose_mm+self.throat_mm < self.length_mm
                and max(self.openings_mm) < self.width_mm and self.trial_mm in self.openings_mm
                and len(set(self.openings_mm)) == len(self.openings_mm)
                and self.holder_diameter_mm >= math.hypot(self.width_mm, self.thickness_mm)
                and self.pull_mm > max(self.nose_mm, self.side.nose_mm if self.side else 0)):
            raise ValueError("invalid driver or withdrawal dimensions")
        return self


def gauge_job(q, pose):
    from .ir import PartSpec
    from .ir.resolve import resolve_part
    from .locknut_access import _spec
    from .rules import check_part, summarize

    job = _spec(q, q.trial_mm)
    job["part"].update(name="FaceSlotGauge", title="锁母端槽避空试片")
    job["drawing"].update(model="FaceSlotGauge", name="FaceSlotGauge_Review",
                          notes=["仅查端槽装卸空间。禁止加工、采购和施力。",
                                 f"开口宽 {q.trial_mm:g}，深 {q.nose_mm+q.throat_mm:g}，沿板宽居中。",
                                 f"试插 {q.nose_mm:g}，根部圆角、强度、夹持和手柄连接待核。"])
    part = resolve_part(PartSpec.model_validate(job["part"]))
    return dict(job, local_to_world=pose, volume_mm3=part.volume_mm3,
                checks=summarize(check_part(part)), production_release=False)
