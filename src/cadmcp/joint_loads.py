"""Equal-stiffness rigid flange screening at discrete load and motion states.

All vectors are in assembly axes unless explicitly local. Nominal reactions
reproduce the applied wrench. Unknown spin couples are bounded separately.
"""
from __future__ import annotations

import math
from typing import Annotated

from pydantic import Field, model_validator

from .ir.assembly_resolve import apply
from .ir.common import Strict
from .joint_preload import JointPreload, Source, screen_joint_preload
from .part_comparison import MassFrame
from .stepped_joint import _dot, _rigid_matrix, _unit

Scalar = Annotated[float, Field(strict=True, ge=-1e9, le=1e9)]
Vector = tuple[Scalar, Scalar, Scalar]
Row = tuple[Scalar, Scalar, Scalar, Scalar]


class CarriedPart(Strict):
    instance: Source
    referenced_sha256: str = Field(description="装配实际引用的零件文件 SHA-256")
    configuration: Source = Field(description="装配实例实际引用构型")
    frame: MassFrame
    assembly_from_part_mm: tuple[Row, Row, Row, Row]

    @model_validator(mode="after")
    def rigid(self):
        _rigid_matrix(self.assembly_from_part_mm)
        if self.referenced_sha256 != self.frame.sha256 or self.configuration != self.frame.configuration:
            raise ValueError("the assembly reference and measured part must match")
        if (self.frame.mass_kg > 1e9 or max(map(abs, self.frame.center_mm)) > 1e9
                or max(self.frame.inertia_diagonal_kg_m2) > 1e12):
            raise ValueError("mass properties outside supported range")
        return self


def validate_moving_names(parts, moving_instances, states):
    names = [p.instance for p in parts]
    for group in (names, moving_instances, [s.case for s in states]):
        if len({s.strip().casefold() for s in group}) != len(group):
            raise ValueError("duplicate instance or case")
    if set(names) != set(moving_instances):
        raise ValueError("moving instance list does not match measured parts")


def validate_moving_scope(parts, moving_instances, states):
    validate_moving_names(parts, moving_instances, states)
    frames = {}
    for p in parts:
        key = p.referenced_sha256, p.configuration
        if frames.setdefault(key, p.frame) != p.frame:
            raise ValueError("inconsistent mass readings for one file and configuration")


class PointForce(Strict):
    at_mm: Vector
    force_N: Vector


class Rotation(Strict):
    origin_mm: Vector = Field(description="固定轴线上任一点，装配坐标 mm")
    axis: Vector
    speed_rad_s: Scalar
    acceleration_rad_s2: Scalar

    @model_validator(mode="after")
    def unit_axis(self):
        _unit(self.axis)
        return self


class LoadState(Strict):
    case: Source
    design_factor: float = Field(strict=True, ge=1, le=1e4, description="整个同时工况统一乘的系数")
    forces: list[PointForce] = Field(default_factory=list, max_length=128)
    couple_Nmm: Vector = (0., 0., 0.)
    gravity_m_s2: Vector = Field(description="重力加速度向量。无重力时显式填零")
    base_acceleration_m_s2: Vector = (0., 0., 0.)
    rotation: Rotation | None = None


class JointLoadPlan(Strict):
    template: JointPreload = Field(description="一组沉孔和工艺输入，loads 留空，自动分配的结果仅供试算")
    parts: list[CarriedPart] = Field(max_length=64, description="经过本接合面传力的部件。纯外力分析填空列表")
    states: list[LoadState] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def compatible(self):
        sites = self.template.joint.sites
        if self.template.loads:
            raise ValueError("provide simultaneous loads in states, leave template.loads empty")
        if len({s.case.strip().casefold() for s in self.states}) != len(self.states):
            raise ValueError("load cases must be distinct")
        ids = {p.instance for p in self.parts}
        if len(ids) != len(self.parts) or sites[0].tap in ids or (ids and sites[0].plate not in ids):
            raise ValueError("include the carried plate once and exclude its tapped support")
        if not self.parts and any(s.rotation or any(s.gravity_m_s2+s.base_acceleration_m_s2) for s in self.states):
            raise ValueError("mass loads require measured carried parts")
        if len(sites) < 3:
            raise ValueError("at least three non-collinear sites required")
        for site in sites:
            if math.dist(site.inward, sites[0].inward) > 1e-9:
                raise ValueError("split joints with different directions")
        return self


def _cross(a, b):
    return tuple(a[i-2]*b[i-1]-a[i-1]*b[i-2] for i in range(3))


def _scale(v, k):
    return tuple(x*k for x in v)


def _sub(a, b):
    return tuple(x-y for x, y in zip(a, b, strict=True))


def _sum(rows):
    return tuple(math.fsum(col) for col in zip((0., 0., 0.), *rows, strict=True))


def _unit_vector(v):
    return _scale(v, 1/math.hypot(*v))


def _wrench(state, parts, center):
    forces = [p.force_N for p in state.forces]
    moments = [state.couple_Nmm]+[_cross(_sub(p.at_mm, center), p.force_N) for p in state.forces]
    uncertainty = 0.
    for p in parts:
        acc = [state.base_acceleration_m_s2]
        if rot := state.rotation:
            arm = _scale(_sub(p["center_mm"], rot.origin_mm), .001)
            tangent = _cross(_unit_vector(rot.axis), arm)
            acc.extend([_scale(tangent, rot.acceleration_rad_s2),
                        _scale(_cross(_unit_vector(rot.axis), tangent), rot.speed_rad_s**2)])
            # For any axis, ||I|| <= trace(I)/2 = integral |r|² dm.
            # Bound both I alpha and omega x (I omega) without guessing products.
            uncertainty += 1000*p["inertia_bound_kg_m2"]*(abs(rot.acceleration_rad_s2)+rot.speed_rad_s**2)
        force = _scale(_sub(state.gravity_m_s2, _sum(acc)), p["mass_kg"])
        forces.append(force)
        moments.append(_cross(_sub(p["center_mm"], center), force))
    k = state.design_factor
    return _scale(_sum(forces), k), _scale(_sum(moments), k), k*uncertainty


def distribute_loads(points, outward, states, parts, *, include_compression=False):
    """Equal stiffness at assembly-frame points on the load-transfer plane."""
    count = len(points)
    if count < 3:
        raise ValueError("at least three non-collinear sites required")
    center = _scale(_sum(points), 1/count)
    normal = _unit_vector(outward)
    seed = (1., 0., 0.) if abs(normal[0]) < .9 else (0., 1., 0.)
    u = _unit_vector(_cross(normal, seed))
    v = _cross(normal, u)
    arms = [_sub(point, center) for point in points]
    if max(abs(_dot(r, normal)) for r in arms) > 1e-7:
        raise ValueError("mounting sites must be coplanar")
    xy = [(_dot(r, u), _dot(r, v)) for r in arms]
    xx = math.fsum(x*x for x, y in xy)
    yy = math.fsum(y*y for x, y in xy)
    xy_sum = math.fsum(x*y for x, y in xy)
    polar = xx+yy
    det = xx*yy-xy_sum*xy_sum
    if det <= 1e-9*polar**2:
        raise ValueError("collinear or ill-conditioned mounting pattern")
    cases, loads = [], []
    for state in states:
        force, moment, bound = _wrench(state, parts, center)
        mx, my, mz = (_dot(moment, axis) for axis in (u, v, normal))
        rows, forces, moments = [], [], []
        for index, (arm, (x, y)) in enumerate(zip(arms, xy, strict=True)):
            # Solve sum(y*N) = Mx, sum(-x*N) = My, including product of area.
            cx, cy = (xx*y-xy_sum*x)/det, (xy_sum*y-yy*x)/det
            axial = _dot(force, normal)/count + cx*mx + cy*my
            tx, ty = _dot(force, u)/count-mz*y/polar, _dot(force, v)/count+mz*x/polar
            f = _sum([_scale(u, tx), _scale(v, ty), _scale(normal, axial)])
            forces.append(f)
            moments.append(_cross(arm, f))
            rows.append(dict(site=index, force_N=f, axial_N=axial, shear_N=math.hypot(tx, ty),
                             opening_bound_N=max(0., axial+bound*math.hypot(cx, cy)),
                             transverse_bound_N=math.hypot(tx, ty)+bound*math.hypot(x, y)/polar))
            if include_compression:
                rows[-1]["compression_bound_N"] = max(0., -axial+bound*math.hypot(cx, cy))
        f_err, m_err = math.dist(_sum(forces), force), math.dist(_sum(moments), moment)
        if f_err > 1e-7*max(1., math.hypot(*force)) or m_err > 1e-7*max(1., math.hypot(*moment)):
            raise ValueError("force or moment equilibrium residual too large")
        peak = max(rows, key=lambda r: r["opening_bound_N"])
        shear = max(rows, key=lambda r: r["transverse_bound_N"])
        load = dict(case=state.case, opening_N=peak["opening_bound_N"], transverse_N=shear["transverse_bound_N"])
        if load["opening_N"] or load["transverse_N"]:
            loads.append(load)
        cases.append(dict(case=state.case, force_N=force, moment_Nmm=moment, spin_bound_Nmm=bound,
                          force_residual_N=f_err, moment_residual_Nmm=m_err, sites=rows, envelope=load,
                          opening_site=peak["site"] if load["opening_N"] else None,
                          shear_site=shear["site"] if load["transverse_N"] else None))
    return dict(center_mm=center, outward=normal, cases=cases,
                not_screened=[c["case"] for c in cases if c["opening_site"] is None and c["shear_site"] is None]), loads


def carried_frames(parts):
    return [dict(instance=p.instance, sha256=p.frame.sha256, configuration=p.frame.configuration,
                  center_mm=apply(p.assembly_from_part_mm, tuple(p.frame.center_mm)),
                  mass_kg=p.frame.mass_kg, inertia_bound_kg_m2=math.fsum(p.frame.inertia_diagonal_kg_m2)/2)
             for p in parts]


def plan_joint_loads(request: JointLoadPlan) -> dict:
    sites = request.template.joint.sites
    parts = carried_frames(request.parts)
    distribution, loads = distribute_loads([s.entry_mm for s in sites], _scale(sites[0].inward, -1),
                                          request.states, parts)
    params = request.template.model_dump(mode="json")
    params.update(loads=loads, evidence="trial")
    report = screen_joint_preload(JointPreload.model_validate(params))
    return dict(status="trial_only", production_release=False, **distribution, parts=parts, preload=report,
                pending=["load_path", "actual_stiffness_and_contact", "prying_and_fatigue",
                         "motion_extremes", "compression_and_bearing", "retention"])
