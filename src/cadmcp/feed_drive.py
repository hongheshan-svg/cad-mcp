"""Screen one common pull drive for two axial stop pins. No load sharing credit."""
import math
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .feed_index import FeedIndex
from .grip_drive import Nonnegative, Positive, _q, _up, _upper_root
from .ir.common import Strict
from .jaw_pickup import Coordinate, Length


class FeedLoad(Strict):
    push_N: Nonnegative = Field(description="整列沿 +Z 的推力上界，含坡度等持续外载")
    queue_mass_kg: Positive = Field(description="所有可能随动件合计质量上界")
    accel_mm_s2: Nonnegative = Field(description="含制停的整列加速度绝对值上界")
    impact_N: Nonnegative = Field(description="追撞、闭隙等附加峰值力上界")


class PassiveHold(Strict):
    basis: Label = Field(description="失源即刻生效、持续锁住两销且不依赖工作源的依据")
    evidence: Literal["trial", "documented"]
    hold_N: Nonnegative
    duration_ms: Nonnegative


class FeedCandidate(Strict):
    basis: Label = Field(description="同一安装、供能下限、速度、行程、带侧载条件下的能力依据")
    evidence: Literal["trial", "documented"]
    stroke_mm: Length = Field(description="可限位到核定行程的最大可用行程")
    pull_N: Nonnegative = Field(description="共同驱动同时拔两销的全程可用力下界")
    radial_limit_N: Nonnegative | None = Field(default=None, description="单销导向允许径向载荷")
    moment_limit_Nmm: Nonnegative | None = Field(default=None, description="单销支承根部允许弯矩")
    loss: PassiveHold | None = None


class FeedDrive(Strict):
    basis: Label = Field(description="后件两侧外圆弧登记、受力方向、材料、误差分配及各载荷上界依据")
    arc_half_pitch_mm: Length = Field(description="圆弧中心相对销组对称面的 Y 偏距")
    arc_z_mm: Coordinate = Field(description="后件初态圆弧中心 Z，外侧向 +Z 迎销")
    arc_radius_mm: Length
    arc_span_x_mm: tuple[Coordinate, Coordinate] = Field(description="两圆弧共有的连续 X 区间")
    overhang_mm: Length = Field(description="带载全过程支承至接触点的最大悬臂长")
    diameter_loss_mm: Nonnegative = Field(description="销直径最大绝对偏差，含磨损")
    static_error_mm: Nonnegative = Field(description="除直径偏差与销挠度外所有相对径向误差上界")
    elastic_modulus_mpa: Positive = Field(ge=1e-6)
    shear_modulus_mpa: Positive = Field(ge=1e-6)
    shear_factor: float = Field(strict=True, ge=1e-6, le=1, allow_inf_nan=False,
                                description="有效剪切面积与圆截面积之比的下界")
    allowable_mpa: Positive | None = Field(default=None, description="销材料许用等效应力")
    factor: float = Field(strict=True, gt=1, le=100, allow_inf_nan=False)
    friction_max: Nonnegative = Field(description="销与工件接触摩擦系数上界")
    pull_resistance_N: Nonnegative = Field(description="另计两销和驱动机构重力、惯性、导向摩擦等总阻力")
    loss_axial_N: Nonnegative = Field(description="失源时促使两销退出的其他轴向总外力上界")
    loss_required_ms: Positive = Field(description="失源至独立接管的最长时间")
    cases: dict[Label, FeedLoad] = Field(min_length=1, max_length=24)
    candidates: dict[Label, FeedCandidate] = Field(min_length=1, max_length=24)

    @model_validator(mode="after")
    def check_inputs(self):
        if self.arc_span_x_mm[0] >= self.arc_span_x_mm[1]:
            raise ValueError("expected increasing contact arc extent")
        for group in (self.cases, self.candidates):
            if len({name.casefold() for name in group}) < len(group):
                raise ValueError("ambiguous identifiers")
        return self


def _checked_pin(indexing, gate):
    if not isinstance(gate, dict) or gate.get("issues") != []:
        raise ValueError("require a clear geometry gate")
    pin = next((p for p in indexing.pins if p.model_dump(mode="json") == gate.get("pin")), None)
    gaps, probes = gate.get("insertion_gaps_mm"), gate.get("probe_overlap_mm3")

    def above(values, limit):
        return all(type(v) in (int, float) and math.isfinite(v) and v > limit for v in values.values())

    if (pin is None or not isinstance(gaps, dict) or not {"Product", "Rear"} <= gaps.keys()
            or not above(gaps, indexing.running_gap_mm+1e-6)
            or not isinstance(probes, dict) or set(probes) != {"PinL", "PinR"}
            or not above(probes, 1e-6)):
        raise ValueError("unmatched pin or missing geometry witnesses")
    return pin


def _contact(q, idx, pin, rear_gap):
    e, r = _q(idx.pin_error_mm), _q(pin.diameter_mm)/2
    radius = _q(q.arc_radius_mm)+r
    offset = _q(pin.half_pitch_mm)-_q(q.arc_half_pitch_mm)
    dz = _q(pin.z_mm)-_q(q.arc_z_mm)
    lo, hi = map(_q, q.arc_span_x_mm)
    tip = _q(idx.pin_tip_x_mm)
    overlap = min(hi, tip+_q(idx.pin_length_mm)-e)-max(lo, tip+e)
    problems = []
    if overlap <= 0 or tip-e+_q(idx.retract_mm) <= hi:
        problems.append("engagement_or_retraction")
    if 2*r-_q(q.diameter_loss_mm) < _q(.001):
        problems.append("pin_section")
    if offset < e or dz <= _q(idx.max_follow_mm) or offset+e >= radius-e:
        problems.append("outside_leading_arc")
    if problems:
        return {}, problems
    # Match the expanded insertion and eroded stop probes used by FeedIndex.
    gap = _q(idx.running_gap_mm)
    # If another face is closer, the proposed arc cannot be identified by
    # the clearance witness. A matching distance alone cannot prove its span.
    predicted = math.hypot(offset, dz)-float(radius+e)
    if abs(predicted-rear_gap) > 1e-6:
        problems.append("arc_registration")
    if offset**2+dz**2 <= (radius+e+gap)**2:
        problems.append("arc_insertion")
    if offset**2+(dz-_q(idx.max_follow_mm))**2 >= (radius-e)**2:
        problems.append("arc_restraint")
    # Independently bound lateral misregistration and radius loss. Round
    # cosine down to keep the available forward reaction conservative.
    sine = (offset+e)/(radius-e)
    cos2 = 1-sine**2
    cosine = cos2/_upper_root(cos2)
    eta = -_up(_q(q.friction_max)*sine-cosine)
    if eta <= 0:
        problems.append("unbounded_contact_force")
    return dict(engagement_mm=float(overlap), predicted_gap_mm=predicted, measured_gap_mm=rear_gap,
                sin_max=float(sine), cos_min=float(cosine),
                reaction_factor_min=float(eta)), problems


def _load(q, idx, pin, arc, case):
    factor, mu = _q(q.factor), _q(q.friction_max)
    inertia = _q(case.queue_mass_kg)*_q(case.accel_mm_s2)/1000
    queue = factor*(_q(case.push_N)+inertia+_q(case.impact_N))
    normal = queue/_q(arc["reaction_factor_min"])
    # Either pin can carry the full queue. At the worst angle and adverse
    # in-plane friction, resultant and lateral load are maximal together.
    radial = normal*_upper_root(1+mu**2)
    lateral = _upper_root(radial**2-queue**2)
    friction = normal*mu
    length = _q(q.overhang_mm)
    d = _q(pin.diameter_mm)-_q(q.diameter_loss_mm)
    eccentric = friction*(_q(pin.diameter_mm)+_q(q.diameter_loss_mm))/2
    moment = radial*length+eccentric
    area = _q(math.pi)*d**2/4
    ei = _q(q.elastic_modulus_mpa)*area*d**2/16
    # Bound both the eccentric axial friction and torsion by independent
    # maxima. This is a stress envelope, not a simultaneous friction state.
    sigma = 8*moment/(area*d)+friction/area
    shear = 4*radial/(3*area)+4*eccentric/(area*d)
    stress = _upper_root(sigma**2+3*shear**2)
    bending = (radial*length**3/3+eccentric*length**2/2)/ei
    deflection = bending+radial*length/(_q(q.shear_factor)*_q(q.shear_modulus_mpa)*area)
    remaining = _q(idx.pin_error_mm)-_q(q.static_error_mm)-_q(q.diameter_loss_mm)/2-deflection
    issues = []
    if remaining < 0:
        issues.append("pin_error_budget")
    if q.allowable_mpa is not None and stress > _q(q.allowable_mpa):
        issues.append("pin_stress")
    return dict(queue_N=_up(queue), normal_N=_up(normal), radial_N=_up(radial), lateral_N=float(lateral),
                root_moment_Nmm=_up(moment), equivalent_mpa=float(stress), deflection_mm=_up(deflection),
                remaining_error_mm=-_up(-remaining), axial_friction_N=_up(friction),
                pull_required_N=_up(2*friction+factor*_q(q.pull_resistance_N)),
                hold_required_N=_up(2*friction+factor*_q(q.loss_axial_N)), issues=issues)


def _candidate(q, idx, candidate, limits):
    issues, pending = [], []
    if candidate.evidence != "documented":
        pending.append("drive_evidence")
    if candidate.stroke_mm < idx.retract_mm:
        issues.append("stroke")
    for field, capacity in (("pull_required_N", candidate.pull_N), ("radial_N", candidate.radial_limit_N),
                            ("root_moment_Nmm", candidate.moment_limit_Nmm)):
        if capacity is None:
            pending.append(field)
        elif capacity < limits[field]:
            issues.append(field)
    hold = candidate.loss
    loss = dict(issues=[], pending=[], verified=False)
    if hold is None:
        loss["pending"].append("passive_hold")
    else:
        loss["hold_margin_N"] = float(_q(hold.hold_N)-_q(limits["hold_required_N"]))
        loss["time_margin_ms"] = float(_q(hold.duration_ms)-_q(q.loss_required_ms))
        if hold.hold_N < limits["hold_required_N"]:
            loss["issues"].append("holding_force")
        if hold.duration_ms < q.loss_required_ms:
            loss["issues"].append("duration")
        if hold.evidence != "documented":
            loss["pending"].append("passive_hold_evidence")
    return dict(issues=issues, pending=pending, loss=loss,
                pull_margin_N=float(_q(candidate.pull_N)-_q(limits["pull_required_N"])))


def screen_feed_drive(q: FeedDrive, indexing: FeedIndex, gate: dict) -> dict:
    """Screen only the supplied geometry gate, independently of path and refill trials."""
    pin = _checked_pin(indexing, gate)
    arc, issues = _contact(q, indexing, pin, gate["insertion_gaps_mm"]["Rear"])
    pending = ["arc_registration_and_extent", "queue_restraint_and_impact", "pin_contact_and_fatigue",
               "guide_compliance_and_combined_capacity", "loaded_withdrawal_and_tip_edge",
               "loss_transition_and_independent_capture", "path_refill_and_interlocks"]
    if q.allowable_mpa is None:
        pending.append("pin_allowable")
    result = dict(status="hold", pin=pin.model_dump(mode="json"), contact=arc, cases={}, candidates={},
                  issues=issues, pending=pending, preferred=[], motion_authorized=False,
                  purchase_authorized=False, production_release=False)
    if issues:
        return result
    cases = result["cases"] = {k: _load(q, indexing, pin, arc, v) for k, v in q.cases.items()}
    limits = result["limits"] = {key: max(case[key] for case in cases.values())
                                 for key in ("radial_N", "root_moment_Nmm", "pull_required_N", "hold_required_N")}
    if any(c["issues"] for c in cases.values()):
        issues.append("pin_load")
    result["candidates"] = {k: _candidate(q, indexing, v, limits) for k, v in q.candidates.items()}
    return result
