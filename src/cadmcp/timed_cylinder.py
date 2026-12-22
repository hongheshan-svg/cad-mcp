"""Budget a direct-acting out-and-back cylinder against source-bound station phases."""
from fractions import Fraction
from math import ceil, isqrt
from typing import Annotated, Literal

from pydantic import Field, StrictInt, model_validator

from .drawing_delivery import Digest, Label
from .guided_axis import _Input
from .pneumatic_candidates import Candidate, Demand, compare_duties
from .pneumatic_screen import screen
from .selection_order import Priorities, shortlist

_Pos = Annotated[float, Field(gt=0, le=1e7)]
_Nonnegative = Annotated[float, Field(ge=0, le=1e7)]


class TravelLoad(_Input):
    mass_kg: _Pos = Field(description="该方向外部运动质量上界，含随动工装，不含缸内运动质量")
    resistance_N: _Nonnegative = Field(description="导向摩擦及其他外力绝对值上界，不含重力和缸内损失")


class CylinderVisit(_Input):
    anchor: Label
    phase: Literal["operation", "unload", "load", "return"]
    other_ms: StrictInt = Field(ge=0, le=10**9, description="本段其余动作、响应、停留、稳定等预留总和")
    extend: TravelLoad
    retract: TravelLoad


class CylinderNeck(_Input):
    basis: Label
    native_sha256: Digest | None = None
    configuration: Label | None = None
    pilot_min_mm: _Pos
    pilot_max_mm: _Pos
    shoulder_max_mm: _Pos
    flats_max_mm: _Pos
    flats_length_min_mm: _Pos
    pilot_length_min_mm: _Pos
    projection_required_mm: _Pos = Field(description="座底背面所需最小外伸，含锁母和不完整牙预留")

    @model_validator(mode="after")
    def valid_dimensions(self):
        if not self.pilot_min_mm <= self.pilot_max_mm < self.flats_max_mm <= self.shoulder_max_mm:
            raise ValueError("check neck pilot, shoulder flats and shoulder diameter")
        if bool(self.native_sha256) != bool(self.configuration):
            raise ValueError("provide both native identity and configuration")
        return self


class TimedCandidate(Candidate):
    limits_source: Label
    internal_moving_kg: _Nonnegative
    peak_limit_mm_s: _Pos
    kinetic_limit_J: _Pos = Field(description="本工况允许的运动动能上界，不能由气缸速度上限推断")
    retention_source: Label | None = Field(default=None, description="垂直轴失能防坠复核依据")
    neck: CylinderNeck | None = None


class TimedCylinder(_Input):
    occurrence: Label
    basis: Label
    evidence: Literal["trial", "documented"]
    extension: Literal["up", "down", "horizontal"]
    travel_mm: _Pos
    reserve_mm: _Nonnegative
    supply_min_MPa: _Pos
    exhaust_max_MPa: _Nonnegative
    force_factor: float = Field(ge=1, le=1e4)
    ramp_permille: StrictInt = Field(ge=1, le=500, description="单边加速或减速占该单程时间的千分比")
    visits: list[CylinderVisit] = Field(min_length=1, max_length=64)
    candidates: list[TimedCandidate] = Field(min_length=1, max_length=24)


def _q(x):
    return Fraction(str(x))


def _ceil_root(x):
    # Round only once, upwards to an integral millisecond.
    root = isqrt(x.numerator // x.denominator)
    return root + int(root*root < x)


def _leg(axis, model, load, available):
    mass = _q(load.mass_kg) + _q(model.internal_moving_kg)
    weight = mass * _q(9.80665)
    # Never credit gravity or guide friction for braking. Include both
    # directions on every leg, even when only one side carries the part.
    static = {k: _q(load.resistance_N) + (weight if axis.extension == direction else 0)
              for k, direction in (("push", "up"), ("pull", "down"))}
    factor = _q(axis.force_factor)
    headroom = {k: _q(available[k+"_N"])/factor - static[k] for k in static}
    failed = [k for k, f in headroom.items() if f <= 0]
    if failed:
        return dict(insufficient_force=failed, minimum_ms=None)
    # Symmetric trapezoid (triangle at 500 permille). For t in ms,
    # peak speed = v/t mm/s and acceleration = v/(r*t²) m/s².
    ramp = Fraction(axis.ramp_permille, 1000)
    v = 1000*_q(axis.travel_mm)/(1-ramp)
    limits = dict(speed=ceil(v/_q(model.peak_limit_mm_s)),
                  kinetic=_ceil_root(mass*v*v/(2_000_000*_q(model.kinetic_limit_J))))
    for k, force in headroom.items():
        limits[k] = _ceil_root(mass*v/(ramp*force))
    t = max(limits.values())
    speed = v/t
    accel = speed/(ramp*t)
    required = {k: float(factor*(f+mass*accel)) for k, f in static.items()}
    return dict(minimum_ms=t, limits_ms=limits, controlling=[k for k, n in limits.items() if n == t],
                peak_mm_s=float(speed), acceleration_m_s2=float(accel),
                kinetic_J=float(mass*speed**2/2_000_000), required_N=required)


def _candidate(axis, model, slots):
    base = dict(occurrence=axis.occurrence, duty_source=axis.basis,
                supply_min_MPa=axis.supply_min_MPa, exhaust_max_MPa=axis.exhaust_max_MPa,
                required_stroke_mm=float(_q(axis.travel_mm)+_q(axis.reserve_mm)))
    candidate = Candidate.model_validate(model.model_dump(include=set(Candidate.model_fields)))
    fields = candidate.model_dump(include={"model", "geometry_source", "push_area_mm2", "pull_area_mm2",
                                         "usable_stroke_mm", "push_loss_N", "pull_loss_N"})
    check = screen(dict(base, **fields))
    issues, visits, demands = [], [], []
    row = dict(model=model.model, visits=visits, issues=issues, available=check["available"],
               stroke_margin_mm=check["margins"].get("stroke_mm"))
    if axis.extension != "horizontal" and not model.retention_source:
        issues.append("retention_unverified")
    if check["deficits"]:
        issues.append("stroke_deficit")
    if len(check["available"]) != 2:
        issues.append("missing_force_inputs")
        row["missing"] = [k for k in check["missing"] if not k.startswith("required_")]
        return row, None
    for visit, budget in zip(axis.visits, slots, strict=True):
        legs = {k: _leg(axis, model, getattr(visit, k), check["available"]) for k in ("extend", "retract")}
        item = dict(anchor=visit.anchor, phase=visit.phase, budget_ms=budget, other_ms=visit.other_ms, **legs)
        visits.append(item)
        if any(leg["minimum_ms"] is None for leg in legs.values()):
            issues.append("insufficient_force")
            continue
        required = visit.other_ms + sum(leg["minimum_ms"] for leg in legs.values())
        item.update(required_ms=required, margin_ms=budget-required)
        if required > budget:
            issues.append("phase_overrun")
        demands.append(Demand(**base, **{"required_"+k+"_N": max(v["required_N"][k] for v in legs.values())
                                         for k in ("push", "pull")}))
    if len(demands) != len(visits):
        return row, None
    duty = compare_duties(demands, [candidate])["candidates"][0]
    row.update(margins=duty["margins"], missing=duty["missing"], rejected_reviews=duty["failed_reviews"])
    if duty["status"] == "rejected":
        issues.append("duty_rejected")
    if set(duty["missing"]) - {"cost_cny", "cost_source"}:
        issues.append("missing_evidence")
    if issues:
        return row, None

    def rank(review):
        return int(review.verdict != "preferred")

    return row, Priorities(rank(candidate.safety_review), candidate.cost_cny if candidate.cost_source else None,
                           rank(candidate.manufacturing_review), rank(candidate.installation_review))


def screen_station_axes(spec, positions):
    axes = {}
    used = set()
    for axis in spec.actuators:
        if axis.occurrence in axes:
            raise ValueError("duplicate actuator occurrence")
        anchors = {op.anchor: op.duration_ms for op in spec.operations if axis.occurrence in op.resources}
        if not anchors or anchors.keys() != {v.anchor for v in axis.visits}:
            raise ValueError("cover exactly all operations using this actuator")
        slots = []
        for v in axis.visits:
            # Each phase carries its own reserve for other mechanisms. Do
            # not give the same phase to two drives as if each had it all.
            if (v.anchor, v.phase) in used:
                raise ValueError("only one timed round trip per operation phase")
            used.add((v.anchor, v.phase))
            if spec.bank and spec.bank.operation_anchor == v.anchor:
                if v.phase == "operation":
                    raise ValueError("bind bank actuator to unload, load or return")
                slots.append(min(getattr(c, v.phase+"_ms") for c in spec.bank.cases))
            elif v.phase == "operation":
                slots.append(anchors[v.anchor])
            else:
                raise ValueError("only bank operations have handler phases")
        results, scores = [], {}
        if len({m.model.casefold() for m in axis.candidates}) != len(axis.candidates):
            raise ValueError("duplicate timed actuator model")
        for model in axis.candidates:
            row, score = _candidate(axis, model, slots)
            row["issues"] = list(dict.fromkeys(row["issues"]))
            results.append(row)
            if score is not None and axis.evidence == "documented":
                scores[model.model] = score
        axes[axis.occurrence] = dict(station=positions[next(iter(anchors))], candidates=results,
                                    comparison=shortlist(scores, cost_field="cost_cny"), status="hold",
                                    pending=["flow_and_valve_response", "braking_and_stops", "guidance_and_buckling",
                                             "loss_of_power", "physical_validation"],
                                    purchase_authorized=False, motion_authorized=False, production_release=False)
    return axes
