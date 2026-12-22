"""Friction grip screening for an upright round part with orthogonal opposed pairs.

Centred, coplanar point contacts. Each pair carries the net normal load on
its own axis. The opposing force difference supplies horizontal acceleration,
the vertical friction difference balances pitch/roll. No simultaneous use
of the same friction capacity for two independent tangential loads.
"""
from fractions import Fraction
import math
from typing import Annotated, Literal

from pydantic import Field, StrictInt, model_validator

from .bridge_loads import BridgeRoot, root_loads
from .drawing_delivery import Label
from .ir.common import Strict
from .jaw_bridge import JawBridge, check_centered_bridges, plan_bridge
from .guide_screw_check import RouteExport
from .grip_loss import LossCase, Retention
from .grip_stop import GripContact, GripStop, plan_contact
from .part_comparison import MassFrame
from .radial_guide import (RadialGuide, adapt_slide, contact_trials, guide_trial, place_rail, trial_travel,
                           verify_contact_trial, verify_guide_trial)
from .selection_order import Priorities, shortlist

Positive = Annotated[float, Field(strict=True, gt=0, le=1e9, allow_inf_nan=False)]
Nonnegative = Annotated[float, Field(strict=True, ge=0, le=1e9, allow_inf_nan=False)]
Rank = Annotated[StrictInt, Field(ge=0, le=10**12)]


class GripDemand(Strict):
    basis: Label = Field(description="直立圆件、两对正交共面外夹指。轴向分担、摩擦、变形、冲击与失压等依据")
    friction_min: float = Field(strict=True, gt=0, le=5, allow_inf_nan=False,
                                description="实际界面和污染条件下的最低静摩擦系数")
    factor: float = Field(strict=True, gt=1, le=100, allow_inf_nan=False,
                          description="对全部重力和惯性载荷的试算系数，须另核适用性")
    share_max: float = Field(default=1., strict=True, ge=.5, le=1, allow_inf_nan=False,
                             description="任一对指承担的竖向合力占比上界。无均载证据时按整重")
    share_basis: Label | None = None
    loss_cases: dict[Label, LossCase] | None = Field(default=None, min_length=1, max_length=8,
                                                     description="逐项声明失压、失电等故障。省略仅初筛正常工况")
    radial_cg_mm: Nonnegative = Field(description="重心相对夹持中心线最大径向偏移，含工件、定位和接触偏差")
    vertical_accel_mm_s2: Nonnegative = Field(description="含制停的竖直加速度绝对值上界")
    horizontal_accel_mm_s2: Nonnegative = Field(description="含制停的水平合加速度上界")
    wall_limit_N: Positive | None = Field(default=None, description="按当前四指接触和工件极限验证的单指允许法向力")
    wall_basis: Label | None = None
    min_bar: Positive
    max_bar: Positive
    projection_mm: Positive = Field(description="实装组合的最不利指长，按厂家受力基准量取")
    evidence: Literal["trial", "documented"]

    @model_validator(mode="after")
    def valid_basis(self):
        if self.min_bar > self.max_bar:
            raise ValueError("reversed supply pressure range")
        if self.share_max < 1 and not self.share_basis:
            raise ValueError("a reduced vertical load share needs supporting evidence")
        if (self.wall_limit_N is None) != (self.wall_basis is None):
            raise ValueError("provide the wall limit and its test basis together")
        return self


class ClosingEnvelope(Strict):
    basis: Label = Field(description="外夹、当前安装几何、全压力与行程范围的上下界出处。单点公称值不可视为保证值")
    unit: Literal["per_finger", "pair_sum"]
    low_N: Positive
    high_N: Positive
    weaker_share_min: float | None = Field(default=None, strict=True, gt=0, le=.5, allow_inf_nan=False,
                                           description="按一对合力给值时，较弱指最小占比，未核实则留空")
    min_bar: Positive
    max_bar: Positive
    projection_limit_mm: Positive
    evidence: Literal["trial", "nominal", "bounded"]

    @model_validator(mode="after")
    def valid_range(self):
        if self.low_N > self.high_N or self.min_bar > self.max_bar:
            raise ValueError("reversed force or pressure range")
        if self.unit == "per_finger" and self.weaker_share_min is not None:
            raise ValueError("a per-finger rating does not take a pair split")
        return self


class GripDrive(Strict):
    basis: Label
    stroke_mm: Positive
    stroke_unit: Literal["per_jaw", "symmetric_pair"]
    lost_per_jaw_mm: Nonnegative = Field(description="单侧不可用行程和预留，不能重复计入需求")
    installed_opening_mm: Positive | None = Field(default=None, description="装指后最大可用总开口，不等于开闭行程")
    bridge: JawBridge | None = None
    finger_limit_kg: Positive | None = None
    closing: ClosingEnvelope | None = None
    stop: GripStop | None = None
    retention: dict[Label, Retention] | None = Field(default=None, min_length=1, max_length=8,
                                                     description="按故障名提交独立的剩余单指力时段，不沿用供气夹力")
    risk: Rank | None = None
    total_cost_minor: Rank | None = Field(default=None, description="两对驱动和附件安装总成本，同一币种最小货币单位")
    manufacturing: Rank | None = None
    installation: Rank | None = None

    @model_validator(mode="after")
    def opening_source(self):
        if self.bridge and self.installed_opening_mm is not None:
            raise ValueError("derive the opening from the bridge or specify the installed value, not both")
        return self


class GripSelection(Strict):
    duty: GripDemand
    candidates: dict[Label, GripDrive] = Field(min_length=1, max_length=64)
    currency: Label

    @model_validator(mode="after")
    def declared_cases(self):
        for drive in self.candidates.values():
            if set(drive.retention or {}) - set(self.duty.loss_cases or {}):
                raise ValueError("retention requires a corresponding declared loss case")
        return self


class GripStudy(GripSelection):
    contact: GripContact | None = None
    mass_upper_kg: Positive
    lever_mm: Nonnegative = Field(description="重心至夹持面的最大竖直距离")
    radius_min_mm: Positive = Field(description="计入变形及偏差的最小有效接触力臂")
    finger_mass_kg: Positive = Field(description="每指及随动附件质量上界")
    opening_mm: Positive
    side_stroke_mm: Positive


class BridgeCapture(Strict):
    root: BridgeRoot | None = None
    candidate: Label
    export: RouteExport
    mass: MassFrame


class RackGrip(GripSelection):
    guide: RadialGuide | None = None
    bridge_capture: BridgeCapture | None = None
    cup: MassFrame
    finger: MassFrame
    cg_height_error_mm: Nonnegative
    radius_loss_mm: Nonnegative = Field(description="相对外径下限半径的额外变形与偏位损失")
    accessory_kg: Nonnegative = Field(description="每侧附加件与指质量偏差上界")


def _q(value):
    return Fraction(str(value))


def _up(value):
    return math.ceil(value*10**6)/10**6


def _upper_root(square):
    scaled = square*10**12
    root = math.isqrt(math.floor(scaled))
    return Fraction(root+(root**2 < scaled), 10**6)


def _loads(study):
    d = study.duty
    design_mass = _q(study.mass_upper_kg)*_q(d.factor)
    weight = design_mass*(_q("9.80665")+_q(d.vertical_accel_mm_s2)/1000)
    lateral = design_mass*_q(d.horizontal_accel_mm_s2)/1000
    offset, radius = _q(d.radial_cg_mm), _q(study.radius_min_mm)
    overturn = weight*offset+lateral*_q(study.lever_mm)
    torsion = lateral*offset
    axial = (weight*_q(d.share_max)+overturn/radius)/2
    tangent = torsion/(2*radius)
    square = axial**2+tangent**2
    # Decisions use exact squared loads. Round the displayed root upwards.
    upper = _upper_root(square)
    minimum = lateral/2+upper/_q(d.friction_min)
    maximum = _q(d.wall_limit_N)-lateral/2 if d.wall_limit_N is not None else None
    return square, lateral/2, dict(vertical_N=_up(weight), lateral_N=_up(lateral),
                                  overturn_Nmm=_up(overturn), torsion_Nmm=_up(torsion),
                                  vertical_per_finger_N=_up(axial), tangent_per_finger_N=_up(tangent),
                                  friction_required_N=float(upper), minimum_preload_N=_up(minimum),
                                  minimum_wall_limit_N=_up(minimum+lateral/2),
                                  maximum_preload_N=math.floor(maximum*10**6)/10**6 if maximum is not None else None)


def _sufficient(normal, imbalance, mu, square):
    return normal >= imbalance and ((normal-imbalance)*mu)**2 >= square


def _candidate(study, drive, square, imbalance):
    d = study.duty
    issues, missing = [], []
    stroke = _q(drive.stroke_mm)/(2 if drive.stroke_unit == "symmetric_pair" else 1)
    stroke -= _q(drive.lost_per_jaw_mm)
    required = _q(study.side_stroke_mm)
    opening = _q(study.opening_mm)
    installed = None if drive.installed_opening_mm is None else _q(drive.installed_opening_mm)
    mass = _q(study.finger_mass_kg)
    bridge = None
    if drive.bridge:
        bridge, installed, added = plan_bridge(drive.bridge, opening, required, stroke)
        mass += added
        if bridge["issues"]:
            issues.append("bridge_geometry")
        missing.append("bridge_verification")
    if installed is None:
        missing.append("installed_opening")
    else:
        extra = installed-opening
        if extra < 0:
            issues.append("opening")
        required += max(0, extra)/2
    if stroke < required:
        issues.append("side_stroke")
    if drive.finger_limit_kg is None:
        missing.append("finger_limit")
    elif _q(drive.finger_limit_kg) < mass:
        issues.append("finger_mass")
    out = dict(basis=drive.basis, issues=issues, missing=missing, usable_stroke_mm=float(stroke),
               required_stroke_mm=float(required), stroke_margin_mm=float(stroke-required))
    if bridge:
        out.update(bridge=bridge, moving_per_jaw_kg=_up(mass))
    force = drive.closing
    out["closing"] = force.model_dump(mode="json") if force else None
    if force is None:
        missing.append("closing_envelope")
        return out
    if force.min_bar > d.min_bar or force.max_bar < d.max_bar:
        missing.append("pressure_coverage")
    if force.projection_limit_mm < d.projection_mm:
        missing.append("projection_coverage")
    if force.evidence == "nominal":
        missing.append("closing_bounds")
    low, high = _q(force.low_N), _q(force.high_N)
    if force.unit == "pair_sum":
        if force.weaker_share_min is None:
            missing.append("force_split")
            return out
        split = _q(force.weaker_share_min)
        low, high = low*split, high*(1-split)
    out.update(per_finger_low_N=float(low), per_finger_high_N=float(high))
    if {"closing_bounds", "projection_coverage", "pressure_coverage"} & set(missing):
        return out
    if not _sufficient(low, imbalance, _q(d.friction_min), square):
        issues.append("slip")
    if d.wall_limit_N is not None and high+imbalance > _q(d.wall_limit_N):
        issues.append("wall")
    # Invert the same two checks at fixed geometry and acceleration bounds.
    # All load increments scale linearly with mass. Round payload limits down.
    def mass_limit(capacity, demand):
        if demand <= 0:
            return None
        kg = max(0, capacity)*_q(study.mass_upper_kg)/demand
        return math.floor(kg*10**6)/10**6

    tangent = _upper_root(square)
    out.update(min_normal_N=float(low-imbalance), max_normal_N=float(high+imbalance),
               minimum_mu=_up(tangent/(low-imbalance)) if low > imbalance else None,
               slip_mass_limit_kg=mass_limit(low, imbalance+tangent/_q(d.friction_min)))
    if d.wall_limit_N is not None:
        slack = _q(d.wall_limit_N)-high
        out["wall_mass_limit_kg"] = 0. if slack < 0 else mass_limit(slack, imbalance)
    return out


def _loss_phases(study, case):
    phases = {}
    for name in ("stopping", "holding"):
        duty = case.phase_duty(study.duty, stopping=name == "stopping")
        model = study.model_copy(update={"duty": duty})
        phases[name] = (duty, *_loads(model))
    return phases


def _retention(case, phases, force, root_limit):
    missing, issues, periods = [], [], []
    report = dict(issues=issues, missing=missing, periods=periods,
                  evidence=force.model_dump(mode="json") if force else None)
    if force is None:
        missing.append("residual_force")
        return report
    duty = phases["stopping"][0]
    if force.evidence != "bounded":
        missing.append("residual_bounds")
    if force.projection_limit_mm < duty.projection_mm:
        missing.append("projection_coverage")
    if force.periods[-1].until_ms < case.supported_ms:
        missing.append("time_coverage")
    if force.evidence == "nominal" or force.projection_limit_mm < duty.projection_mm:
        return report
    for name, start, end, period in force.split(case):
        d, square, imbalance, loads = phases[name]
        low, high = _q(period.low_N), _q(period.high_N)
        failures = []
        if not _sufficient(low, imbalance, _q(d.friction_min), square):
            failures.append("slip")
        if d.wall_limit_N is None:
            if "wall_limit" not in missing:
                missing.append("wall_limit")
        elif high+imbalance > _q(d.wall_limit_N):
            failures.append("wall")
        if root_limit is not None and high+imbalance > _q(root_limit):
            failures.append("root_limit")
        periods.append(dict(phase=name, from_ms=start, until_ms=end, issues=failures,
                            low_N=period.low_N, high_N=period.high_N, max_normal_N=_up(high+imbalance),
                            minimum_preload_N=loads["minimum_preload_N"]))
        issues.extend(f for f in failures if f not in issues)
    return report


def screen_grip(study: GripStudy, *, root_limits=None):
    duty = study.duty
    square, imbalance, loads = _loads(study)
    issues, missing = [], []
    if duty.wall_limit_N is None:
        missing.append("wall_limit")
    elif not _sufficient(_q(duty.wall_limit_N)-imbalance, imbalance, _q(duty.friction_min), square):
        issues.append("empty_force_window")
    if study.contact:
        smallest = _q(study.contact.diameter_mm)-_q(study.contact.diameter_error_mm)
        if 2*_q(study.radius_min_mm) > smallest:
            issues.append("contact_radius")
    if 2*_q(study.side_stroke_mm) >= _q(study.opening_mm):
        issues.append("invalid_closing_span")
    cases = duty.loss_cases or {}
    phases = {k: _loss_phases(study, case) for k, case in cases.items()}
    loss_loads = {k: {name: dict(loads, friction_min=d.friction_min, share_max=d.share_max,
                                  vertical_accel_mm_s2=d.vertical_accel_mm_s2,
                                  horizontal_accel_mm_s2=d.horizontal_accel_mm_s2)
                      for name, (d, _, _, loads) in pair.items()} for k, pair in phases.items()}
    options, scores = {}, {}
    for key, drive in study.candidates.items():
        row = options[key] = _candidate(study, drive, square, imbalance)
        if cases:
            checks = row["retention"] = {
                k: _retention(case, phases[k], (drive.retention or {}).get(k), (root_limits or {}).get(key))
                for k, case in cases.items()}
            for field in ("issues", "missing"):
                if any(check[field] for check in checks.values()):
                    row[field].append("retention")
        if study.contact:
            opening = row["bridge"]["installed_opening_mm"] if drive.bridge else drive.installed_opening_mm
            if opening is not None:
                closing = None
                if "min_normal_N" in row:
                    force = drive.closing
                    split = _q(force.weaker_share_min) if force.unit == "pair_sum" else None
                    closing = (_q(force.low_N)*(split if split else 1),
                               _q(force.high_N)*(1-split if split else 1))
                travel = _q(drive.stroke_mm)/(2 if drive.stroke_unit == "symmetric_pair" else 1)
                stop = plan_contact(study.contact, drive.stop, _q(opening), travel-_q(drive.lost_per_jaw_mm),
                                    loads, imbalance, root_limit=(root_limits or {}).get(key), closing=closing)
                row["contact_stop"] = stop
                if stop["issues"]:
                    row["issues"].append("contact_stop")
                if stop["missing"]:
                    row["missing"].append("contact_stop")
        elif drive.stop:
            row["missing"].append("contact_geometry")
        if "bridge" in row and (issues or row["issues"]):
            row["bridge"].pop("trial_job", None)
        if drive.risk is None:
            row["missing"].append("residual_risk")
        if duty.evidence == "documented" and drive.closing and drive.closing.evidence == "trial":
            row["missing"].append("trial_force")
        if not (missing or issues or row["issues"] or row["missing"]):
            scores[key] = Priorities(drive.risk, drive.total_cost_minor, drive.manufacturing, drive.installation)
    comparison = shortlist(scores, cost_field="total_cost_minor")
    selected = comparison["preferred"][0] if comparison["status"] == "preferred_for_review" else None
    return dict(status="candidate_for_review" if selected else "unresolved", selected=selected, loads=loads,
                issues=issues, missing=missing, proposals=options, comparison=comparison, currency=study.currency,
                loss_scope="declared_cases" if cases else "unassessed", loss_loads=loss_loads,
                inputs=study.model_dump(mode="json", exclude={"candidates"}),
                trial_only=duty.evidence == "trial", production_release=False, purchase_authorized=False,
                native_executed=False, motion_authorized=False,
                unresolved=["仅适用于两对正交共面指的直立外夹。核实法向力分配、各对竖向载荷和抗扭分配，实测夹力和滑移。",
                            "另核薄壁局部变形、指座与导轨许用载荷、驱动安装、供气波动、冲击、失压与防坠。"])


def _mass_check(frame, source, solid, material):
    from .learn.step_pair import _volume_center
    from .materials import density

    if (frame.sha256, frame.configuration) != (source.native_sha256, source.configuration):
        raise ValueError("mass frame does not match the centered part and configuration")
    volume, center = _volume_center(solid)
    if (not math.isclose(volume, frame.volume_mm3, rel_tol=1e-8, abs_tol=.0001)
            or math.dist(center, frame.center_mm) > 1e-5
            or not math.isclose(frame.density, density(material), rel_tol=1e-5)):
        raise ValueError("native mass properties differ from the registered solid or material")
    return dict(native_sha256=frame.sha256, step_sha256=source.sha256, configuration=frame.configuration,
                center_mm=center, mass_kg=frame.mass_kg, density_kg_m3=frame.density)


def screen_rack_grip(rack, study, layout, alignment, pair, centered, plate=None, guides=None):
    solids = centered[1]
    req = rack.grip
    if req.guide:
        if guides is None:
            raise ValueError("registered block and rail required")
        updated, guide_report = adapt_slide(req.guide, req, guides)
        key = req.guide.candidate
        candidates = dict(req.candidates)
        candidates[key] = candidates[key].model_copy(update={"bridge": updated})
        req = req.model_copy(update={"candidates": candidates})
    cap = rack.centering_capture
    if req.currency != study.currency:
        raise ValueError("use the project currency for grip options")
    cup = _mass_check(req.cup, cap.cup, solids["cup"], study.material)
    finger = _mass_check(req.finger, cap.finger, solids["finger"], rack.jaws.material)
    duty = req.duty
    motion = rack.withdrawal
    if (duty.vertical_accel_mm_s2 < motion.vertical.acceleration_mm_s2
            or duty.horizontal_accel_mm_s2 < motion.horizontal.acceleration_mm_s2):
        raise ValueError("grip acceleration bounds must include the withdrawal profile")
    if duty.radial_cg_mm < alignment["residual_upper_mm"]:
        raise ValueError("radial eccentricity must include the centering residual")
    nominal = _q(layout["height_mm"])
    height_error = _q(layout["envelope"]["max_height_mm"])-nominal
    half = _q(layout["outside_mm"])-_q(layout["envelope"]["max_outside_mm"])/2
    radius = half-_q(req.radius_loss_mm)
    if radius <= 0:
        raise ValueError("no effective moment arm")
    # Bound the entire contact zone relative to the cup floor rather than
    # assuming the contact resultant is at the finger centre.
    stock = rack.jaws.options[pair["selected"]]
    low = (nominal+_q(rack.jaws.above_mm)-_q(stock.height_mm)-_q(rack.jaws.face_error_mm)
           -_q(rack.thickness_tol_mm)-_q(rack.depth_tol_mm))
    high = nominal+height_error
    cg = _q(req.cup.center_mm[2])
    lever = max(abs(high-cg), abs(low-cg))+_q(req.cg_height_error_mm)
    selected = pair["proposals"][pair["selected"]]
    for drive in req.candidates.values():
        b = drive.bridge
        if b is None:
            continue
        if (b.pad_pitch_mm != rack.jaws.pitch_mm or b.pad_bore_mm != rack.jaws.bore_mm
                or 2*_q(b.pad_setback_mm) != _q(stock.thickness_mm)
                or b.pad_head_radius_mm > rack.jaws.fastener_radius_mm):
            raise ValueError("bridge does not match the verified pad interface")
        if b.face_error_mm > rack.jaws.face_error_mm or b.radial_limit_mm > selected["radial_limit_mm"]:
            raise ValueError("bridge exceeds the verified pad error or radial budget")
    payload = _q(layout["tare_budget_g"])/1000
    if payload < _q(req.cup.mass_kg):
        raise ValueError("empty mass budget is below the measured cup mass")
    model = GripStudy(duty=duty, candidates=req.candidates, currency=req.currency, mass_upper_kg=_up(payload),
                      lever_mm=_up(lever), radius_min_mm=float(radius),
                      finger_mass_kg=_up(_q(req.finger.mass_kg)+_q(req.accessory_kg)),
                      opening_mm=selected["opening_mm"], side_stroke_mm=selected["side_stroke_mm"])
    limits = {}
    if req.bridge_capture and req.bridge_capture.root:
        limits[req.bridge_capture.candidate] = req.bridge_capture.root.normal_upper_N
    if req.guide or any(d.stop for d in req.candidates.values()):
        model.contact = GripContact(basis="复核定心后的空筒，松放抓取另验", diameter_mm=layout["outside_mm"],
                                    diameter_error_mm=float(_q(layout["envelope"]["max_outside_mm"])
                                                            - _q(layout["outside_mm"])),
                                    offset_mm=alignment["residual_upper_mm"], face_error_mm=rack.jaws.face_error_mm)
    result = screen_grip(model, root_limits=limits)
    if model.contact:
        # The largest loose reach is limited by the pocket wall. Do not
        # add the maximum OD to the offset of the smallest part.
        for candidate, row in result["proposals"].items():
            if "contact_stop" in row:
                opening = (row["bridge"]["installed_opening_mm"] if "bridge" in row
                           else req.candidates[candidate].installed_opening_mm)
                shift = (_q(opening)-_q(selected["opening_mm"]))/2
                row["contact_stop"]["loose_contact_mm"] = [
                    float(_q(selected["entry_gap_mm"])+shift),
                    float(_q(selected["side_stroke_mm"])-_q(rack.jaws.reserve_mm)+shift)]
        result["unresolved"].append("松放到定心须独立限力。停止区间只适用于已支承、已定心的空筒，另验动态响应。")
    for candidate, row in result["proposals"].items():
        bridge = row.get("bridge")
        if bridge and "relief" in bridge:
            b = req.candidates[candidate].bridge
            relief = bridge["relief"]
            # Include the pad itself in the requirement, using the same
            # two-axis face error as the verified parallel-finger study.
            e = _q(rack.jaws.face_error_mm)
            half_width = _q(stock.width_mm)/2+e
            reach = _q(selected["opening_mm"])/2+_q(stock.thickness_mm)+e
            limit = _q(b.radial_limit_mm)-_q(b.relief.reserve_mm)
            relief["pad_margin_mm"] = b.radial_limit_mm-math.hypot(half_width, reach)
            relief["combined_margin_mm"] = min(relief["pad_margin_mm"], relief["margin_mm"])
            if limit <= 0 or half_width**2+reach**2 > limit**2:
                bridge["issues"].append("pad_radial_reserve")
                bridge.pop("trial_job", None)
                if "bridge_geometry" not in row["issues"]:
                    row["issues"].append("bridge_geometry")
        if bridge:
            # overhead_mm already deducts the gripper. Report the minimum
            # reservation for this plate alone, without deducting it twice.
            plate_height = bridge["plate_height_mm"]
            bridge["minimum_height_reservation_mm"] = _up(max(
                0, _q(plate_height)+_q(motion.gap_mm)-_q(selected["overhead_gap_mm"])))
        if bridge and bridge["installed_opening_mm"] != selected["opening_mm"]:
            bridge["issues"].append("recheck_open_pose")
            bridge.pop("trial_job", None)
            if "bridge_geometry" not in row["issues"]:
                row["issues"].append("bridge_geometry")
    if capture := req.bridge_capture:
        key = capture.candidate
        if plate is None or key not in req.candidates or not req.candidates[key].bridge:
            raise ValueError("expected a bridge candidate and its export")
        b = req.candidates[key].bridge
        row = result["proposals"][key]
        report = row["bridge"]
        if report["issues"]:
            raise ValueError("correct bridge geometry before checking the export")
        data = _mass_check(capture.mass, capture.export, plate, b.material)
        if capture.mass.mass_kg > report["mass_upper_kg"]:
            raise ValueError("bridge mass exceeds the design budget")
        check = check_centered_bridges(b, report, plate, centered, alignment, stock.height_mm)
        report["capture_check"] = dict(check, mass_frame=data)
        if not check["matched"]:
            row["issues"].append("bridge_fit")
            report.pop("trial_job", None)
        elif capture.root:
            if capture.root.position_error_mm < rack.jaws.face_error_mm:
                raise ValueError("include the verified pad error in the root load arms")
            load = root_loads(model, stock, b, report, req, result["loads"], row)
            report["root_loads"] = load
            if load["exceeded"]:
                row["issues"].append("root_rating")
                report.pop("trial_job", None)
            for name, case in (duty.loss_cases or {}).items():
                # The same root reaction budget bounds both phases. Stopping
                # also bounds the static phase with the full pair load.
                fault = model.model_copy(update={"duty": case.phase_duty(duty, stopping=True)})
                loads = result["loss_loads"][name]["stopping"]
                check = row["retention"][name]
                if loads["minimum_wall_limit_N"] > capture.root.normal_upper_N:
                    check["issues"].append("root_budget")
                    row["issues"].append("loss_root_budget")
                    report.pop("trial_job", None)
                elif "root_limit" not in check["issues"]:
                    root = root_loads(fault, stock, b, report, req, loads, row)
                    check["root_loads"] = root
                    if root["exceeded"]:
                        check["issues"].append("root_rating")
                        row["issues"].append("loss_root_rating")
                        report.pop("trial_job", None)
            if not load["rating"]:
                row["missing"].append("root_rating")
    if req.guide:
        key = req.guide.candidate
        row = result["proposals"][key]
        bridge = row["bridge"]
        bridge["guide"] = guide_report
        registered = plate if req.bridge_capture and req.bridge_capture.candidate == key else None
        place_rail(req.guide, updated, guide_report, bridge, guides, registered)
        if guide_report["issues"]:
            row["issues"].append("guide_fit")
            bridge.pop("trial_job", None)
        elif registered is not None and req.guide.assembly_no and bridge["capture_check"]["matched"]:
            trial = guide_trial(cap, req, guide_report, bridge, alignment, updated)
            if "trial_job" in bridge:
                guide_report["trial"] = trial
            if req.guide.readback:
                # A strength rejection withholds new jobs, but must not hide
                # the geometric evidence from a previously mounted trial.
                guide_report["readback"] = verify_guide_trial(
                    trial, req.guide.readback, guides["structure"], guides["interference"])
                path = trial_travel(trial, guide_report["readback"], guide_report["travel"],
                                    dict(Cup=solids["cup"], Pad=solids["finger"], Bridge=registered,
                                         Block=guides["block"], Rail=guides["rail"]))
                guide_report["sweep"] = path
                if not all(path[k]["nominal_nonpenetration"] for k in ("centered_cup", "no_cup")):
                    row["issues"].append("guide_sweep_unresolved")
                    guide_report.pop("trial", None)
                    bridge.pop("trial_job", None)
                if abs(row["contact_stop"]["nominal_mm"]-trial["centered_travel_mm"]) > 1e-6:
                    raise ValueError("contact travel differs from the verified centered guide pose")
        if req.guide.readback and "readback" not in guide_report:
            raise ValueError("guide readback requires a verified plate, clear slide and assembly number")
        if req.guide.contact_trial_no:
            if not req.guide.readback or ("trial" not in guide_report and not req.guide.contact_records):
                raise ValueError("contact diagnostics require a verified centered trial")
            diagnostics = contact_trials(
                dict(guide_report, trial=trial), row["contact_stop"], req.guide.contact_trial_no, updated.stroke_upper_mm)
            if "trial" in guide_report:
                guide_report["contact_trials"] = diagnostics
        if req.guide.contact_records:
            if not req.guide.contact_trial_no:
                raise ValueError("contact records require the diagnostic assembly number")
            for label, record in req.guide.contact_records.items():
                diagnostic = diagnostics[label]
                readback = verify_contact_trial(
                    diagnostic, record, guides["contact_records"][label], solids["cup"], solids["finger"])
                if "trial" in guide_report:
                    diagnostic["readback"] = readback
                else:
                    guide_report.setdefault("contact_readbacks", {})[label] = readback
    return dict(result, mass_frames=dict(cup=cup, finger=finger), empty_only=True,
                contact_zone_mm=[float(low), float(high)], assembly_sha256=cap.assembly_sha256)
