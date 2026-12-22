"""Product-to-product registration evidence for shared transverse pickup heads."""
import math

from pydantic import Field, model_validator

from .drawing_delivery import Digest, Label
from .ir.common import Strict
from .jaw_pickup import Pose
from .port_bank import Point
from .slot_layout import Length
from .stepped_joint import _rigid_matrix


class ProductRegistration(Strict):
    name: Label
    sha256: Digest
    configuration: Label
    held_world_mm: Pose
    target_world_mm: Pose


class PickupPoint(Strict):
    name: Label
    cup_world_mm: Pose
    lip_local_mm: Point = Field(description="杯口工作面中心，吸盘局部坐标")
    product_local_mm: Point = Field(description="中心射线命中点，按接触零件的局部坐标")
    normal_local: Point
    sampled_gaps_mm: list[float] = Field(default_factory=list, max_length=256,
                                        description="独立实测的唇缘取样间隙，须剔除后方杆体命中")


class PickupHead(Strict):
    occurrence: Label
    station: Label
    plate: Label
    bore_mm: Length
    contact: ProductRegistration
    witnesses: list[ProductRegistration] = Field(default_factory=list, max_length=12)
    cups: list[PickupPoint] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def frames(self):
        refs = [self.contact, *self.witnesses]
        if len({r.name for r in refs}) != len(refs):
            raise ValueError("repeated product registration")
        for r in refs:
            _rigid_matrix(r.held_world_mm)
            _rigid_matrix(r.target_world_mm)
        for cup in self.cups:
            _rigid_matrix(cup.cup_world_mm)
            if abs(math.hypot(*cup.normal_local)-1) > 1e-9 or not all(map(math.isfinite, cup.sampled_gaps_mm)):
                raise ValueError("invalid contact normal or sample")
        return self


class BankPickup(Strict):
    basis: Label
    world_from_bank_mm: Pose
    traverse_world: Point
    tolerance_mm: Length = Field(description="静态几何配准允许误差，不能作为机械精度或额定值")
    heads: list[PickupHead] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def frames(self):
        _rigid_matrix(self.world_from_bank_mm)
        if abs(math.hypot(*self.traverse_world)-1) > 1e-9:
            raise ValueError("require a unit traverse direction")
        names = [p.name for h in self.heads for p in h.cups]
        if len(set(names)) != len(names):
            raise ValueError("each cup requires a distinct instance")
        return self
