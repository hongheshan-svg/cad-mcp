"""Fixed-axis rigid load at the output shaft, with bounded unknown products of inertia."""
from __future__ import annotations

import math

from pydantic import Field, model_validator

from .ir.assembly_resolve import apply
from .ir.common import Strict
from .joint_loads import CarriedPart, Scalar, Vector, _cross, _scale, _sub, _unit_vector, validate_moving_scope
from .joint_preload import Source
from .stepped_joint import _dot, _unit


class DriveState(Strict):
    case: Source
    angle_rad: Scalar = Field(description="相对于输入装配位姿绕固定轴的转角，右手为正")
    speed_rad_s: Scalar
    acceleration_rad_s2: Scalar
    external_torque_Nm: Scalar = Field(description="除重力外作用在负载上的轴向合力矩，沿轴为正，不含驱动力矩")


class RotaryDrive(Strict):
    basis: Source
    origin_mm: Vector
    axis: Vector
    gravity_m_s2: Vector
    moving_instances: list[Source] = Field(min_length=1, max_length=2000,
                                           description="从装配独立确认的全部随动实例路径，每个实例一项")
    parts: list[CarriedPart] = Field(min_length=1, max_length=2000)
    states: list[DriveState] = Field(max_length=512, description="缺少运动依据时传空列表，只算质量、惯量与重力矩幅值")

    @model_validator(mode="after")
    def check_scope(self):
        _unit(self.axis)
        validate_moving_scope(self.parts, self.moving_instances, self.states)
        return self


def _centroid_interval(diag, direction):
    # Q = integral r r^T dm, I = tr(Q) Id - Q. Cauchy bounds each unknown Qij.
    trace_q = math.fsum(diag) / 2
    weighted = [abs(x)*math.sqrt(max(0., trace_q-i)) for x, i in zip(direction, diag)]
    nominal = math.fsum(i*x*x for x, i in zip(direction, diag))
    error = 2*math.fsum(weighted[i]*weighted[i-1] for i in range(3))
    if not error:
        return nominal, nominal
    lower = max(0., nominal-error)
    return lower, max(lower, min(trace_q, nominal+error))


def plan_rotary_drive(request: RotaryDrive) -> dict:
    axis = _unit_vector(request.axis)
    rows = []
    for p in request.parts:
        pose = p.assembly_from_part_mm
        center = apply(pose, p.frame.center_mm)
        arm = _scale(_sub(center, request.origin_mm), .001)
        radius = math.hypot(*_cross(axis, arm))
        local = _unit_vector(tuple(_dot(axis, col) for col in list(zip(*pose))[:3]))
        low, high = _centroid_interval(p.frame.inertia_diagonal_kg_m2, local)
        offset = p.frame.mass_kg*radius**2
        rows.append(dict(instance=p.instance, sha256=p.referenced_sha256, configuration=p.configuration,
                         center_mm=center, mass_kg=p.frame.mass_kg, radius_mm=radius*1000,
                         centroid_kg_m2=[low, high], parallel_axis_kg_m2=offset,
                         inertia_kg_m2=[offset+low, offset+high]))
    mass = math.fsum(r["mass_kg"] for r in rows)
    center = tuple(math.fsum(r["mass_kg"]*r["center_mm"][i] for r in rows)/mass for i in range(3))
    inertia = [math.fsum(r["inertia_kg_m2"][i] for r in rows) for i in range(2)]
    # Along the fixed shaft, the axial component of the arm contributes no gravity torque.
    first = _scale(_sub(center, request.origin_mm), .001*mass)
    tangent = _cross(axis, first)
    cosine = _dot(tangent, request.gravity_m_s2)
    sine = _dot(_cross(axis, tangent), request.gravity_m_s2)
    cases = []
    for s in request.states:
        gravity = cosine*math.cos(s.angle_rad)+sine*math.sin(s.angle_rad)
        torque = sorted(j*s.acceleration_rad_s2-gravity-s.external_torque_Nm for j in inertia)
        cases.append(dict(case=s.case, gravity_Nm=gravity, drive_Nm=torque,
                          mechanical_power_W=sorted(t*s.speed_rad_s for t in torque),
                          kinetic_energy_J=[.5*j*s.speed_rad_s**2 for j in inertia]))
    return dict(status="trial_only" if cases else "inertia_only", production_release=False,
                basis=request.basis, mass_kg=mass, center_mm=center, inertia_kg_m2=inertia,
                gravity_amplitude_Nm=math.hypot(cosine, sine), parts=rows, cases=cases,
                sampled_abs_torque_upper_Nm=max((abs(t) for c in cases for t in c["drive_Nm"]), default=None))
