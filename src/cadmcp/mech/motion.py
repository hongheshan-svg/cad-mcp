"""节拍缓存、直线与回转驱动需求。"""
from __future__ import annotations

import math
from typing import Literal

from pydantic import Field, model_validator

from .common import G, Coord, Count, Friction, NonNeg, Pos, Safety, Strict, Text, noted, unique

# 运动规律系数：峰值速度 = v·行程/时间，峰值加速度 = a·行程/时间²
LAWS = {"cycloidal": (2.0, 2 * math.pi), "trapezoidal_thirds": (1.5, 4.5)}
Law = Literal["cycloidal", "trapezoidal_thirds"]


class TaktBuffer(Strict):
    """补料间隔内不断料所需的装载件数。节拍按最快值、损耗按最差值填。"""
    basis: Text = Field(description="节拍、补料间隔、可用率和滞留件数的依据")
    cycle_s: Pos = Field(description="最快节拍，秒/周期")
    pieces_per_cycle: Count
    autonomy_s: Pos = Field(description="两次补料之间的最长间隔，含响应时间")
    usable_fraction: Friction = Field(description="装入件中能实际供出的比例下界")
    residual_pieces: int = Field(strict=True, ge=0, le=10_000_000, description="料道等处滞留、用不到的件数")
    piece_volume_mm3: Pos | None = None
    fill_fraction: Friction | None = Field(None, description="散装装填率下界，须与 piece_volume_mm3 同给")
    piece_mass_max_g: Pos | None = None
    capacity_pieces: Count | None = Field(None, description="现有料仓可装件数，给出则反算可维持时间")

    @model_validator(mode="after")
    def bulk(self):
        if (self.piece_volume_mm3 is None) != (self.fill_fraction is None):
            raise ValueError("piece_volume_mm3 与 fill_fraction 必须同时给出")
        return self


def takt_buffer(q: TaktBuffer) -> dict:
    cycles = math.floor(q.autonomy_s / q.cycle_s + 1e-9) + 1  # 进行中的那一件也要备料
    used = cycles * q.pieces_per_cycle
    loaded = math.ceil(used / q.usable_fraction - 1e-9) + q.residual_pieces
    out = dict(cycles=cycles, consumed_pieces=used, loaded_pieces=loaded)
    if q.piece_volume_mm3:
        out["bulk_volume_L"] = loaded * q.piece_volume_mm3 / q.fill_fraction / 1e6
    if q.piece_mass_max_g:
        out["load_mass_kg"] = loaded * q.piece_mass_max_g / 1000
    if q.capacity_pieces:
        usable = math.floor(max(0, q.capacity_pieces - q.residual_pieces) * q.usable_fraction + 1e-9)
        runs = usable // q.pieces_per_cycle
        out["capacity_autonomy_s"] = runs * q.cycle_s
        out["capacity_sufficient"] = q.capacity_pieces >= loaded
    return noted(out, ["节拍恒为所给最快值", "补料在间隔末尾瞬时完成"],
                 ["搭桥、卡料和分向效率", "料仓结构强度与人工搬运限重", "多工位不同步造成的缓存",
                  "料仓进料口能否容下单件、料面余高与死区", "工艺链瓶颈与并行台数分配"])


class RotatingMass(Strict):
    name: Text
    mass_kg: Pos = Field(description="质量上界")
    center_mm: tuple[Coord, Coord] = Field(description="质心在垂直于转轴平面内相对轴线的坐标")
    own_inertia_kg_m2: NonNeg = Field(description="绕自身质心、平行于转轴的转动惯量上界")
    optional: bool = Field(description="可能不在位（如工件有无），重力矩按最不利组合")


class RotaryDriveInput(Strict):
    basis: Text
    parts: list[RotatingMass] = Field(min_length=1, max_length=256)
    drive_inertia_kg_m2: NonNeg = Field(description="减速机、联轴器等折到输出轴的惯量")
    axis_tilt_deg: float = Field(strict=True, ge=0, le=90, description="转轴与铅垂线夹角，0 为竖直轴")
    angle_deg: float = Field(strict=True, gt=0, le=3600)
    move_time_s: Pos
    law: Law
    external_torque_Nm: NonNeg = Field(description="工艺力等外力矩绝对值上界")
    friction_torque_Nm: NonNeg
    safety_factor: Safety
    safety_basis: Text
    actuator_torque_min_Nm: Pos | None = Field(None, description="执行元件在最低供能下的输出轴力矩")
    actuator_torque_max_Nm: Pos | None = Field(None, description="执行元件最大力矩，用于结构强度")

    @model_validator(mode="after")
    def names(self):
        unique([p.name for p in self.parts], "部件")
        return self


def rotary_drive(q: RotaryDriveInput) -> dict:
    inertia = q.drive_inertia_kg_m2 + math.fsum(
        p.mass_kg * (math.hypot(*p.center_mm) / 1000) ** 2 + p.own_inertia_kg_m2 for p in q.parts)
    fixed = [math.fsum(p.mass_kg * p.center_mm[i] / 1000 for p in q.parts if not p.optional) for i in (0, 1)]
    moment = math.hypot(*fixed) + math.fsum(
        p.mass_kg * math.hypot(*p.center_mm) / 1000 for p in q.parts if p.optional)
    gravity = moment * G * math.sin(math.radians(q.axis_tilt_deg))
    theta, (kv, ka) = math.radians(q.angle_deg), LAWS[q.law]
    speed, accel = kv * theta / q.move_time_s, ka * theta / q.move_time_s ** 2
    peak = inertia * accel + gravity + q.external_torque_Nm + q.friction_torque_Nm
    required = q.safety_factor * peak
    out = dict(inertia_kg_m2=inertia, gravity_torque_Nm=gravity, speed_rad_s=speed,
               accel_rad_s2=accel, peak_torque_Nm=peak, required_torque_Nm=required,
               holding_torque_Nm=q.safety_factor * (gravity + q.external_torque_Nm),
               kinetic_energy_J=0.5 * inertia * speed ** 2)
    if q.actuator_torque_min_Nm is not None:
        out.update(drive_utilization=required / q.actuator_torque_min_Nm,
                   drive_sufficient=required <= q.actuator_torque_min_Nm)
    if q.actuator_torque_max_Nm is not None:
        out["structure_torque_Nm"] = max(q.actuator_torque_max_Nm, peak)
    return noted(out, ["刚体、单轴、按所选运动规律", "摩擦和外力矩全程取上界且与运动反向", "重力矩取全周最大值"],
                 ["断电/失压后的保持（按 holding_torque_Nm 另选制动或自锁）", "到位冲击和缓冲",
                  "轴承与轴的倾覆力矩", "电机热容量与惯量比", "气动摆缸不按给定运动规律运行",
                  "质量取值与目录、实称、材料密度的出入", "凸轮分度器的节拍与输出额定选型"])


class Cylinder(Strict):
    bore_mm: Pos
    rod_mm: NonNeg
    pressure_min_MPa: Pos
    pressure_max_MPa: Pos
    efficiency: Friction
    efficiency_basis: Text

    @model_validator(mode="after")
    def ordered(self):
        if self.rod_mm >= self.bore_mm or self.pressure_min_MPa > self.pressure_max_MPa:
            raise ValueError("杆径须小于缸径，最低气压不得高于最高气压")
        return self


class ExternalForce(Strict):
    at_mm: tuple[Coord, Coord, Coord]
    force_N: tuple[Coord, Coord, Coord]


class GuideLoads(Strict):
    cg_mm: tuple[Coord, Coord, Coord] = Field(description="运动部分合重心")
    drive_mm: tuple[Coord, Coord, Coord] = Field(description="驱动力作用点")
    forces: list[ExternalForce] = Field(max_length=64, description="工艺力等外力，没有填空列表")


class SlideDriveInput(Strict):
    basis: Text
    moving_mass_kg: Pos = Field(description="运动部分总质量上界，含负载")
    incline_deg: float = Field(strict=True, ge=0, le=90, description="伸出方向向上的倾角，0 水平、90 竖直向上")
    stroke_mm: Pos
    move_time_s: Pos
    law: Law
    friction: Friction
    friction_basis: Text
    drag_N: NonNeg = Field(description="导轨预紧、密封、拖链等阻力上界")
    offset_load_normal_N: NonNeg = Field(description="偏载力矩在导向副上产生的附加法向力合计")
    process_force_N: NonNeg = Field(description="与运动反向的工艺力上界")
    safety_factor: Safety
    safety_basis: Text
    cylinder: Cylinder | None = None
    guide_loads: GuideLoads | None = Field(None, description="给出则算导向副所受力矩")


def _cross(a, b):
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def _guide_moments(q: SlideDriveInput, accel: float) -> dict:
    """坐标：X 沿伸出方向，Z 为支承面法向，原点为导向副中心。伸缩、正负加速、有无外力逐一组合。"""
    g, beta, m = q.guide_loads, math.radians(q.incline_deg), q.moving_mass_kg
    peak = [0.0, 0.0, 0.0]
    for a in (accel, -accel):
        # 重力与惯性合成的体力
        body = [-m * (G * math.sin(beta) + a), 0.0, -m * G * math.cos(beta)]
        for forces in ([], g.forces):
            drive_x = -(body[0] + math.fsum(f.force_N[0] for f in forces))
            rows = [_cross(g.cg_mm, body), _cross(g.drive_mm, [drive_x, 0.0, 0.0])]
            rows += [_cross(f.at_mm, f.force_N) for f in forces]
            total = [math.fsum(r[i] for r in rows) for i in range(3)]
            peak = [max(p, abs(t)) for p, t in zip(peak, total)]
    return dict(Mx_Nmm=peak[0], My_Nmm=peak[1], Mz_Nmm=peak[2])


def slide_drive(q: SlideDriveInput) -> dict:
    kv, ka = LAWS[q.law]
    travel = q.stroke_mm / 1000
    speed, accel = kv * travel / q.move_time_s, ka * travel / q.move_time_s ** 2
    beta, m = math.radians(q.incline_deg), q.moving_mass_kg
    along = m * G * math.sin(beta)
    friction = q.friction * (m * G * math.cos(beta) + q.offset_load_normal_N)
    resist = m * accel + friction + q.drag_N + q.process_force_N
    extend = q.safety_factor * (resist + along)
    # 回程重力是帮忙项，实际负载可能远小于质量上界：凡随质量变化的项合并后，净帮助按 0 计
    per_mass = accel + G * (q.friction * math.cos(beta) - math.sin(beta))
    retract = q.safety_factor * (m * max(per_mass, 0) + q.friction * q.offset_load_normal_N
                                 + q.drag_N + q.process_force_N)
    # 顺重力方向的制动：不计任何摩擦帮助
    brake = q.safety_factor * (m * accel + along) if along else q.safety_factor * m * accel
    out = dict(speed_m_s=speed, accel_m_s2=accel, gravity_component_N=along, friction_N=friction,
               required_extend_N=extend, required_retract_N=retract, required_brake_N=brake,
               kinetic_energy_J=0.5 * m * speed ** 2)
    if q.guide_loads is not None:
        out["guide_moment_peak"] = _guide_moments(q, accel)
    if (c := q.cylinder) is not None:
        area = math.pi * c.bore_mm ** 2 / 4
        push = area * c.pressure_min_MPa * c.efficiency
        pull = math.pi * (c.bore_mm ** 2 - c.rod_mm ** 2) / 4 * c.pressure_min_MPa * c.efficiency
        out.update(push_min_N=push, pull_min_N=pull, structure_force_N=area * c.pressure_max_MPa,
                   extend_sufficient=push >= extend, retract_sufficient=pull >= retract)
    return noted(out, ["刚体直线运动，按所选运动规律", "回程不把重力净帮助计入（实际负载可能小于质量上界）", "夹持与导向件强度按 structure_force_N（最高气压、不扣效率）"],
                 ["气缸实际速度由节流决定，末端冲击另用缓冲器核算", "断气/断电后的防坠与保持",
                  "导轨寿命和力矩额定值比较", "滑块与导轨安装钉的单排受力分配", "使力矩最小的驱动线位置",
                  "丝杠、同步带的转矩与惯量另用 calc 方法"])
