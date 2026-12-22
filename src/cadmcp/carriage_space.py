"""Independent rigid strokes on a carriage, with optional bore-mounted keep-outs."""
import math
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .slot_layout import Allowance, Length, Position


class CarriageAxis(Strict):
    members: list[Label] = Field(min_length=1, max_length=128)
    axis: tuple[Position, Position, Position]
    limits_mm: tuple[Position, Position] = Field(description="含越程及位置误差，零为保存位")

    @model_validator(mode="after")
    def validate_range(self):
        lo, hi = self.limits_mm
        if not lo <= 0 <= hi or lo == hi or abs(math.hypot(*self.axis)-1) > 1e-10:
            raise ValueError("expected unit axis and nonempty range including zero")
        if len(set(self.members)) != len(self.members):
            raise ValueError("repeated member on carriage axis")
        return self


class AxialSection(Strict):
    radius_mm: Length
    length_mm: Length


class PortSpace(Strict):
    host: Label
    mouth_local_mm: tuple[Position, Position, Position]
    outward: Literal["X+", "X-", "Y+", "Y-", "Z+", "Z-"]
    pilot_mm: Length
    installed: list[AxialSection] = Field(min_length=1, max_length=6,
        description="由孔口向外的连续同轴包络段，半径含外角和装配偏差")
    service: AxialSection | None = Field(None, description="单独装拆时自孔口起的工具所需空间，仅查保存位")

    @model_validator(mode="after")
    def base_radius(self):
        if self.installed[0].radius_mm <= self.pilot_mm/2:
            raise ValueError("installed envelope must cover pilot mouth")
        if self.service and self.service.radius_mm < self.installed[0].radius_mm:
            raise ValueError("service radius excludes installed base")
        return self


class CarriageSpace(Strict):
    basis: Label
    axes: dict[Label, CarriageAxis] = Field(default_factory=dict, max_length=8)
    ports: dict[Label, PortSpace] = Field(default_factory=dict, max_length=24)
    internal_clearance_mm: Length
    internal_uncertainty_mm: Allowance
    omitted: list[Label] = Field(max_length=64)
    budget: int = Field(default=2048, strict=True, ge=1, le=8192)
    export_step: bool = False

    def cover(self, sweep):
        if not sweep or not (self.axes or self.ports):
            raise ValueError("carriage study requires main sweep and axes or ports")
        if not {p.host for p in self.ports.values()} <= set(sweep.moving):
            raise ValueError("ports must reference carriage members")
        if any(not set(a.members) <= set(sweep.moving) for a in self.axes.values()):
            raise ValueError("secondary axes must reference carriage members")
        sections = sum(len(p.installed) for p in self.ports.values())
        if sections > 48:
            raise ValueError("too many axial sections")
        if self.export_step and len(sweep.moving)+len(sweep.fixed)+sections > 64:
            raise ValueError("trial STEP export supports at most 64 bodies including envelopes")
        if "main" in self.axes:
            raise ValueError("main is reserved for the carriage axis")
