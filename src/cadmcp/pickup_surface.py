"""Check the footprint of paired circular cups at two registered stations."""
import math

from pydantic import Field, model_validator

from .bank_pickup import PickupHead, Point, Pose
from .cup_redesign import CupRedesign
from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .ir.common import Strict
from .pickup_vacuum import PickupVacuum
from .slot_layout import Allowance, Length
from .stepped_joint import _rigid_matrix


class CupSeatTrial(Strict):
    seat: RouteExport
    source_world_mm: Pose
    destination_world_mm: Pose
    export_step: bool = False

    @model_validator(mode="after")
    def check(self):
        _rigid_matrix(self.source_world_mm)
        _rigid_matrix(self.destination_world_mm)
        return self


class PickupSurface(Strict):
    basis: Label
    source: PickupHead
    destination: PickupHead
    products: dict[Label, RouteExport] = Field(min_length=1, max_length=6)
    travel_world_mm: Point = Field(description="工位间纯平移向量，不包含升降返回动作")
    tolerance_mm: float = Field(strict=True, ge=1e-5, le=.1, allow_inf_nan=False)
    radius_mm: Length = Field(description="两头共用的杯口最外半径，按完整圆盘检查支承")
    radial_reserve_mm: Allowance
    sampled_radius_mm: Length = Field(description="产品沿圆周取样半径，不能超出杯口")
    pitch_trials_mm: list[Length] = Field(default_factory=list, max_length=32)
    min_web_mm: Length = Field(description="新制座板两孔间的最小试算腹厚")
    seat_trial: CupSeatTrial | None = None
    vacuum: PickupVacuum | None = None
    redesign: CupRedesign | None = None

    @model_validator(mode="after")
    def check(self):
        if self.redesign and not (self.vacuum and self.seat_trial):
            raise ValueError("replacement cups require registered seat and vacuum duty")
        if self.vacuum:
            self.vacuum.validate_surface(self)
            search = self.vacuum.reselection
            if search and self.redesign:
                for name, option in self.redesign.options.items():
                    ref = search.catalog.get(name)
                    if (not ref or ref.part_number != option.front.part_number
                            or ref.max_lip_mm != option.max_lip_mm
                            or ref.reference_kpa != option.reference_vacuum_kpa
                            or ref.theoretical_normal_N != option.theoretical_normal_N
                            or search.minimum_kpa != option.vacuum.minimum_kpa):
                        raise ValueError("match redesign catalog identifiers, force, diameter and pressures")
        if self.sampled_radius_mm > self.radius_mm or self.radius_mm <= self.tolerance_mm:
            raise ValueError("invalid lip or sample radius")
        if len(set(self.pitch_trials_mm)) != len(self.pitch_trials_mm):
            raise ValueError("duplicate pitch trial")
        if math.hypot(*self.travel_world_mm) <= self.tolerance_mm or self.source.station == self.destination.station:
            raise ValueError("distinct transfer stations required")
        for head in (self.source, self.destination):
            refs = [head.contact, *head.witnesses]
            if len(head.cups) != 2 or self.products.keys() != {r.name for r in refs}:
                raise ValueError("require two cups and all registered product exports")
            for r in refs:
                src = self.products[r.name]
                if (src.native_sha256, src.configuration) != (r.sha256, r.configuration):
                    raise ValueError("product digest or configuration mismatch")
        if self.source.contact.name != self.destination.contact.name:
            raise ValueError("inconsistent contact component")
        return self
