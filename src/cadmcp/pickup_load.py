"""Load bounds for two coplanar cups in fixed-orientation translation.

Only axial reactions resist pitch. No credit for yaw torque, antagonistic
shear or load sharing of the residual roll couple. Never a lifting approval.
"""
from fractions import Fraction
from itertools import product
import math
from typing import Annotated, Literal

from pydantic import Field

from .drawing_delivery import Digest, Label
from .ir.common import Strict
from .learn.tripod import Coordinate
from .model_payload import CarriedPart, DensityPayload, Magnitude, ModelPayload, NativePayload, Positive, estimate
from .pickup_closure import PickupClosure
from .selection_order import Priorities, shortlist

Rank = Annotated[int, Field(strict=True, ge=0, le=10**12)]


class PickupPayload(Strict):
    sha256: Digest
    basis: Label
    mass_upper_kg: Positive
    center_mm: tuple[Coordinate, Coordinate, Coordinate] | Literal["uniform_step_centroid"]
    center_error_mm: tuple[Magnitude, Magnitude, Magnitude]


class PickupReference(Strict):
    option: Label
    pattern: int = Field(strict=True, ge=0, lt=24, description="对照孔组在 patterns 中的序号，从 0 开始")


class PickupMotionStudy(Strict):
    basis: Label = Field(description="逐轴不可下调的急停、制动及工艺加速度包络依据，仅作灵敏度分析")
    floor_mm_s2: tuple[Magnitude, Magnitude, Magnitude]


class PickupTurn(Strict):
    basis: Label
    pivot_xy_mm: tuple[Coordinate, Coordinate] = Field(description="工件和随行件一起绕该点竖轴掉头，工装不动")

    def opposite(self, x, y):
        px, py = self.pivot_xy_mm
        return 2*px-x, 2*py-y


class PickupDuty(Strict):
    basis: Label = Field(description="水平双吸盘，固定姿态纯平移，载荷及急停包络、多轴同时发生和分担假设")
    evidence: Literal["trial", "documented"]
    payloads: dict[Label, PickupPayload | NativePayload | DensityPayload] = Field(min_length=1, max_length=8)
    common_parts: list[CarriedPart] = Field(default_factory=list, max_length=4,
                                           description="每款主体都随行的零件，各件按工艺坐标定位一次")
    contact_part: Label | None = Field(None, description="吸附共用件时指定其名称，省略则吸附各款主体")
    closure: PickupClosure | None = Field(None, description="上件沿 Z 轴合件与压缩行程诊断。仅返回对照，不出图")
    half_turn: PickupTurn | None = None
    motion_study: PickupMotionStudy | None = None
    preserve: PickupReference | None = None
    accel_abs_mm_s2: tuple[Magnitude, Magnitude, Magnitude]
    factor: float = Field(strict=True, gt=1, le=100, allow_inf_nan=False)
    vacuum_min_kpa: float = Field(strict=True, gt=0, le=101.325, allow_inf_nan=False,
                                 description="吸盘处最小压差绝对值，含管路损失、泄漏和气源波动")


class PickupCapacity(Strict):
    basis: Label = Field(description="同表面和真空条件下，单杯法向、切向及横滚力矩归一化之和不超过 1 的联合包络依据")
    evidence: Literal["trial", "documented"]
    vacuum_required_kpa: float = Field(strict=True, gt=0, le=101.325, allow_inf_nan=False)
    normal_N: Positive
    lateral_N: Positive
    roll_Nmm: Positive
    residual_risk: Rank
    total_cost_minor: Rank | None = None
    manufacturing: Rank | None = None
    installation: Rank | None = None


def check_inputs(t, variants):
    if not t.duty:
        if any(o.capacity for o in t.options):
            raise ValueError("a cup capacity needs a pickup duty")
        return
    d = t.duty
    if d.preserve and (d.preserve.option not in {o.name for o in t.options} or d.preserve.pattern >= len(t.patterns)):
        raise ValueError("unknown reference pickup option or pattern")
    if {k: p.sha256 for k, p in d.payloads.items()} != {v.name: v.sha256 for v in variants}:
        raise ValueError("bind every payload to its name and registered STEP digest")
    if any(o.capacity and o.capacity.evidence != d.evidence for o in t.options):
        raise ValueError("do not mix trial and documented pickup loads")
    if d.evidence != "trial" and any(isinstance(p, ModelPayload) for p in d.payloads.values()):
        raise ValueError("uniform model estimates are trial inputs only")
    if d.closure and (len(d.common_parts) != 1 or d.contact_part is None):
        raise ValueError("the closure study needs a single carried part as the suction face")
    if d.contact_part is not None and d.contact_part not in {m.name for m in d.common_parts}:
        raise ValueError("contact_part must identify a common part")
    if d.motion_study and any(f > a for f, a in zip(d.motion_study.floor_mm_s2, d.accel_abs_mm_s2)):
        raise ValueError("irreducible acceleration exceeds the specified duty")
    if d.common_parts:
        if any(not isinstance(p, ModelPayload) for p in d.payloads.values()):
            raise ValueError("common parts require model estimates for all variants")
        names = [m.name for m in d.common_parts]
        if len(names) != len(set(names)) or set(names) & set(d.payloads):
            raise ValueError("use distinct names for carried components and alternatives")


def resolve_payloads(duty, variants, bodies):
    """Integrate each model once, independent of the number of cup patterns."""
    return {v.name: estimate(p, v, b) for v, b in zip(variants, bodies, strict=True)
            if isinstance(p := duty.payloads[v.name], ModelPayload)}


def _contact_moments(duty, centers, cx, dx, error, plane, z, dz):
    """Exact sign of the least supporting moment, before mass and span scaling."""
    left, right, x, offset, play, top, center, depth_error, ax, az = (
        Fraction(str(v)) for v in (*centers, cx, dx, error, plane, z, dz,
                                   duty.accel_abs_mm_s2[0], duty.accel_abs_mm_s2[2]))
    arms = (right-x-offset-play, x-left-offset-play)
    height = top-center+depth_error
    return [min(arm*(9810-az), arm*(9810+az))-height*ax for arm in arms]


def _case(duty, payload, nominal, plane, centers, y, error, capacity, *, z_bounds=None):
    cx, cy, cz = nominal
    dx, dy, dz = payload.center_error_mm
    left, right = centers
    z_min, z_max = z_bounds if z_bounds is not None else (cz-dz, cz+dz)
    h = plane-z_min
    scale = payload.mass_upper_kg*duty.factor
    ax, ay, az = (a/1000 for a in duty.accel_abs_mm_s2)
    fx, fy = scale*ax, scale*ay
    z_low, z_high = scale*(9.81-az), scale*(9.81+az)
    offset = abs(cy-y)+dy+error
    row = dict(center_mm=list(nominal), mass_upper_kg=payload.mass_upper_kg, height_max_mm=h,
               normal_total_upper_N=z_high, nominal_static_normal_N=[
                   payload.mass_upper_kg*9.81*arm/(right-left) for arm in (right-cx, cx-left)],
               issues=[], cups=[])
    if plane < z_max or right-left <= 2*error or z_low <= 0:
        row["issues"].append("outside_translation_model")
        return row
    # Bound roll about the contact line. The vertical reactions are unilateral.
    # Each cup must tolerate all of this couple and the full longitudinal shear.
    roll = offset*z_high+h*fy
    depth = (z_min, 0.) if z_bounds is not None else (cz, dz)
    moments = _contact_moments(duty, centers, cx, dx, error, plane, *depth)
    for side, moment in zip(("left", "right"), moments, strict=True):
        minimum, maximum, transverse = math.inf, -math.inf, 0.
        # With a positive span each expression is linear-fractional in each
        # uncertain coordinate, so the extremes occur at interval endpoints.
        for sl, sr, sx in product((-1, 1), repeat=3):
            l, r, x = left+sl*error, right+sr*error, cx+sx*dx
            arm = r-x if side == "left" else x-l
            span = r-l
            minimum = min(minimum, (min(arm*z_low, arm*z_high)-h*fx)/span)
            maximum = max(maximum, (max(arm*z_low, arm*z_high)+h*fx)/span)
            transverse = max(transverse, (abs(arm)*fy+offset*fx)/span)
        # A zero moment means lift-off. Subtracting the scaled forces can
        # leave a small positive residue, even at the exact limiting pitch.
        if moment <= 0:
            minimum = float(moment)*scale/(1000*(right-left-2*error))
        shear = math.hypot(fx, transverse)
        cup = dict(side=side, normal_lower_at_max_mass_N=minimum, normal_upper_N=maximum,
                   shear_upper_N=shear, roll_upper_Nmm=roll)
        row["cups"].append(cup)
        if minimum <= 0:
            row["issues"].append(side+"_unloaded")
        elif capacity:
            use = maximum/capacity.normal_N + shear/capacity.lateral_N + roll/capacity.roll_Nmm
            cup.update(combined_use=use, mass_limit_kg=payload.mass_upper_kg/use)
            if use >= 1:
                row["issues"].append(side+"_combined_limit")
    return row


def _sensitivity(duty, cases, inputs, centers, y, error, capacity):
    """Bracket a conditional boundary. Never change the duty used by selection."""
    out = dict(diagnostic_only=True, motion_authorized=False, capacity_authorized=False)
    if not capacity:
        return dict(out, status="no_applicable_capacity")
    if any("outside_translation_model" in c["issues"] for c in cases.values()):
        return dict(out, status="outside_translation_model")
    unloaded = [(name, cup["side"]) for name, c in cases.items() for cup in c["cups"]
                if cup["normal_lower_at_max_mass_N"] <= 0]
    if unloaded:
        out["unloaded"] = unloaded
        out["capacity_only"] = "cannot_restore_contact"
    else:
        peak, name, side = max((cup["combined_use"], name, cup["side"])
                               for name, c in cases.items() for cup in c["cups"])
        out.update(capacity_only="uniform_scaling_trial", exclusive_capacity_multiplier=peak,
                   limiting_variant=name, limiting_side=side)
        if peak < 1:
            return dict(out, status="original_load_passed")

    floor, full = duty.motion_study.floor_mm_s2, duty.accel_abs_mm_s2

    def probe(fraction):
        accel = tuple(max(f, min(a, f+fraction*(a-f))) for f, a in zip(floor, full))
        trial = duty.model_copy(update={"accel_abs_mm_s2": accel})
        rows = {name: _case(trial, p, center, plane, centers, y, error, capacity, z_bounds=bounds)
                for name, (p, center, plane, bounds) in inputs.items()}
        return dict(fraction=fraction, accel_abs_mm_s2=accel,
                    issues={name: r["issues"] for name, r in rows.items() if r["issues"]})

    low = probe(0.)
    if low["issues"]:
        return dict(out, status="irreducible_load_failed", floor=low)
    # With gravity unchanged and every axis bound nondecreasing, the
    # reaction interval widens and shear/roll demand cannot decrease.
    high = dict(fraction=1., accel_abs_mm_s2=full,
                issues={name: c["issues"] for name, c in cases.items() if c["issues"]})
    for _ in range(18):
        mid = probe((low["fraction"]+high["fraction"])/2)
        if mid["issues"]:
            high = mid
        else:
            low = mid
    return dict(out, status="bracketed", passing=low, failing=high)


def _orientation(t, option, xs, play, variants, tops, estimates, turn):
    d, cap = t.duty, option.capacity
    ox, oy = t.center_xy_mm
    issues, cases, inputs = [], {}, {}
    centers = [ox+x for x in xs]
    if cap is not None and d.vacuum_min_kpa < cap.vacuum_required_kpa:
        issues.append("insufficient_vacuum")
        cap = None
    for v, (_, centroid, plane) in zip(variants, tops, strict=True):
        payload = d.payloads[v.name]
        if isinstance(payload, ModelPayload):
            data = estimates[v.name]
            payload = PickupPayload(**{k: data[k] for k in PickupPayload.model_fields})
        center = centroid if payload.center_mm == "uniform_step_centroid" else payload.center_mm
        if turn:
            center = (*turn.opposite(*center[:2]), center[2])
        z_bounds = estimates[v.name]["center_z_bounds_mm"] if d.common_parts else None
        inputs[v.name] = payload, center, plane, z_bounds
        case = cases[v.name] = _case(d, payload, center, plane, centers, oy, t.position_error_mm+play, cap,
                                     z_bounds=z_bounds)
        if d.common_parts:
            # Diagnostic slice only. A pass at fixed masses must never
            # replace the uncertain-mass screen used to choose a layout.
            fixed = payload.model_copy(update={"center_error_mm": estimates[v.name]["center_error_at_upper_masses_mm"]})
            case["at_upper_masses"] = _case(d, fixed, center, plane, centers, oy, t.position_error_mm+play, cap)
        if (not d.common_parts and isinstance(d.payloads[v.name], DensityPayload) and len(case["cups"]) == 2
                and all("mass_limit_kg" in cup for cup in case["cups"])):
            limit = min(cup["mass_limit_kg"] for cup in case["cups"])
            case["exclusive_density_limit_kg_m3"] = limit*1e9/estimates[v.name]["effective_volume_mm3"]
        if case["issues"]:
            issues.append("payload_outside_limits")
    if not option.capacity:
        issues.append("missing_joint_capacity")
    result = dict(cases=cases, issues=list(dict.fromkeys(issues)), evidence=d.evidence,
                  lifting_verified=False, motion_authorized=False, production_release=False)
    if d.motion_study:
        result["sensitivity"] = _sensitivity(d, cases, inputs, centers, oy, t.position_error_mm+play, cap)
    if not issues:
        peak, variant, side = max((cup["combined_use"], name, cup["side"])
                                  for name, case in cases.items() for cup in case["cups"])
        result.update(maximum_use=peak, limiting_variant=variant, limiting_side=side)
    return result


def screen(t, option, xs, play, variants, tops, estimates=None):
    direct = _orientation(t, option, xs, play, variants, tops, estimates, None)
    if not t.duty.half_turn:
        return direct
    other = _orientation(t, option, xs, play, variants, tops, estimates, t.duty.half_turn)
    result = dict(orientations=dict(direct=direct, turned=other), evidence=t.duty.evidence,
                  issues=list(dict.fromkeys(direct["issues"]+other["issues"])),
                  motion_authorized=False, lifting_verified=False, production_release=False)
    if not result["issues"]:
        name, worst = max(result["orientations"].items(), key=lambda pair: pair[1]["maximum_use"])
        result.update(maximum_use=worst["maximum_use"], limiting_orientation=name,
                      limiting_variant=worst["limiting_variant"], limiting_side=worst["limiting_side"])
    return result


def protect_margins(trials, reference):
    """Use the current duty to recompute the reference, never trust a prior pass."""
    # A failed fit can reject the original stock before any pattern is recorded.
    prior = next((r for r in trials if r.get("stock", 0) == 0 and r["option"] == reference.option
                  and r.get("pattern") == reference.pattern), None)
    if prior is None or "load" not in prior or prior.get("travel_issue"):
        return dict(status="reference_geometry_unavailable")

    def margins(row):
        values = {name: row[name] for name in ("minimum_margin_mm", "installation_margin_mm")}
        if "compression_margin_mm" in row:
            values["compression_margin_mm"] = row["compression_margin_mm"]
        if "ports" in row:
            values["gap_margin_mm"] = row["ports"]["gap_margin_mm"]
            for side, end in row["ports"]["ends"].items():
                values[side+"_engagement_mm"] = end["engagement_margin_mm"]
        else:
            values["minimum_fit_mm"] = row["minimum_fit_mm"]
        if "key" in row:
            values["key_web_mm"] = row["key"]["web_margin_mm"]
            values["reverse_stock_mm"] = min(row["key"]["reverse_stock_mm"].values())
        if "maximum_use" in prior["load"]:
            values["combined_reserve"] = 1-row["load"]["maximum_use"]
        return values

    floors = margins(prior)
    for row in trials:
        if "issue" in row:
            continue
        current = margins(row)
        losses = {k: floor-current[k] for k, floor in floors.items() if current[k] < floor}
        if losses:
            row.update(issue="reference_margins", lost_margins=losses)
    return dict(status="compared", floors=floors, reference=reference.model_dump(),
                reference_load_issues=prior["load"]["issues"])


def compare(options):
    scores = {}
    for o in options:
        c = o.capacity
        scores[o.name] = Priorities(c.residual_risk, c.total_cost_minor, c.manufacturing, c.installation)
    return shortlist(scores, cost_field="total_cost_minor")
