"""Moving-frame force balance for one translating body carried by one guide."""
from pydantic import Field, model_validator

from .moving_mass import WeighedPart, moving_properties, validate_translation_scope
from .ir.common import Strict
from .joint_loads import CarriedPart, PointForce, Scalar, Vector, _cross, _scale, _sub, _sum
from .joint_preload import Source
from .rail_loads import RailAction, RailLoads


class TranslationState(Strict):
    case: Source
    design_factor: float = Field(strict=True, ge=1, le=1e4)
    acceleration_x_m_s2: Scalar = Field(description="板局部 X 正向指向工作低端")
    drive_x_N: Scalar = Field(description="驱动施加在移动组上的有符号轴向力，脱开时填零")
    external: list[PointForce] = Field(max_length=128, description="不含驱动力、重力、惯性及待求导轨反力")
    couple_Nmm: Vector = Field(description="额外独立力偶，不含上述力的偏心矩")


class RailTranslation(Strict):
    basis: Source
    position_error_mm: float = Field(strict=True, ge=0, le=1e6)
    gravity_m_s2: Vector
    drive_at_mm: Vector
    moving_instances: list[Source] = Field(min_length=1, max_length=2000)
    weighed_parts: list[WeighedPart] = Field(default_factory=list, max_length=2000)
    parts: list[CarriedPart] = Field(max_length=2000, description="随动系位姿，原点为滑块纵向中点在安装面孔排的投影")
    states: list[TranslationState] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def check_scope(self):
        validate_translation_scope(self.parts + self.weighed_parts, self.moving_instances, self.states)
        return self

    def resolve(self):
        rows, mass, center = moving_properties(self.parts + self.weighed_parts)
        actions, balance = [], []
        for s in self.states:
            acceleration = (s.acceleration_x_m_s2, 0., 0.)
            effective = _sub(self.gravity_m_s2, acceleration)
            body = _scale(effective, mass)
            drive = (s.drive_x_N, 0., 0.)
            force = _sum([body, drive, *(p.force_N for p in s.external)])
            moment = _sum([_cross(center, body), _cross(self.drive_at_mm, drive), s.couple_Nmm,
                           *(_cross(p.at_mm, p.force_N) for p in s.external)])
            # Applied to the rail. The reaction on the moving group has opposite sign.
            actions.append(RailAction(case=s.case, force_N=force, at_mm=(0., 0., 0.),
                                      couple_Nmm=moment, design_factor=s.design_factor))
            balance.append(dict(case=s.case, gravity_N=_scale(self.gravity_m_s2, mass),
                                inertia_N=_scale(acceleration, -mass), drive_N=drive,
                                on_rail_N=force, on_rail_Nmm=moment, design_factor=s.design_factor))
        return (RailLoads(basis=self.basis, position_error_mm=self.position_error_mm, actions=actions),
                dict(status="trial_only", production_release=False, frame="moving_support_axes",
                     parts=rows, mass_kg=mass, center_mm=center, unfactored=balance,
                     pending=["moving_scope", "drive_force", "external_actions", "guide_load_path"]))
