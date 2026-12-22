"""Equal-stiffness trial for a moving wrench on one straight row of fasteners."""
from decimal import Decimal
from fractions import Fraction
import math

from pydantic import Field

from .ir.common import Strict
from .joint_loads import Vector
from .joint_preload import JointLoad, Source


class RailAction(Strict):
    case: Source
    force_N: Vector = Field(description="滑块传给轨条的合力，按支承板局部 XYZ，正 Z 拉开")
    at_mm: Vector = Field(description="相对于滑块纵向中点、孔排中心线与安装面的作用点偏移")
    couple_Nmm: Vector = Field(description="独立力偶，不含作用点偏心矩")
    design_factor: float = Field(strict=True, ge=1, le=1e4)


class RailLoads(Strict):
    basis: Source
    position_error_mm: float = Field(strict=True, ge=0, le=1e6)
    actions: list[RailAction] = Field(min_length=1, max_length=64)


def _q(x):
    return Fraction(str(x))


def _bound(square):
    value = float((Decimal(square.numerator)/Decimal(square.denominator)).sqrt())
    while _q(value)**2 < square:
        value = math.nextafter(value, math.inf)
    return value


def distribute_rail_loads(spec, sites, layout):
    """Work travel only. Each site force is affine in position, its norm convex."""
    if len(sites) < 2 or len({s.entry_mm[1:] for s in sites}) != 1 or any(
            s.inward != (0., 0., -1.) for s in sites):
        raise ValueError("rail loads require a top-mounted straight row along support X")
    error = _q(spec.position_error_mm)
    if error < _q(layout["request"]["budget"]["guide_error_mm"]):
        raise ValueError("load position error must cover the guide error")
    if len({a.case.strip().casefold() for a in spec.actions}) != len(spec.actions):
        raise ValueError("rail action names must be unique")
    trial = layout["trial"]
    center = sum(map(_q, trial["support_mm"]))/2
    carriage = sum(map(_q, trial["transfer"]["traverse"]["drive"]["carriage_mm"]))/2
    lo, hi = map(_q, layout["target_offsets_mm"])
    offsets = (lo-error, hi+error)
    n = len(sites)
    xs = [_q(s.entry_mm[0]) for s in sites]
    mean = sum(xs)/n
    arms = [x-mean for x in xs]
    inertia = sum(x*x for x in arms)
    if len(set(xs)) != n:
        raise ValueError("rail stations must be distinct")
    cases, loads = [], []
    for action in spec.actions:
        k = _q(action.design_factor)
        fx, fy, fz = (k*_q(f) for f in action.force_N)
        cx, cy, cz = (k*_q(m) for m in action.couple_Nmm)
        dx, y, z = map(_q, action.at_mm)
        if cx+y*fz-z*fy:
            raise ValueError("a single row cannot resolve roll about rail X")
        ends, opening, shear = [], [], []
        for offset in offsets:
            x = center-carriage-offset+dx-mean
            my, mz = cy+z*fx-x*fz, cz+x*fy-y*fx
            rows = []
            for i, arm in enumerate(arms):
                tx, ty = fx/n, fy/n + mz*arm/inertia
                normal = fz/n - my*arm/inertia
                rows.append([float(tx), float(ty), float(normal)])
                opening.append((max(0, normal), i, offset))
                shear.append((tx*tx+ty*ty, i, offset))
            ends.append(dict(offset_mm=float(offset), arm_mm=float(x),
                             moment_Nmm=[0., float(my), float(mz)], site_forces_N=rows))
        pull, ip, op = max(opening, key=lambda t: t[0])
        lateral, it, ot = max(shear, key=lambda t: t[0])
        if not (pull or lateral):
            raise ValueError("pure compression or zero load requires separate bearing review")
        load = JointLoad(case=action.case, opening_N=_bound(pull*pull), transverse_N=_bound(lateral))
        loads.append(load)
        cases.append(dict(case=action.case, ends=ends, envelope=load.model_dump(),
                          opening_site=ip if pull else None, opening_offset_mm=float(op) if pull else None,
                          shear_site=it if lateral else None, shear_offset_mm=float(ot) if lateral else None))
    return loads, dict(status="trial_only", production_release=False, basis=spec.basis,
                       scope="working_travel", centroid_mm=[float(mean), *sites[0].entry_mm[1:]],
                       cases=cases, pending=["load_path", "rail_flexibility", "contact_pressure", "native_review"])
