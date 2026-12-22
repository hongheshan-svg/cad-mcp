"""Trial drill through one adjacent wall at a measured guide and pin axis."""
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .paired_span import Point
from .ring_plate import RingFile
from .slot_layout import Allowance, Length


class PinSite(Strict):
    name: Label
    pin: Label
    guide: Label
    support: Label
    axis: Literal["X", "Y", "Z"]
    diameter_mm: Length
    radial_budget_mm: Allowance = Field(description="预留给对中误差和尺寸偏差的径向总量")
    min_clearance_mm: Length = Field(ge=.001, description="扣除预留量后销与两孔的最小径向间隙")
    min_ligament_mm: Length = Field(ge=.001, description="孔外全壁厚保留环带的最小宽度")
    max_wall_mm: Length
    breakthrough_mm: Length = Field(ge=.001, description="销和试切工具均须进入壁后空腔的最小长度")


class PinRelief(Strict):
    basis: Label
    scene: RingFile
    bounds_mm: dict[Label, tuple[Point, Point]] = Field(min_length=3, max_length=48)
    sites: list[PinSite] = Field(min_length=1, max_length=16)
    export_trial: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def distinct(self):
        keys = self.bounds_mm.keys()
        names = {s.name.casefold() for s in self.sites}
        pins = {s.pin for s in self.sites}
        guides = {s.guide for s in self.sites}
        walls = {s.support for s in self.sites}
        if (len(names) != len(self.sites) or len(pins) != len(names) or len(set(map(str.casefold, keys))) != len(keys)
                or not pins | guides | walls <= keys or pins & guides or walls & (pins | guides)):
            raise ValueError("expected distinct registered roles, site names and pins")
        if any(a >= b for lo, hi in self.bounds_mm.values() for a, b in zip(lo, hi)):
            raise ValueError("invalid body bounds")
        return self
