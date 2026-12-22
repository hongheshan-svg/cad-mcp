"""Measure flange seating separately from clearance across a registered panel wall."""
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .paired_span import Point
from .ring_plate import RingFile
from .slot_layout import Allowance, Length


class RearTrial(Strict):
    advance_mm: Length = Field(description="沿外侧法向试移背件的距离，仅供假设复核")
    offsets_mm: list[Point] = Field(default_factory=list, max_length=12,
        description="试移终点附加的板面内偏移向量，单位 mm，仅对给出的离散位置测量")


class InsertFit(Strict):
    panel: Label
    insert: Label
    rear: Label | None = Field(default=None, description="单独登记的背件，报告间隔，不推断夹紧")
    axis: Literal["X", "Y", "Z"]
    outside: Literal["low", "high"] = Field(description="面板沿该轴外包盒的安装侧")
    thickness_mm: Length = Field(ge=.001)
    clearance_mm: Length = Field(ge=.001, description="穿板部分所需单侧净距")
    loss_mm: Allowance = Field(description="装配及尺寸偏差可能占用的净距")
    min_seat_mm2: float | None = Field(default=None, strict=True, gt=0., allow_inf_nan=False)
    rear_trial: RearTrial | None = None

    @model_validator(mode="after")
    def rear_motion(self):
        if self.rear_trial:
            offsets = self.rear_trial.offsets_mm
            if self.rear is None or len(set(offsets)) != len(offsets) or any(
                    v["XYZ".index(self.axis)] != 0 or not any(v) for v in offsets):
                raise ValueError("expected a rear body and distinct nonzero in-plane offsets")
        return self


class PanelInsert(Strict):
    basis: Label
    scene: RingFile
    bounds_mm: dict[Label, tuple[Point, Point]] = Field(min_length=2, max_length=48)
    sites: list[InsertFit] = Field(min_length=1, max_length=12)

    @model_validator(mode="after")
    def registration(self):
        keys = self.bounds_mm.keys()
        pairs = set()
        if len(set(map(str.casefold, keys))) != len(keys):
            raise ValueError("ambiguous body names")
        if any(a >= b for lo, hi in self.bounds_mm.values() for a, b in zip(lo, hi)):
            raise ValueError("invalid body bounds")
        for site in self.sites:
            selected = [site.panel, site.insert]+([site.rear] if site.rear is not None else [])
            key = (site.panel, site.insert)
            if key in pairs or not set(selected) <= keys or len(set(selected)) != len(selected):
                raise ValueError("expected distinct registered panel and hardware")
            pairs.add(key)
        return self
