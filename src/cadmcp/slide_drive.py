"""Inverse force balance and robust drive-line screening for one translating guide."""
from __future__ import annotations

from fractions import Fraction

from pydantic import Field, model_validator

from .ir.common import Strict
from .guide_screw_check import RouteExport
from .joint_loads import PointForce, Scalar, Vector, _cross, _scale, _sub, _sum
from .joint_preload import Source
from .moving_mass import MovingMass, prepare_moving_mass
from .rail_loads import _q

Pair = tuple[Scalar, Scalar]


class DriveContact(Strict):
    """Trial circular footprint on the positive X extreme face of one moving leaf."""
    instance: Source
    export: RouteExport
    diameter_mm: float = Field(strict=True, gt=0, le=1e6)
    backing_mm: float = Field(strict=True, gt=0, le=1e6)


class DriveState(Strict):
    case: Source
    acceleration_x_m_s2: Scalar
    drag_x_N: Scalar = Field(description="导轨对随动组的轴向有符号力，作用线通过随动系原点")
    external: list[PointForce] = Field(max_length=128, description="外力，不含驱动、导轨反力、自重和惯性")
    couple_Nmm: Vector


class SlideDrive(Strict):
    basis: Source
    moving: MovingMass
    gravity_m_s2: Vector
    states: list[DriveState] = Field(min_length=1, max_length=64)
    difference_from: Source | None = Field(None, description="可选同姿态同加速度基准，仅求其余工况相对增量")
    y_mm: Pair
    z_mm: Pair
    offset_error_mm: float = Field(strict=True, ge=0, le=1e6, description="驱动线在 Y、Z 各方向的最大绝对位置偏差")
    compare_yz_mm: list[Pair] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def scope(self):
        if self.y_mm[0] > self.y_mm[1] or self.z_mm[0] > self.z_mm[1]:
            raise ValueError("reversed drive-line interval")
        if len({s.case.strip().casefold() for s in self.states}) != len(self.states):
            raise ValueError("duplicate load case")
        if self.difference_from is not None:
            if len(self.states) < 2 or self.difference_from not in {s.case for s in self.states}:
                raise ValueError("missing comparison case or reference")
            if len({s.acceleration_x_m_s2 for s in self.states}) != 1:
                raise ValueError("incremental balance requires identical acceleration")
        return self


def _minimum(lines, interval, error):
    """Minimise max_i |a_i+b_i*u| + |b_i|*error on a closed interval.

    At peak t each nonconstant line gives a centre and radius t/|b|-error.
    All intervals meet iff each pair meets and each meets the layout range.
    """
    low, high = map(_q, interval)
    peak = Fraction(0)
    cones = []
    for a, b in lines:
        if not b:
            peak = max(peak, abs(a))
            continue
        center, inverse = -a/b, 1/abs(b)
        peak = max(peak, (error+max(0, low-center, center-high))/inverse)
        for other, inv in cones:
            peak = max(peak, (abs(center-other)+2*error)/(inverse+inv))
        cones.append((center, inverse))
    for center, inverse in cones:
        radius = peak*inverse-error
        low, high = max(low, center-radius), min(high, center+radius)
    return (low+high)/2, dict(min_peak_Nmm=float(peak), interval_mm=[float(low), float(high)])


def _balance(state, body, center):
    # Effective body load includes gravity and the inertia force at the mass center.
    force = _sum([body, *(p.force_N for p in state.external)])
    moment = _sum([_cross(center, body), state.couple_Nmm,
                   *(_cross(p.at_mm, p.force_N) for p in state.external)])
    return force, moment, state.drag_x_N


def _layout(request, states):
    rows = []
    for case, (force, moment, drag) in states.items():
        fx, fy, fz = map(_q, force)
        mx, my, mz = map(_q, moment)
        drive = -fx-_q(drag)
        rows.append((case, drive, (fx+drive, fy, fz), (mx, my, mz)))
    error = _q(request.offset_error_mm)
    y, about_z = _minimum([(m[2], -d) for _, d, _, m in rows], request.y_mm, error)
    z, about_y = _minimum([(m[1], d) for _, d, _, m in rows], request.z_mm, error)

    def evaluate(u, v):
        cases = []
        for case, d, load, (mx, my, mz) in rows:
            # Drive is parallel to X, so it cannot mitigate roll about X.
            nominal = (mx, my+v*d, mz-u*d)
            bound = (abs(mx), abs(nominal[1])+error*abs(d), abs(nominal[2])+error*abs(d))
            cases.append(dict(case=case, drive_x_N=float(d), on_rail_N=list(map(float, load)),
                              on_rail_Nmm=list(map(float, nominal)), abs_bound_Nmm=list(map(float, bound))))
        return dict(yz_mm=[float(u), float(v)], cases=cases,
                    peak_abs_Nmm=[max(c["abs_bound_Nmm"][i] for c in cases) for i in range(3)])

    return dict(about_y=about_y, about_z=about_z, minimum=evaluate(y, z),
                comparisons=[evaluate(_q(u), _q(v)) for u, v in request.compare_yz_mm])


def plan_slide_drive(request: SlideDrive) -> dict:
    mass = prepare_moving_mass(request.moving)
    result = dict(status="hold", production_release=False, actuation_authorized=False, load_verified=False,
                  basis=request.basis, moving=mass, absolute=None, increment=None,
                  pending=["load_cases", "guide_rating_and_life", "drive_interface", "travel_and_safety"])
    if request.difference_from is not None:
        # Same assembly pose and acceleration: mass, gravity and inertia cancel.
        zero = (0., 0., 0.)
        loads = {s.case: _balance(s, zero, zero) for s in request.states}
        force, moment, drag = loads.pop(request.difference_from)
        changes = {k: (_sub(f, force), _sub(m, moment), r-drag) for k, (f, m, r) in loads.items()}
        result["increment"] = dict(reference=request.difference_from, **_layout(request, changes))
    if mass["status"] == "review_only":
        loads = {}
        for state in request.states:
            net = _sub(request.gravity_m_s2, (state.acceleration_x_m_s2, 0., 0.))
            loads[state.case] = _balance(state, _scale(net, mass["mass_kg"]), mass["center_mm"])
        result.update(status="trial_only", absolute=_layout(request, loads))
    else:
        result["pending"].append("mass_review")
    return result
