"""V 形/平口钳口对工件的接触与夹持，及失压后的保持。"""
from __future__ import annotations

import math
from typing import Literal

from pydantic import Field, model_validator

from .common import G, Friction, NonNeg, Pos, Safety, Strict, Text, noted


class Retention(Strict):
    """气源或电源中断后靠单向阀、弹簧或自锁保持。"""
    basis: Text = Field(description="残余夹持力和保持时间的来源")
    residual_jaw_force_N: NonNeg = Field(description="中断后单爪残余力下界")
    stop_accel_m_s2: NonNeg = Field(description="急停时工件承受的最大加速度")
    required_hold_s: Pos = Field(description="停稳并处置所需时间")
    guaranteed_hold_s: NonNeg = Field(description="残余力可保证的时间下界")


class Hertz(Strict):
    """接触压力校核：圆柱对平面按赫兹线接触，平面对平面按均布。"""
    jaw_E_GPa: Pos
    jaw_poisson: float = Field(strict=True, ge=0, lt=0.5)
    part_E_GPa: Pos
    part_poisson: float = Field(strict=True, ge=0, lt=0.5)
    allowable_MPa: Pos
    allowable_basis: Text


class JawContactInput(Strict):
    basis: Text
    shape: Literal["cylinder", "flat"]
    jaws: Literal["v_v", "v_flat", "flat_flat"]
    diameter_min_mm: Pos | None = None
    diameter_max_mm: Pos | None = None
    v_angle_deg: float | None = Field(None, strict=True, ge=60, le=150, description="V 口夹角")
    v_face_half_width_mm: Pos | None = Field(None, description="V 面沿开口方向距对称面的有效半宽")
    edge_margin_mm: NonNeg = Field(description="接触线距 V 面边缘至少保留的量")
    contact_length_mm: Pos = Field(description="接触线长度（平面件为接触长）")
    contact_width_mm: Pos | None = Field(None, description="平面件接触宽")
    jaw_force_min_N: Pos = Field(description="最低气压下单爪力，用于夹持校核")
    jaw_force_max_N: Pos = Field(description="最高气压下单爪力，用于接触压力")
    part_mass_kg: Pos
    accel_m_s2: NonNeg = Field(description="沿摩擦保持方向的最大加速度（按与重力同向叠加）")
    torque_Nmm: NonNeg = Field(description="绕工件轴线的力矩上界，含偏载；没有填 0")
    friction: Friction
    friction_basis: Text
    safety_factor: Safety
    safety_basis: Text
    contact: Hertz | None = None
    retention: Retention | None = None

    @model_validator(mode="after")
    def shapes(self):
        if self.jaw_force_min_N > self.jaw_force_max_N:
            raise ValueError("最小夹持力不得大于最大夹持力")
        if self.shape == "flat":
            if self.jaws != "flat_flat" or self.torque_Nmm:
                raise ValueError("平面件只支持双平口且不含绕轴力矩")
            if self.contact is not None and self.contact_width_mm is None:
                raise ValueError("平面件算接触压力须给 contact_width_mm")
            return self
        if self.diameter_min_mm is None or self.diameter_max_mm is None or self.diameter_min_mm > self.diameter_max_mm:
            raise ValueError("圆柱件须给 diameter_min_mm ≤ diameter_max_mm")
        if self.jaws != "flat_flat" and (self.v_angle_deg is None or self.v_face_half_width_mm is None):
            raise ValueError("V 形钳口须给 v_angle_deg 和 v_face_half_width_mm")
        return self


def jaw_contact(q: JawContactInput) -> dict:
    half = math.radians(q.v_angle_deg) / 2 if q.jaws != "flat_flat" else None
    # 单爪力 F 在每个接触处的法向力（相对 F 的倍数）：V 面两处各 1/(2 sin(α/2))
    normals = {"flat_flat": [1.0, 1.0]}.get(q.jaws)
    if half is not None:
        v = [1 / (2 * math.sin(half))] * 2
        normals = v + v if q.jaws == "v_v" else v + [1.0]
    total = math.fsum(normals)
    need = q.safety_factor * q.part_mass_kg * (G + q.accel_m_s2)

    def check(force, demand_N, torque_Nmm):
        capacity = q.friction * total * force
        use = demand_N / capacity if capacity else math.inf
        twist = 0.0
        if torque_Nmm:  # 仅圆柱件：按最小直径
            torque_cap = capacity * q.diameter_min_mm / 2
            twist = torque_Nmm / torque_cap if torque_cap else math.inf
        return capacity, use, twist

    capacity, linear, twist = check(q.jaw_force_min_N, need, q.safety_factor * q.torque_Nmm)
    combined = linear + twist
    out = dict(contacts=len(normals), axial_capacity_N=capacity, required_axial_N=need,
               linear_utilization=linear, torsion_utilization=twist, combined_utilization=combined,
               required_jaw_force_N=combined * q.jaw_force_min_N, holds=combined <= 1)
    if half is not None:
        out["contact_half_spread_mm"] = [d / 2 * math.cos(half) for d in (q.diameter_min_mm, q.diameter_max_mm)]
        # 接触点深度：圆心到 V 顶点 r/sin(α/2)，减去 r·sin(α/2)
        out["contact_height_above_apex_mm"] = [d / 2 * (1 / math.sin(half) - math.sin(half))
                                               for d in (q.diameter_min_mm, q.diameter_max_mm)]
        out["contacts_on_face"] = out["contact_half_spread_mm"][1] + q.edge_margin_mm <= q.v_face_half_width_mm
        out["holds"] = out["holds"] and out["contacts_on_face"]
    if (c := q.contact) is not None:
        normal = max(normals) * q.jaw_force_max_N
        if q.shape == "cylinder":
            compliance = ((1 - c.jaw_poisson ** 2) / (c.jaw_E_GPa * 1000)
                          + (1 - c.part_poisson ** 2) / (c.part_E_GPa * 1000))
            pressure = math.sqrt(normal / q.contact_length_mm / (math.pi * q.diameter_min_mm / 2 * compliance))
        else:
            pressure = normal / (q.contact_length_mm * q.contact_width_mm)
        out.update(contact_pressure_MPa=pressure, pressure_utilization=pressure / c.allowable_MPa,
                   pressure_ok=pressure <= c.allowable_MPa)
    if (r := q.retention) is not None:
        demand = q.safety_factor * q.part_mass_kg * (G + r.stop_accel_m_s2)
        _, use, spin = check(r.residual_jaw_force_N, demand, q.safety_factor * q.torque_Nmm)
        utilization = use + spin if math.isfinite(use + spin) else None
        out["retention"] = dict(combined_utilization=utilization,
                                time_ok=r.guaranteed_hold_s >= r.required_hold_s,
                                holds=utilization is not None and utilization <= 1
                                and r.guaranteed_hold_s >= r.required_hold_s)
    missing = [] if q.contact else ["接触压力与压痕（未给 contact）"]
    if not q.retention:
        missing.append("失压/断电后的保持（未给 retention）")
    return noted(out, ["刚性钳口对称合拢，各接触处摩擦系数相同", "仅沿工件轴向（或夹持面内一个方向）靠摩擦保持",
                       "直线摩擦与扭转摩擦线性叠加（偏保守）"],
                 missing + ["沿合拢方向和 V 口侧向的惯性力", "重心沿轴向偏出接触长度引起的倾覆",
                            "手指强度与变形（用 method/gripper-grip 或结构校核）"])
