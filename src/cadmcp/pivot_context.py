"""Restore the fixed surroundings of a locally revised pivot assembly."""
from pydantic import Field, model_validator

from .assembly_change import Frame
from .drawing_delivery import Label
from .ir.common import Strict
from .paired_span import Point
from .pivot_sweep import PivotSweep
from .ring_plate import RingFile


class SavedPartBounds(Strict):
    source: RingFile
    configuration: Label
    world_from_part: Frame = Field(description="已核实的零件局部系到世界系的刚体变换，平移量 mm")


class KeepoutBox(Strict):
    basis: Label
    bounds_mm: tuple[Point, Point] = Field(description="公共坐标系中额外静止物的保守外包络，不能据此确认实体碰撞")

    @model_validator(mode="after")
    def extent(self):
        if any(b-a < .001 for a, b in zip(*self.bounds_mm)):
            raise ValueError("keepout box must have positive extents")
        return self


class PivotContext(Strict):
    host: RingFile = Field(description="含原局部件和全部固定邻件的装配 STEP")
    host_count: int = Field(strict=True, ge=3, le=2048)
    world_from_host: Frame = Field(description="原装配 STEP 到公共装配坐标的刚性变换，平移 mm")
    original: RingFile = Field(description="从原装配拆出的原版局部 STEP，已经在公共坐标系")
    original_bounds_mm: dict[Label, tuple[Point, Point]] = Field(min_length=2, max_length=48)
    motion: PivotSweep = Field(description="新版局部 STEP 及动作。新旧局部实体标识须一一对应")
    keepouts: dict[Label, KeepoutBox] = Field(default_factory=dict, max_length=512)

    @model_validator(mode="after")
    def consistent(self):
        keys = self.original_bounds_mm.keys()
        if keys != self.motion.bounds_mm.keys() or len(keys) >= self.host_count:
            raise ValueError("use matching original and revised keys and include fixed host neighbors")
        if any(a >= b for lo, hi in self.original_bounds_mm.values() for a, b in zip(lo, hi)):
            raise ValueError("invalid original bounds")
        return self
