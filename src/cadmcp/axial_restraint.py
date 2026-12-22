"""Independent axial displacement probes in an installed STEP scene."""
from typing import Literal

from pydantic import Field, model_validator

from .assembly_change import RegisteredScene
from .drawing_delivery import Label
from .ir.common import Strict
from .slot_layout import Position


class AxialProbe(Strict):
    moving: Label = Field(description="单独假设移动的实体键，其余登记实体均固定")
    axis: Literal["X", "Y", "Z"]
    offsets_mm: list[Position] = Field(min_length=1, max_length=8,
        description="从同一个装配初始位置出发，沿装配坐标轴的有符号试移量")

    @model_validator(mode="after")
    def offsets(self):
        if len(set(self.offsets_mm)) != len(self.offsets_mm) or any(abs(d) < .001 for d in self.offsets_mm):
            raise ValueError("use distinct signed offsets of magnitude at least 0.001 mm")
        return self


class AxialRestraint(Strict):
    basis: Label
    assembly: RegisteredScene
    probes: list[AxialProbe] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def coverage(self):
        keys = {(p.moving, p.axis) for p in self.probes}
        if (len(self.assembly.members) < 2 or len(keys) != len(self.probes)
                or any(p.moving not in self.assembly.members for p in self.probes)):
            raise ValueError("expected distinct registered body and axis pairs with at least one neighbor")
        return self
