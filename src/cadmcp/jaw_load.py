"""Two opposed planar pads on Y, centred normals, fixed orientation in translation.

Use the re-opened patch centroids, not the product bounding box. Pure point
friction cannot supply a couple about Y. Credit a combined shear/twist
envelope only when it is separately specified for this pair of interfaces.
"""
import math
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .grip_drive import ClosingEnvelope, Nonnegative, Positive, Rank, _q, _up, _upper_root
from .grip_loss import LossCase, Retention
from .ir.assembly_resolve import apply
from .ir.common import Strict
from .part_comparison import MassFrame, PartReading
from .selection_order import Priorities, shortlist


class PadPressure(Strict):
    basis: Label = Field(description="最不利公差、偏载、磨损和各阶段有效承压面积及平均压强限值的依据")
    evidence: Literal["trial", "documented"]
    area_lower_mm2: Positive = Field(description="单侧有效承压面积下界，另核局部峰值、变形和薄壁承载")
    mean_limit_MPa: Positive

    def force_limit(self):
        return _q(self.area_lower_mm2)*_q(self.mean_limit_MPa)


class PreloadTrial(Strict):
    basis: Label = Field(description="独立试算的单指预紧力范围，不含工件沿夹持方向的偏载，不能代替气爪或失压证据")
    low_N: Nonnegative
    high_N: Positive

    @model_validator(mode="after")
    def ordered(self):
        if self.low_N > self.high_N:
            raise ValueError("reversed preload bounds")
        return self


class ParallelCandidate(Strict):
    basis: Label
    stroke_mm: Positive
    stroke_unit: Literal["per_jaw", "symmetric_pair"]
    from_export_mm: Nonnegative | None = Field(default=None, description="从实装导出姿态到张开限位的单侧可用位移下界，已扣损失")
    interface_basis: Label | None = Field(default=None, description="同一安装、开口、基准和导向负载适用性依据，换接口须重做试装")
    finger_limit_kg: Positive | None = None
    closing: ClosingEnvelope | None = None
    retention: dict[Label, Retention] | None = Field(default=None, min_length=1, max_length=8)
    catalog_kg: Positive | None = Field(default=None, description="本型号气爪样本质量，仅对照")
    drive_upper_kg: Positive | None = None
    mass_basis: Label | None = Field(default=None, description="核实实物型号、附件与气爪质量上界，解释覆盖值及样本差异")
    risk: Rank | None = None
    total_cost_minor: Rank | None = None
    manufacturing: Rank | None = None
    installation: Rank | None = None


class JawLoads(Strict):
    product: MassFrame
    finger: MassFrame
    drive: PartReading
    basis: Label = Field(description="气爪局部轴、固定姿态纯平移、法向力分配、随动质量、界面条件及重心偏差依据")
    evidence: Literal["trial", "documented"]
    vertical_axis: Literal["X", "Y", "Z"] = Field(description="与重力平行的气爪局部轴，取正反最不利方向")
    product_extra_kg: Nonnegative
    finger_extra_kg: Nonnegative = Field(description="每侧紧固件、随动附件与质量偏差上界")
    lever_error_mm: tuple[Nonnegative, Nonnegative, Nonnegative] = Field(
        description="重心相对共同接触中心的各轴偏差上界，含质心、接触中心与安装偏差")
    vertical_accel_mm_s2: Nonnegative
    horizontal_accel_mm_s2: Nonnegative
    factor: float = Field(strict=True, gt=1, le=100, allow_inf_nan=False)
    friction_min: float = Field(strict=True, gt=0, le=5, allow_inf_nan=False)
    torsion_arm_mm: Positive | None = Field(default=None, description="每侧经验证的联合摩擦包络下界，切向合力加轴向扭矩绝对值除以该长度不超过摩擦系数乘法向力")
    torsion_basis: Label | None = None
    wall_limit_N: Positive | None = None
    wall_basis: Label | None = None
    pad_pressure: PadPressure | None = None
    preload_trials: dict[Label, PreloadTrial] = Field(default_factory=dict, max_length=32)
    projection_mm: Positive | None = Field(default=None, description="按厂家夹持点基准核过的最不利指长，须包含偏差")
    projection_datum_x_mm: float | None = Field(default=None, strict=True, allow_inf_nan=False,
                                                description="厂家指长测量起点在气爪局部 X 轴上的坐标")
    projection_basis: Label | None = None
    min_bar: Positive
    max_bar: Positive
    loss_cases: dict[Label, LossCase] = Field(default_factory=dict, max_length=8)
    currency: Label
    candidates: dict[Label, ParallelCandidate] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def evidence_pairs(self):
        if self.min_bar > self.max_bar:
            raise ValueError("reversed supply pressure range")
        if (self.projection_datum_x_mm is None) != (self.projection_mm is None):
            raise ValueError("supply the reference datum for the stated projection")
        for value, basis in ((self.torsion_arm_mm, self.torsion_basis), (self.wall_limit_N, self.wall_basis),
                             (self.projection_mm, self.projection_basis)):
            if (value is None) != (basis is None):
                raise ValueError("supply each physical limit together with its basis")
        for drive in self.candidates.values():
            if set(drive.retention or {}) - set(self.loss_cases):
                raise ValueError("retention requires a declared loss case")
            if (drive.drive_upper_kg is None) != (drive.mass_basis is None):
                raise ValueError("drive mass bound and evidence must be supplied together")
        return self


def _bind(reading, ref, solids):
    from .learn.step_pair import _volume_center

    if (reading.sha256, reading.configuration) != (ref.native_sha256, ref.configuration):
        raise ValueError("mass reading does not match contact file and configuration")
    measured = [_volume_center(s) for s in solids]
    volumes = sorted(v for v, _ in measured)
    # The solid kernel and STEP integrate curved faces differently. This is
    # a secondary check after exact native digest/configuration matching.
    def close(a, b):
        return math.isclose(a, b, abs_tol=1e-4, rel_tol=2e-6)

    if (len(volumes) != len(reading.bodies) or not close(sum(volumes), reading.volume_mm3)
            or not all(close(a, b) for a, b in zip(volumes, sorted(b.volume_mm3 for b in reading.bodies)))):
        raise ValueError("mass reading volume differs from contact geometry")
    if isinstance(reading, MassFrame) and math.dist(reading.center_mm, measured[0][1]) > 1e-5:
        raise ValueError("mass centre differs from exported solid")


def _load(duty, lever, radius, mass_kg, *, stop=None, holding=False):
    vertical = max(duty.vertical_accel_mm_s2, stop.vertical_accel_mm_s2 if stop else 0.)
    horizontal = max(duty.horizontal_accel_mm_s2, stop.horizontal_accel_mm_s2 if stop else 0.)
    if holding:
        vertical = horizontal = 0.
    mu = _q(min(duty.friction_min, stop.friction_min if stop else duty.friction_min))
    mass = mass_kg*_q(duty.factor)
    # Independent component bounds intentionally enclose the horizontal disk.
    fx, fy, fz = [mass*(_q("9.80665")+_q(vertical)/1000 if axis == duty.vertical_axis
                        else _q(horizontal)/1000) for axis in "XYZ"]
    x, y, z = lever
    mx, my, mz = y*fz+z*fy, z*fx+x*fz, x*fy+y*fx
    # The opposing tangential reactions balance X/Z force and Mz/Mx.
    tx, tz = (fx+mz/radius)/2, (fz+mx/radius)/2
    # Retain guard digits through division by the friction coefficient.
    shear = _upper_root((tx**2+tz**2)*10**12)/10**6
    # No equalisation credit. Allow all redistribution of Y force and
    # the full twisting moment on either jaw. Do not double-spend friction.
    need = None
    if not my or duty.torsion_arm_mm:
        need = fy+(shear+(my/_q(duty.torsion_arm_mm) if my else 0))/mu
    return dict(force_abs_N=list(map(_up, (fx, fy, fz))), moment_abs_Nmm=list(map(_up, (mx, my, mz))),
                friction_min=float(mu), shear_per_finger_N=_up(shear), twist_Nmm=_up(my),
                translation_only_preload_N=_up(fy+shear/mu),
                required_preload_N=None if need is None else _up(need),
                minimum_wall_limit_N=None if need is None else _up(need+fy))


def _force_check(duty, load, low, high):
    issues = []
    if low < _q(load["translation_only_preload_N"]):
        issues.append("slip")
    elif load["required_preload_N"] is not None and low < _q(load["required_preload_N"]):
        issues.append("twist")
    normal = high+_q(load["force_abs_N"][1])
    if duty.wall_limit_N is not None and normal > _q(duty.wall_limit_N):
        issues.append("wall")
    if duty.pad_pressure and normal > duty.pad_pressure.force_limit():
        issues.append("mean_pressure")
    return issues


def _test_targets(duty, load, low, high, outer):
    """Invert the same shear plus twist allowance using outward-rounded test loads."""
    offset = _q(load["force_abs_N"][1])
    shear = _q(load["shear_per_finger_N"])
    twist = _q(load["twist_Nmm"])
    remaining = _q(load["friction_min"])*(low-offset)-shear
    peak = high+offset
    arm = None
    constraints = _force_check(duty, load, low, high)
    if remaining < 0 or (twist and not remaining):
        constraints.append("no_friction_budget")
    else:
        arm = _up(twist/remaining) if twist else 0.
        if _q(arm) > outer:
            constraints.append("test_arm_outside_patch")
    result = dict(minimum_test_arm_mm=arm, peak_normal_N=_up(peak), constraints=constraints)
    if pressure := duty.pad_pressure:
        result.update(required_area_mm2=_up(peak/_q(pressure.mean_limit_MPa)),
                      mean_upper_MPa=_up(peak/_q(pressure.area_lower_mm2)))
    return result


def _test_plan(duty, load, losses, outer, *, bands=None):
    """One hypothetical band throughout. Actual retention periods are checked independently."""
    phases = [(None, "normal", load)]
    phases.extend((key, phase, case) for key, group in losses.items() for phase, case in group.items())
    result = {}
    for key, trial in (duty.preload_trials if bands is None else bands).items():
        tests = [dict(fault=fault, phase=phase, **_test_targets(
            duty, case, _q(trial.low_N), _q(trial.high_N), outer)) for fault, phase, case in phases]
        arms = [t["minimum_test_arm_mm"] for t in tests]
        result[key] = dict(phases=tests, minimum_test_arm_mm=max(arms) if None not in arms else None,
                           peak_normal_N=max(t["peak_normal_N"] for t in tests),
                           constraints=sorted({c for t in tests for c in t["constraints"]}),
                           selection_credit=False)
    return result


def _resize_trials(req, report, product, tests):
    """Recheck approach at the next grid width. Never transfer pressure evidence to a new pad."""
    from .jaw_pickup import size_pickup

    land = report["pickup"].get("land")
    if not land or not req.contact.loads.pad_pressure:
        return
    step = _q(req.pickup.increment_mm)
    old = _q(land["width_mm"])
    area = _q(land["min_area_mm2"])
    cache = {}
    for trial in tests.values():
        required = max(_q(t["required_area_mm2"]) for t in trial["phases"])
        if required <= area:
            continue
        width = math.ceil(required*old/(area*step))*step
        proposal = trial["land_resize"] = dict(required_area_mm2=float(required), width_mm=_up(width),
                                                applied=False, requires_new_readback=True)
        if width >= _q(req.width_mm) or required > 10000:
            proposal["issues"] = ["outside_design_range"]
            continue
        if width not in cache:
            candidate = req.model_copy(deep=True)
            candidate.pickup.land.width_mm = _up(width)
            key = req.contact.product
            try:
                screen = size_pickup(candidate, report["slider_tip_x_mm"], {key: product},
                                     center=report["seats_mm"][0][0][2])
                cache[width] = dict(issues=screen["issues"], min_area_mm2=screen["land"]["min_area_mm2"],
                                    required_travel_mm=screen["land"]["required_travel_mm"],
                                    entry_gap_mm=screen["products"][key]["open_gap_lower_mm"])
            except (ValueError, RuntimeError) as exc:
                cache[width] = dict(issues=["unresolved_support"], reason=str(exc))
        proposal.update(cache[width])
        if "min_area_mm2" in proposal and _q(proposal["min_area_mm2"]) < required:
            proposal["issues"] = [*proposal["issues"], "insufficient_support"]


def _candidate(duty, drive, travel, load, losses):
    issues, missing = [], []
    stroke = _q(drive.stroke_mm)/(2 if drive.stroke_unit == "symmetric_pair" else 1)
    finger = _q(duty.finger.mass_kg)+_q(duty.finger_extra_kg)
    carried = _q(duty.product.mass_kg)+_q(duty.product_extra_kg)+2*finger
    result = dict(issues=issues, missing=missing, rated_per_jaw_mm=float(stroke),
                  required_from_export_mm=travel, payload_upper_kg=None, loss={})
    if not drive.interface_basis:
        missing.append("interface")
    if stroke < _q(travel):
        issues.append("stroke")
    if drive.from_export_mm is None:
        missing.append("usable_from_export")
    elif _q(drive.from_export_mm) > stroke or drive.from_export_mm < travel:
        issues.append("usable_from_export")
    if drive.finger_limit_kg is None:
        missing.append("finger_limit")
    elif finger > _q(drive.finger_limit_kg):
        issues.append("finger_mass")
    if drive.catalog_kg is not None:
        difference = _q(drive.catalog_kg)-_q(duty.drive.mass_kg)
        result["catalog_minus_model_kg"] = float(difference)
        result["catalog_mass_comparison_kg"] = float(_q(duty.product.mass_kg)+2*_q(duty.finger.mass_kg)
                                                     +_q(drive.catalog_kg))
    if drive.drive_upper_kg is None:
        missing.append("verified_drive_mass")
    elif drive.drive_upper_kg < max(drive.catalog_kg or 0, duty.drive.mass_kg):
        issues.append("drive_mass_bound")
    else:
        result["payload_upper_kg"] = _up(carried+_q(drive.drive_upper_kg))
    force = drive.closing
    if force is None:
        missing.append("closing_envelope")
    else:
        if force.evidence != "bounded":
            missing.append("closing_bounds")
        if force.min_bar > duty.min_bar or force.max_bar < duty.max_bar:
            missing.append("pressure_coverage")
        if duty.projection_mm is None or force.projection_limit_mm < duty.projection_mm:
            missing.append("projection_coverage")
        if force.unit == "pair_sum" and force.weaker_share_min is None:
            missing.append("force_split")
        if not set(missing).intersection({"closing_bounds", "pressure_coverage", "projection_coverage", "force_split"}):
            split = _q(force.weaker_share_min) if force.unit == "pair_sum" else None
            low, high = _q(force.low_N), _q(force.high_N)
            if split:
                low, high = low*split, high*(1-split)
            result.update(per_finger_low_N=float(low), per_finger_high_N=float(high))
            issues.extend(_force_check(duty, load, low, high))
    for key, case in duty.loss_cases.items():
        retained = (drive.retention or {}).get(key)
        if (not retained or retained.evidence != "bounded" or duty.projection_mm is None
                or retained.projection_limit_mm < duty.projection_mm):
            missing.append("retention:"+key)
            continue
        if retained.periods[-1].until_ms < case.supported_ms:
            missing.append("duration:"+key)
        periods = result["loss"][key] = []
        for phase, start, end, period in retained.split(case):
            failures = _force_check(duty, losses[key][phase], _q(period.low_N), _q(period.high_N))
            periods.append(dict(phase=phase, start_ms=start, end_ms=end, issues=failures))
            if failures and "retention:"+key not in issues:
                issues.append("retention:"+key)
    if drive.risk is None:
        missing.append("risk")
    return result


def _contact_bounds(duty, patches, cg, offset, area_bound=None):
    origin = [(a+b)/2 for a, b in zip(patches[0]["center_mm"], patches[1]["center_mm"])]
    minus, plus = [p["center_mm"] for p in patches]
    if max(abs(minus[i]-plus[i]) for i in (0, 2)) > 1e-6:
        raise ValueError("non-opposed patch centres require a separate moment balance")
    lever = [abs(_q(c)-_q(o))+_q(e) for c, o, e in zip(cg, origin, duty.lever_error_mm)]
    radius = (_q(plus[1])-_q(minus[1]))/2-_q(offset)
    if radius <= 0:
        raise ValueError("contact span lost to position error")
    outer = min(p["outer_radius_mm"] for p in patches)
    if duty.torsion_arm_mm and duty.torsion_arm_mm > outer:
        raise ValueError("claimed friction arm lies outside the contact patches")
    area = min(p["area_mm2"] for p in patches)
    if area_bound is not None:
        area = min(area, area_bound)
    if duty.pad_pressure and duty.pad_pressure.area_lower_mm2 > area+1e-9:
        raise ValueError("claimed pressure area exceeds available single-side support")
    return origin, lever, radius, outer, area


def _phases(duty, lever, radius, mass_kg):
    load = _load(duty, lever, radius, mass_kg)
    losses = {key: {phase: _load(duty, lever, radius, mass_kg, stop=case, holding=phase == "holding")
                    for phase in ("stopping", "holding")} for key, case in duty.loss_cases.items()}
    all_loads = [load, *(row for phases in losses.values() for row in phases.values())]
    issues = []
    limits = []
    if duty.wall_limit_N is not None:
        limits.append(_q(duty.wall_limit_N))
    if duty.pad_pressure:
        limits.append(duty.pad_pressure.force_limit())
    for row in all_loads:
        maximum = min(limits)-_q(row["force_abs_N"][1]) if limits else None
        row["maximum_preload_N"] = None if maximum is None else math.floor(maximum*10**6)/10**6
        if maximum is not None and _q(row["required_preload_N"] or row["translation_only_preload_N"]) > maximum:
            issues.append("empty_force_window")
    issues = list(dict.fromkeys(issues))
    return load, losses, all_loads, issues


def screen_loads(req, report, moved, finger, product, product_pose, patches):
    duty = req.contact.loads
    capture = req.contact.readback
    _bind(duty.drive, capture.drive, moved)
    _bind(duty.finger, capture.finger, [finger])
    _bind(duty.product, capture.product, [product])
    cg = apply(product_pose, tuple(duty.product.center_mm))
    offset = req.pickup.products[req.contact.product].error_mm
    land = report["pickup"].get("land")
    origin, lever, radius, outer, area = _contact_bounds(
        duty, patches, cg, offset, land["min_area_mm2"] if land else None)
    limits = [v for patch in patches for v in patch["x_range_mm"]]
    tip = report["slider_tip_x_mm"]
    tip_to_contact = max(abs(v-tip) for v in limits)
    if duty.projection_mm is not None and max(abs(v-duty.projection_datum_x_mm) for v in limits) > duty.projection_mm+1e-6:
        raise ValueError("stated projection does not cover the measured contact patches")
    mass = _q(duty.product.mass_kg)+_q(duty.product_extra_kg)
    load, losses, all_loads, issues = _phases(duty, lever, radius, mass)
    missing = []
    if duty.evidence != "documented":
        missing.append("documented_duty")
    if not losses:
        missing.append("loss_cases")
    if duty.wall_limit_N is None:
        missing.append("wall_limit")
    if duty.pad_pressure and duty.pad_pressure.evidence != "documented":
        missing.append("documented_pad_pressure")
    if any(r["required_preload_N"] is None for r in all_loads):
        missing.append("torsion_envelope")
    scores, options = {}, {}
    for key, drive in duty.candidates.items():
        row = options[key] = _candidate(duty, drive, req.pickup.travel_mm, load, losses)
        if not (issues or missing or row["issues"] or row["missing"]):
            scores[key] = Priorities(drive.risk, drive.total_cost_minor, drive.manufacturing, drive.installation)
    comparison = shortlist(scores, cost_field="total_cost_minor")
    chosen = comparison["preferred"][0] if comparison["status"] == "preferred_for_review" else None
    tests = _test_plan(duty, load, losses, _q(outer))
    _resize_trials(req, report, product, tests)
    return dict(status="candidate_for_review" if chosen else "unresolved", selected=chosen,
                scope="fixed_orientation_translation", issues=issues, missing=missing, patches=patches,
                product_center_mm=cg, contact_midpoint_mm=origin, lever_abs_mm=list(map(_up, lever)),
                half_span_lower_mm=float(radius), tip_to_patch_max_mm=tip_to_contact,
                preload_trials=tests,
                support_area_ceiling_mm2=area, arm_ceiling_mm=outer,
                nominal=load, loss=losses, candidates=options,
                model_mass_kg=duty.drive.mass_kg+duty.product.mass_kg+2*duty.finger.mass_kg,
                drive_mass_override=duty.drive.override_mass,
                drive_material_missing=not duty.drive.material.strip() or not duty.drive.database.strip(),
                comparison=comparison, evidence=duty.model_dump(mode="json"),
                production_release=False, motion_authorized=False, purchase_authorized=False)
