"""选型计算（与 CAD 无关）：非标设备里工程师天天做的气缸、伺服+丝杠、同步带、螺栓校核。

每个计算返回带公式过程的"计算书"（steps），结论可直接审核；选型表为通用参考值，
最终以厂家样本为准（结果里会注明）。单位：N、mm、kg、s、MPa、N·m、kg·m²。
"""
from __future__ import annotations

import json
import math
import re
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict, Field

from .errors import SPEC_INVALID, CadError
from .blind_screw import INPUTS as _SCREW_DIMENSIONS, blind_screw
from .seat_fit import AXIAL_INPUTS, GUIDE_LIMITS, PROFILE_LIMITS, _REQUIRED as _SEAT_DIMENSIONS, seat_fit
from .insert_cover import COVER_INPUTS
from .insert_fit import _REQUIRED as _INSERT_DIMENSIONS, insert_fit
from .slot_travel import _plate_sweep, common_slot_travel, plate_travel_probes
from .slot_directions import directed_slot_travel

G = 9.81

# 气缸缸径系列（ISO 15552 / 小型缸）与对应活塞杆径
CYL_BORES = {10: 4, 12: 6, 16: 6, 20: 8, 25: 10, 32: 12, 40: 16, 50: 20, 63: 20, 80: 25, 100: 25, 125: 32}

# 通用低惯量 AC 伺服（3000 rpm 额定，参考值）：功率 W → (额定转矩, 最大转矩, 转子惯量 kg·m², 法兰)
SERVOS = {
    50: (0.16, 0.48, 0.025e-4, 40), 100: (0.32, 0.95, 0.051e-4, 40), 200: (0.64, 1.91, 0.14e-4, 60),
    400: (1.27, 3.82, 0.26e-4, 60), 750: (2.39, 7.16, 0.87e-4, 80), 1000: (3.18, 9.55, 1.6e-4, 80),
    1500: (4.77, 14.3, 2.3e-4, 100), 2000: (6.37, 19.1, 3.0e-4, 100),
}
SCREW_LEADS = [2, 4, 5, 10, 16, 20, 25, 32]
STEEL_DENSITY = 7850.0

# 螺栓：应力截面积 As (mm²)；性能等级 → 屈服强度 (MPa)
BOLT_AS = {"M3": 5.03, "M4": 8.78, "M5": 14.2, "M6": 20.1, "M8": 36.6, "M10": 58.0, "M12": 84.3,
           "M16": 157.0, "M20": 245.0}
BOLT_YIELD = {"8.8": 640.0, "10.9": 940.0, "12.9": 1100.0}


class CalculationParameterBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    model: str = Field(min_length=1)
    parameter: str = Field(min_length=1)


class Report:
    def __init__(self, kind: str, inputs: dict[str, Any]):
        self.kind, self.inputs = kind, inputs
        self.steps: list[dict[str, Any]] = []
        self.warnings: list[str] = []

    def step(self, item: str, formula: str, value: float, unit: str = "") -> float:
        self.steps.append({"item": item, "formula": formula, "value": round(value, 6), "unit": unit})
        return value

    def done(self, result: dict[str, Any], selection: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"ok": True, "kind": self.kind, "inputs": self.inputs, "steps": self.steps, "result": result,
                "selection": selection or {}, "warnings": self.warnings,
                "note": "选型表为通用参考值，最终型号以厂家样本核对"}


def _req(p: dict[str, Any], *keys: str) -> None:
    miss = [k for k in keys if k not in p]
    if miss:
        raise CadError(SPEC_INVALID, f"missing calc inputs: {miss}")


# ---------------- 气缸 ----------------
def cylinder(p: dict[str, Any]) -> dict[str, Any]:
    """气缸缸径。load_kg 或 force_N；orientation=horizontal（导轨上推动，μ）/vertical（举升）；
    pressure_MPa 默认 0.5；load_rate 负载率默认 水平 0.7、垂直 0.5（动态）；direction push/pull。"""
    orient = p.get("orientation", "horizontal")
    P = float(p.get("pressure_MPa", 0.5))
    eta = float(p.get("load_rate", 0.7 if orient == "horizontal" else 0.5))
    r = Report("cylinder", dict(p))
    if "force_N" in p:
        F = r.step("负载力", "给定", float(p["force_N"]), "N")
    else:
        _req(p, "load_kg")
        m = float(p["load_kg"])
        if orient == "vertical":
            F = r.step("负载力", "F = m·g", m * G, "N")
        else:
            mu = float(p.get("friction", 0.1))
            F = r.step("负载力", f"F = μ·m·g（μ={mu:g}）", mu * m * G, "N")
    pull = p.get("direction", "push") == "pull"
    D_req = r.step("理论缸径", f"D = √(4F / (π·P·η))，P={P:g}MPa，η={eta:g}", math.sqrt(4 * F / (math.pi * P * eta)), "mm")
    bore = next((b for b in CYL_BORES if b >= D_req and (not pull or (b * b - CYL_BORES[b] ** 2) >= D_req ** 2)), None)
    if bore is None:
        raise CadError(SPEC_INVALID, f"load too large for cylinder series (D≥{D_req:.1f})", hint="改用电缸/液压或多缸")
    rod = CYL_BORES[bore]
    area = math.pi / 4 * (bore * bore - (rod * rod if pull else 0))
    out = r.step("所选缸径理论输出力", f"F' = P·A，A = π/4·{'(D²-d²)' if pull else 'D²'}", P * area, "N")
    r.step("实际负载率", "F / F'", F / out)
    if F / out > eta + 1e-9:
        r.warnings.append("负载率超过推荐值")
    stroke = p.get("stroke_mm")
    sel = {"bore": bore, "rod": rod, "stroke": stroke, "model_hint": f"缸径{bore} 行程{stroke}" if stroke else f"缸径{bore}"}
    if stroke and orient == "vertical" and float(stroke) > 10 * bore:
        r.warnings.append("细长行程垂直安装，需校核活塞杆压杆稳定或加导向")
    if p.get("speed_mm_s") and float(p["speed_mm_s"]) > 500:
        r.warnings.append("速度 >500 mm/s，需选缓冲型气缸并校核动能")
    return r.done({"required_bore_mm": round(D_req, 2), "force_N": round(F, 1), "output_N": round(out, 1)}, sel)


# ---------------- 伺服 + 滚珠丝杠 / 同步带 ----------------
def _motion_profile(stroke: float, v: float, ta: float) -> tuple[float, float, float]:
    """梯形速度曲线：返回 (实际最高速度, 加速时间, 匀速时间)；行程不够时变三角形。"""
    if v * ta >= stroke:  # 加速段+减速段距离 = v·ta
        v = stroke / ta
        return v, ta, 0.0
    return v, ta, (stroke - v * ta) / v


def _drive(r: Report, p: dict[str, Any], lead: float, J_extra: float, eff: float):
    m = float(p["load_kg"])
    orient = p.get("orientation", "horizontal")
    mu = float(p.get("friction", 0.01))  # 直线导轨
    stroke, v = float(p["stroke_mm"]), float(p["speed_mm_s"])
    ta = float(p.get("accel_time_s", 0.2))
    dwell = float(p.get("dwell_s", 0.5))
    sf = float(p.get("safety_factor", 1.5))
    max_ratio = float(p.get("max_inertia_ratio", 10))
    v, ta, tc = _motion_profile(stroke, v, ta)
    r.step("最高速度", "梯形曲线（行程不足时为三角形）", v, "mm/s")
    rpm = r.step("电机转速", "N = v / 导程 × 60", v / lead * 60, "rpm")
    if rpm > 3000:
        r.warnings.append(f"电机转速 {rpm:.0f} rpm 超过额定 3000 rpm")
    F = r.step("轴向负载力", "F = m·g" if orient == "vertical" else f"F = μ·m·g（μ={mu:g}）",
               m * G if orient == "vertical" else mu * m * G, "N")
    T_L = r.step("负载转矩", f"T_L = F·Ph / (2π·η)，η={eff:g}", F * lead / 1000 / (2 * math.pi * eff), "N·m")
    J_load = r.step("负载惯量（折算到电机）", "J_L = m·(Ph/2π)² + J_传动件",
                    m * (lead / 1000 / (2 * math.pi)) ** 2 + J_extra, "kg·m²")
    alpha = r.step("角加速度", "α = 2π·N/60 / t_a", (rpm * 2 * math.pi / 60) / ta, "rad/s²")
    cycle = 2 * ta + tc + dwell
    T_hold = T_L if orient == "vertical" else 0.0
    res = {"rpm": round(rpm, 1), "J_load_kgm2": float(f"{J_load:.4g}"), "cycle_s": round(cycle, 3)}
    sel: dict[str, Any] = {}
    for W, (Tr, Tp, Jm, flange) in SERVOS.items():
        T_a = (J_load + Jm) * alpha / eff
        T_peak = T_a + T_L
        T_dec = T_L - T_a
        T_rms = math.sqrt((T_peak ** 2 * ta + T_L ** 2 * tc + T_dec ** 2 * ta + T_hold ** 2 * dwell) / cycle)
        if Tr >= T_rms * sf and Tp >= T_peak * sf and J_load / Jm <= max_ratio:
            r.step("加速转矩（含转子惯量）", f"T_a = (J_L + J_M)·α / η，J_M={Jm:.3e}", T_a, "N·m")
            r.step("峰值转矩", "T_pk = T_a + T_L", T_peak, "N·m")
            r.step("有效转矩", "√((Tpk²·ta + T_L²·tc + (T_L−T_a)²·ta + T_hold²·t_dwell) / t_cycle)", T_rms, "N·m")
            r.step("所选电机", f"{W}W：额定 {Tr} ≥ {sf:g}×T_rms，最大 {Tp} ≥ {sf:g}×T_pk", W, "W")
            r.step("惯量比", f"J_L / J_M ≤ {max_ratio:g}", J_load / Jm)
            res.update(T_rms_Nm=round(T_rms, 3), T_peak_Nm=round(T_peak, 3))
            sel = {"servo_W": W, "rated_Nm": Tr, "peak_Nm": Tp, "inertia_ratio": round(J_load / Jm, 2),
                   "flange": flange, "model_hint": f"{flange}法兰 {W}W"}
            break
    else:
        T_a = J_load * alpha / eff
        res.update(T_rms_Nm=None, T_peak_Nm=round(T_a + T_L, 3))
        r.warnings.append("通用系列中无满足条件的电机：加减速器、减小惯量或延长加速时间")
    if orient == "vertical":
        r.warnings.append("垂直轴需选带抱闸电机")
        sel["brake"] = True
    return res, sel


def screw_drive(p: dict[str, Any]) -> dict[str, Any]:
    """伺服+滚珠丝杠。必填 load_kg、stroke_mm、speed_mm_s；可选 lead_mm（不填按转速≤3000 自动选）、
    screw_diameter_mm（默认 16）、screw_length_mm（默认 行程+100）、accel_time_s、dwell_s、orientation、safety_factor。"""
    _req(p, "load_kg", "stroke_mm", "speed_mm_s")
    r = Report("screw_drive", dict(p))
    v = float(p["speed_mm_s"])
    lead = float(p["lead_mm"]) if "lead_mm" in p else next((L for L in SCREW_LEADS if v / L * 60 <= 3000), SCREW_LEADS[-1])
    r.step("导程", "给定" if "lead_mm" in p else "取使 N≤3000rpm 的最小标准导程", lead, "mm")
    d = float(p.get("screw_diameter_mm", 16))
    Ls = float(p.get("screw_length_mm", float(p["stroke_mm"]) + 100))
    J_s = r.step("丝杠惯量", "J = π·ρ·L·d⁴ / 32", math.pi * STEEL_DENSITY * Ls / 1000 * (d / 1000) ** 4 / 32, "kg·m²")
    n_crit = r.step("丝杠危险转速（两端支撑-固定）", "Nc ≈ 1.2e8·d / L²·0.8", 1.2e8 * d / Ls ** 2 * 0.8, "rpm")
    res, sel = _drive(r, p, lead, J_s, float(p.get("efficiency", 0.9)))
    if res["rpm"] > n_crit:
        r.warnings.append(f"转速超过丝杠危险转速 {n_crit:.0f} rpm：加大丝径或缩短跨距")
    sel["screw"] = f"Φ{d:g}×{lead:g}（导程）×{Ls:g}"
    return r.done(res, sel)


def belt_drive(p: dict[str, Any]) -> dict[str, Any]:
    """伺服+同步带直线模组。必填 load_kg、stroke_mm、speed_mm_s；可选 pulley_pd_mm（带轮节径，默认 30）、
    pulley_kg（每只带轮质量，默认 0.15）、belt_kg（默认 0.2）。"""
    _req(p, "load_kg", "stroke_mm", "speed_mm_s")
    r = Report("belt_drive", dict(p))
    D = float(p.get("pulley_pd_mm", 30))
    lead = r.step("每转行程", "π·D", math.pi * D, "mm")
    mp, mb = float(p.get("pulley_kg", 0.15)), float(p.get("belt_kg", 0.2))
    J_p = r.step("带轮+带惯量", "2·(m_p·D²/8) + m_b·(D/2)²", 2 * mp * (D / 1000) ** 2 / 8 + mb * (D / 2000) ** 2, "kg·m²")
    res, sel = _drive(r, p, lead, J_p, float(p.get("efficiency", 0.95)))
    if res["rpm"] < 300:
        r.warnings.append("电机转速偏低，建议加减速机以改善惯量比与分辨率")
    sel["pulley"] = f"节径 {D:g}"
    return r.done(res, sel)


# ---------------- 螺栓 ----------------
def _bolt_number(name: str, value: Any) -> float:
    if type(value) not in (int, float):
        raise CadError(SPEC_INVALID, f"bolt {name} must be a number")
    try:
        x = float(value)
    except OverflowError as exc:
        raise CadError(SPEC_INVALID, f"bolt {name} is outside the numeric range") from exc
    if not math.isfinite(x):
        raise CadError(SPEC_INVALID, f"bolt {name} must be finite")
    return x


def bolt(p: dict[str, Any]) -> dict[str, Any]:
    """粗牙螺栓组校核。tension_N 和 shear_N 为总载荷大小，至少一项为正才可判定。
    friction 默认 0.15，preload_ratio 默认 0.7（预紧力/屈服），safety_factor 默认 1.5。
    不校核细牙、内螺纹啮合长度或缓冲器安装。"""
    if not isinstance(p, dict):
        raise CadError(SPEC_INVALID, "bolt inputs must be a dictionary")
    fields = {"size", "count", "grade", "tension_N", "shear_N", "friction", "preload_ratio", "safety_factor"}
    if unknown := p.keys() - fields:
        raise CadError(SPEC_INVALID, f"unsupported bolt inputs: {sorted(map(str, unknown))}")
    _req(p, "size", "count")
    if not isinstance(p["size"], str) or type(p.get("grade", "8.8")) not in (str, float):
        raise CadError(SPEC_INVALID, "expected a coarse bolt size and a supported strength grade")
    size = p["size"].upper()
    grade = str(p.get("grade", "8.8"))
    if size not in BOLT_AS or grade not in BOLT_YIELD:
        raise CadError(SPEC_INVALID, f"unsupported bolt {size} {grade}", hint=f"size {sorted(BOLT_AS)}; grade {sorted(BOLT_YIELD)}")
    count = _bolt_number("count", p["count"])
    if count <= 0 or not count.is_integer():
        raise CadError(SPEC_INVALID, "bolt count must be a positive integer")
    n = int(p["count"])
    tension = _bolt_number("tension_N", p.get("tension_N", 0))
    shear = _bolt_number("shear_N", p.get("shear_N", 0))
    mu = _bolt_number("friction", p.get("friction", 0.15))
    ratio = _bolt_number("preload_ratio", p.get("preload_ratio", 0.7))
    sf = _bolt_number("safety_factor", p.get("safety_factor", 1.5))
    if min(tension, shear) < 0:
        raise CadError(SPEC_INVALID, "bolt tension_N and shear_N must be nonnegative")
    if mu <= 0 or not 0 < ratio < 1 or sf < 1:
        raise CadError(SPEC_INVALID, "bolt requires friction > 0, 0 < preload_ratio < 1 and safety_factor >= 1")
    r = Report("bolt", dict(p))
    if not (tension or shear):
        r.warnings.append("未提供非零载荷，无法校核。请补充轴向拉力 tension_N 或横向剪力 shear_N。")
        return r.done({"pass": False})
    As, Re = BOLT_AS[size], BOLT_YIELD[grade]
    Fp = r.step("单个螺栓预紧力", f"Fp = k·Re·As，k={p.get('preload_ratio', 0.7)}", ratio * Re * As, "N")
    r.warnings.append("仅按居中均载、单摩擦面及名义预紧力初筛。未计预紧离散、损失、偏载和防松，不可据此定扭矩。")
    ok = True
    clamp = Fp
    res: dict[str, Any] = {"preload_N": round(Fp, 0)}
    if tension:
        Ft = r.step("单个螺栓轴向载荷", "F / n", tension / n, "N")
        # Bound bolt tension and clamp loss separately without assuming a
        # stiffness split. A high preload can consume the tensile reserve.
        cap = r.step("单钉外拉力限值", "(Re·As − Fp) / SF", (Re * As - Fp) / sf, "N")
        if min(Ft, cap) <= 0:
            raise CadError(SPEC_INVALID, "bolt tension or capacity below numeric resolution")
        clamp = r.step("剩余夹紧力下界", "Fp − SF·F / n", _bolt_number("clamp", Fp-sf*Ft), "N")
        res["tension_utilization"] = round(_bolt_number("tension_utilization", Ft / cap), 3)
        ok &= Ft <= cap and clamp > 0
        if Ft > cap:
            r.warnings.append("单钉外拉力超过名义预紧后的保守拉力余量。")
        if clamp <= 0:
            r.warnings.append("无法确认接合面保持压紧，不能计入摩擦抗滑能力。")
    if shear:
        need = r.step("所需摩擦力", "F_shear·SF", _bolt_number("required friction", shear * sf), "N")
        have = r.step("螺栓组摩擦力下界", f"n·max(剩余夹紧力, 0)·μ，μ={mu:g}",
                      _bolt_number("friction capacity", n * max(clamp, 0.) * mu), "N")
        if have <= 0 and clamp > 0:
            raise CadError(SPEC_INVALID, "bolt friction capacity below numeric resolution")
        if have > 0:
            res["slip_utilization"] = round(_bolt_number("slip_utilization", need / have), 3)
        ok &= need <= have
        if need > have:
            r.warnings.append("摩擦不足以传递横向力：加大规格/数量，或加定位销/止口承剪")
    res["pass"] = bool(ok)
    return r.done(res, {"bolt": f"{n}×{size} {grade}级"} if ok else {})


def slot_travel(p: dict[str, Any]) -> dict[str, Any]:
    """Geometric clearance only, signed in the rod-relative-to-slot frame."""
    if "slots" not in p or set(p) - {"slots", "plate_probe_margin_mm", "plate_sweep"}:
        raise CadError(SPEC_INVALID, "slot_travel expects slots and optional plate_probe_margin_mm and plate_sweep")
    try:
        result = common_slot_travel(p["slots"])
        if "plate_sweep" in p:
            result["plate_sweep"] = _plate_sweep(p["slots"], p["plate_sweep"])
        if "plate_probe_margin_mm" in p:
            result["plate_probes"] = plate_travel_probes(p["slots"], p["plate_probe_margin_mm"])
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc
    r = Report("slot_travel", dict(p))
    if "plate_probes" in result:
        r.warnings.append("试验位移以固定杆、移动槽板为准。越界姿态仅用于虚拟干涉验证，禁止用于设备动作或生产装配。")
    if "plate_sweep" in result and not result["plate_sweep"]["covers_requested_range"]:
        r.warnings.append("槽板目标行程未满足预留间隙。修改槽端后须重新核对边距、余壁和强度。")
    for i, slot in enumerate(result["slots"], 1):
        r.step(f"槽 {i} 径向间隙 c", "(槽宽 − 杆径) / 2", slot["radial_clearance_mm"], "mm")
        if slot["interval_mm"] is not None:
            r.step(f"槽 {i} 圆弧余量 a", "√(c² − 横向偏移²)", slot["arc_allowance_mm"], "mm")
            for label, sign, limit in zip(("下限", "上限"), ("−", "+"), slot["interval_mm"], strict=True):
                r.step(f"槽 {i} {label}", f"−轴向偏移 {sign} (圆心距 / 2 + a)", limit, "mm")
    _slot_summary(r, result)
    return dict(r.done(result), note="区间表示杆相对槽的轴向位移，含接触边界。未核实承载、夹紧、制造公差与周边干涉。")


def _slot_summary(r: Report, result: dict):
    if result["interval_mm"] is None:
        r.warnings.append("各杆无共同可行位置，检查槽宽、杆径及偏移。")
    else:
        r.step("共同跨度", "最小上限 − 最大下限", result["span_mm"], "mm")
        if not result["zero_feasible"]:
            r.warnings.append("初始位置超出共同区间。")
        if not result["span_mm"]:
            r.warnings.append("仅有一个接触位置，无移动余量。")


def directed_travel_report(p: dict[str, Any]) -> dict[str, Any]:
    if set(p) != {"slots", "axis", "moving"}:
        raise CadError(SPEC_INVALID, "directed_slot_travel expects slots, axis and moving")
    try:
        result = directed_slot_travel(**p)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc
    r = Report("directed_slot_travel", dict(p))
    for i, slot in enumerate(result["slots"], 1):
        r.step(f"槽 {i} 径向间隙 c", "(槽宽 − 杆径) / 2", slot["radial_clearance_mm"], "mm")
        formula = "横向偏移绝对值" if slot["parallel"] else "max(0, 轴向偏移绝对值 − 圆心距 / 2)"
        r.step(f"槽 {i} 固定方向偏距 b", formula, slot["fixed_distance_mm"], "mm")
        if slot["interval_mm"] is not None:
            r.step(f"槽 {i} 圆弧余量 a", "√(c² − b²)", slot["arc_allowance_mm"], "mm")
            center = "杆减槽偏移" if p["moving"] == "plate" else "槽减杆偏移"
            radius = "(圆心距 / 2 + a)" if slot["parallel"] else "a"
            for label, sign, limit in zip(("下限", "上限"), ("−", "+"), slot["interval_mm"], strict=True):
                r.step(f"槽 {i} {label}", f"{center} {sign} {radius}", limit, "mm")
    _slot_summary(r, result)
    return dict(r.done(result), note="按指定移动件和方向求共同位移，含接触边界。未核实夹紧、承载、公差或周边干涉。")


def cylinder_seat(p: dict[str, Any]) -> dict[str, Any]:
    """Centred pilot and shoulder, plus a bound on in-plane relative translation."""
    try:
        gaps = seat_fit(p)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc
    r = Report("seat_fit", dict(p))
    r.step("直壁单侧余量", "(槽宽 − 两削平面距离) / 2", gaps["side_gap_mm"], "mm")
    r.step("端壁余量", "孔心到端壁距离 − 肩部半径", gaps["end_gap_mm"], "mm")
    r.step("肩部轮廓余量", "取直壁、端壁及落入槽根象限的削平端点至圆弧余量的最小值",
           gaps["profile_gap_mm"], "mm")
    r.step("导向孔径向余量", "(导向孔径 − 导向外径) / 2", gaps["radial_gap_mm"], "mm")
    r.step("最小名义余量", "min(肩部轮廓余量, 导向孔径向余量)", gaps["min_gap_mm"], "mm")
    if "pose" in p:
        r.step("装配轴线偏心", "肩部中心至导向孔轴线距离", gaps["pose_offset_mm"], "mm")
        r.step("装配转角", "削平面与槽壁的锐角或零度、直角", gaps["pose_angle_deg"], "°")
        r.step("轴向位置差", "沿孔轴正向从孔口到肩部", gaps["pose_axial_mm"], "mm")
        r.step("总平移上界", "装配偏心 + 附加平移上界", gaps["total_offset_mm"], "mm")
        r.step("总转角上界", "min(90°, 装配转角 + 附加转角上界)", gaps["total_angle_deg"], "°")
    radial = "导向孔径向余量"
    if "finished_radial_gap_mm" in gaps:
        r.step("成品导向径向余量", "(成品孔径下限 − 成品导向外径上限) / 2", gaps["finished_radial_gap_mm"], "mm")
        radial = "复核导向径向余量"
        r.step(radial, "min(名义导向径向余量, 成品导向径向余量)", gaps["checked_radial_gap_mm"], "mm")
    rotation = "rotation_bound_deg" in p or "pose" in p
    if rotation:
        r.step("转角包络肩部余量", "对称转角范围内肩部与槽壁的最小间隙", gaps["swept_profile_gap_mm"], "mm")
    profile = "转角包络肩部余量" if rotation else "肩部轮廓余量"
    if "checked_profile_gap_mm" in gaps:
        profile = "极限轮廓肩部余量"
        r.step(profile, "槽宽及端距取小，槽根半径、肩径及对边距取大，按给定转角复算", gaps["checked_profile_gap_mm"], "mm")
    r.step("余量下界", f"min({profile}, {radial}) − 平移上界", gaps["remaining_mm"], "mm")
    if rotation and gaps["contact_angle_deg"] is not None:
        r.step("首次不能保证正间隙的转角", "计入平移上界和已声明尺寸界限，在 0 至 90 度内反求", gaps["contact_angle_deg"], "°")
    if width := gaps.get("width_check"):
        r.step("要求最小间隙", "用户给定的装配后截面间隙下限", width["required_gap_mm"], "mm")
        limit = gaps["max_total_angle_deg"]
        if limit is not None:
            r.steps.append(dict(item="满足指定间隙的总转角上限", formula="含装配姿态偏角，按截面扫掠包络在 0 至 90 度反求",
                                value=limit, unit="°", full_precision=True))
        if width["blockers"]:
            reasons = {"radial": "导向孔与外圆", "end": "槽端壁与肩部"}
            names = "、".join(reasons[k] for k in width["blockers"])
            r.warnings.append(f"{names}余量不足，单独加宽槽无法达到要求。")
        else:
            # A rounded-down lower bound can fail when reapplied to the model.
            r.steps.append(dict(item="成品槽宽下限", formula="计入偏心和要求间隙，取直壁、槽根圆弧及两倍根部半径约束的最大值",
                                value=width["min_finished_width_mm"], unit="mm", full_precision=True))
            if not width["met"]:
                r.warnings.append("成品槽宽未满足指定间隙。按未舍入下限复核公差、侧壁余厚和邻孔，禁止直接改版。")
    if gaps["min_gap_mm"] < 0:
        r.warnings.append("居中截面存在名义干涉，核对肩部、槽根与导向孔。")
    elif gaps["min_gap_mm"] == 0:
        r.warnings.append("居中截面已接触，无名义余量。")
    elif "finished_radial_gap_mm" in gaps and gaps.get("checked_limiting") == "radial" and gaps["remaining_mm"] <= 0:
        r.warnings.append("计入成品孔径下限、导向外径上限及偏心后无法保证正间隙，复核镀后尺寸及定位。")
    elif "checked_profile_gap_mm" in gaps and gaps["remaining_mm"] <= 0:
        r.warnings.append("计入成品轮廓和安装偏差后无法保证正间隙，复核槽根、肩部及导向尺寸。")
    elif rotation and gaps["remaining_mm"] <= 0:
        r.warnings.append("给定转角及平移范围内无法保证正间隙，需核实安装方向与定位。")
    elif gaps["remaining_mm"] <= 0:
        r.warnings.append("给定平移范围内无法保证正间隙，需按实际偏心方向复核。")
    if "channel_depth_mm" in p:
        r.step("肩部到槽底最小间隙", "轴向位置差 − 轴向偏移上界", gaps["shoulder_gap_min_mm"], "mm")
        r.step("削平段伸出余量下界", "最小肩部间隙 + 削平段长 − 槽深", gaps["flat_reach_margin_mm"], "mm")
        r.step("削平段最小覆盖", "两极限位置下削平段与槽段重叠长度的较小值", gaps["flat_overlap_min_mm"], "mm")
        r.step("导向段最小覆盖", "两极限位置下导向段与孔段重叠长度的较小值", gaps["pilot_overlap_min_mm"], "mm")
        # Disregard roundoff at coincident CAD faces, never use this as a fit allowance.
        eps = 1e-8
        if gaps["shoulder_gap_min_mm"] < -eps:
            r.warnings.append("肩部可能越过槽底，核对端面干涉。")
        if gaps["shoulder_gap_max_mm"] > eps:
            r.warnings.append("肩部可能离开槽底，核对贴合。")
        if gaps["flat_reach_margin_mm"] < -eps:
            r.warnings.append("削平段可能未伸至槽口，核对后续截面。")
        if gaps["flat_overlap_min_mm"] <= eps or gaps["pilot_overlap_min_mm"] <= eps:
            r.warnings.append("无法保证削平段与槽、导向段与孔均有轴向重叠。")
        if "nut_span_mm" in p:
            r.step("夹持跨度差", "肩部到锁母承压面距离 − 孔段厚度", gaps["clamp_slack_mm"], "mm")
            r.step("锁母最小间隙", "夹持跨度差 − 最大肩部间隙", gaps["nut_gap_min_mm"], "mm")
            if gaps["nut_gap_min_mm"] < -eps:
                r.warnings.append("锁母承压面可能侵入座底，核对锁母位置。")
            if gaps["nut_gap_max_mm"] > eps:
                r.warnings.append("锁母承压面可能悬空，核对锁紧行程。")
    elif "pose" in p and abs(gaps["pose_axial_mm"]) > 1e-8:
        r.warnings.append("肩部与孔口轴向基准不重合，需另核轴向覆盖和端面干涉。")
    if "channel_depth_mm" in p:
        return dict(r.done(dict(gaps, geometry_only=True)),
                    note="横截面余量与轴向重叠分列。孔轴朝槽口，未给姿态时肩部贴槽底。锁母随肩部刚性移动。另核尺寸偏差、螺纹、预紧、倾斜及运动。")
    return dict(r.done(dict(gaps, geometry_only=True)),
                note=("转角以削平面平行槽壁为零位，绕导向轴对称变化。未计入的尺寸偏差、镀层、倾斜和轴向运动须另核。"
                      if rotation else "居中且削平面平行槽壁。未计入的尺寸偏差、镀层、转角、轴向位置和运动干涉须另核。"))


def seated_insert(p: dict[str, Any]) -> dict[str, Any]:
    try:
        fit = insert_fit(p)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc
    r = Report("insert_fit", dict(p))
    for item, formula, key in (
        ("最小直径间隙", "孔径下限 − 外径上限", "diametral_min_mm"),
        ("最大直径间隙", "孔径上限 − 外径下限", "diametral_max_mm"),
        ("最小单边余量", "最小直径间隙 / 2 − 轴线平移上界", "remaining_min_mm"),
        ("名义凸出量", "自由长度 − 平底孔深", "nominal_projection_mm"),
        ("最小凸出量", "长度下限 − 深度上限", "projection_min_mm"),
        ("最大凸出量", "长度上限 − 深度下限", "projection_max_mm"),
    ):
        r.step(item, formula, fit[key], "mm")
    if "offset_bound_mm" not in p:
        r.warnings.append("未提供轴线平移上界，仅按同轴计算。")
    if not fit["positive_clearance"]:
        r.warnings.append("不能保证正间隙，须核对实际尺寸、偏心和装入条件。")
    if not fit["always_proud"]:
        r.warnings.append("不能保证凸出，检查平齐或凹入状态。")
    if "cover_overlap_mm3" in fit:
        r.step("封板直壁厚度", "封板厚度 − 背面圆角", fit["cover_land_mm"], "mm")
        r.step("槽根单边名义余量", "(槽宽 − 嵌件直径) / 2", fit["cover_opening_margin_mm"], "mm")
        for label, condition, key in (
            ("名义", "名义外径与凸出量", "cover_overlap_mm3"),
            ("最小", "最小外径与最小凸出量", "cover_overlap_min_mm3"),
            ("最大", "最大外径与最大凸出量", "cover_overlap_max_mm3"),
        ):
            r.step(label + "自由态重叠体积", condition + "，沿凸出方向积分槽外截面积", fit[key], "mm³")
        if fit["cover_overlap_max_mm3"] > 0:
            r.warnings.append("自由态可能与封板重叠。核对预压意图、材料及装配位置，不得据此自动缩短嵌件。")
        if fit["cover_overlap_min_mm3"] == 0:
            r.warnings.append("极限尺寸下可能没有体积重叠。零重叠不区分相切和间隙，须复核实际接触状态。")
        return dict(r.done(fit), note="平底贴合，封板贴座，槽根与嵌件同心。固定封板和圆角尺寸，仅计独立外径、长度和孔深极限。"
                    "形心以封板贴座面槽根圆心为原点，+Y 指向开口，+Z 沿凸出方向。未验证变形、压紧力、密封或寿命。")
    return dict(r.done(fit), note="独立尺寸极限，假定平底贴合、轴线平行、自由态。另核形位、压板、变形与密封试验。")


def screw_stack(p: dict[str, Any]) -> dict[str, Any]:
    try:
        result = blind_screw(p)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc
    r = Report("blind_screw", dict(p))
    r.step("最短伸入", "最短头下长度 − 最大夹持厚度", result["projection_min_mm"], "mm")
    r.step("最长伸入", "最长头下长度 − 最小夹持厚度", result["projection_max_mm"], "mm")
    r.step("螺纹深度余量", "最小螺纹深度 − 最长伸入", result["thread_margin_min_mm"], "mm")
    r.step("底孔直段余量", "最小圆柱段深度 − 最长伸入", result["straight_pilot_margin_min_mm"], "mm")
    if result["failures"]:
        r.warnings.append("轴向尺寸不满足要求 " + ", ".join(result["failures"]))
    if result["basis"] == "nominal":
        r.warnings.append("仅比较名义尺寸，未核公差。")
    if not result["minimum_projection_specified"]:
        r.warnings.append("缺少最小伸入要求。")
    elif not result["length_window"] and not result["grip_window"]:
        r.warnings.append("仅调整头下长或仅调整夹持厚度均无解，须复核孔深、余量和公差。")
    r.warnings.append("伸入量不代表有效啮合。另核螺距、收尾、头部空间、预紧、强度及厂家要求。")
    return r.done(result)


_GROOVE_INPUTS = {"groove_mm", "groove_lower_mm", "groove_upper_mm", "post_mm", "post_lower_mm",
                  "post_upper_mm", "offset_bound_mm", "min_side_gap_mm", "max_total_gap_mm"}


def groove_drawing_bindings(seat_drawing: str, groove_ref: str, post_drawing: str, post_ref: str):
    """Keep nominal and both signed limits tied to the same dimension on each drawing."""
    return {
        prefix + suffix: CalculationParameterBinding(model=model, parameter=f"@dim:{ref}:{field}")
        for prefix, model, ref in (("groove", seat_drawing, groove_ref), ("post", post_drawing, post_ref))
        for suffix, field in (("_mm", "nominal"), ("_lower_mm", "lower"), ("_upper_mm", "upper"))
    }


def groove_fit(p: dict[str, Any]) -> dict:
    """Parallel faces at the same inspection stage. Only the groove may change."""
    from decimal import Decimal

    if set(p) != _GROOVE_INPUTS or any(type(v) not in (int, float) or not -1e6 <= v <= 1e6 for v in p.values()):
        raise CadError(SPEC_INVALID, f"expected finite groove_fit inputs in mm: {sorted(_GROOVE_INPUTS)}")
    d = {k: Decimal(str(v)) for k, v in p.items()}

    def limits(key):
        nominal = d[key + "_mm"]
        lo, hi = (nominal + d[key + suffix] for suffix in ("_lower_mm", "_upper_mm"))
        if nominal <= 0 or not 0 < lo <= hi:
            raise CadError(SPEC_INVALID, f"invalid {key} dimensions")
        return lo, hi

    lo, hi = limits("groove")
    small, large = limits("post")
    shift, gap, cap = d["offset_bound_mm"], d["min_side_gap_mm"], d["max_total_gap_mm"]
    if shift < 0 or gap <= 0 or cap <= 0:
        raise CadError(SPEC_INVALID, "require nonnegative offset and positive gap limits")
    remaining, play = (lo-large)/2-shift, hi-small
    lower, upper = large+2*(shift+gap), small+cap
    failures = []
    if remaining < gap:
        failures.append("side_gap")
    if play > cap:
        failures.append("total_gap")
    report = Report("groove_fit", dict(p))
    report.step("最小单边余量", "(槽最小宽 − 柱最大宽) / 2 − 偏心上界", float(remaining), "mm")
    report.step("最大总间隙", "槽最大宽 − 柱最小宽", float(play), "mm")
    report.step("允许槽宽下限", "柱最大宽 + 2 × (偏心上界 + 所需单边余量)", float(lower), "mm")
    report.step("允许槽宽上限", "柱最小宽 + 总间隙上限", float(upper), "mm")
    window = None
    if lower < upper:
        window = dict(min_mm=float(lower), max_mm=float(upper), tolerance_mm=float(upper-lower))
    else:
        report.warnings.append("无正宽度公差带，须重新评估定位误差、配合件公差或间隙要求。")
    if failures:
        report.warnings.append("当前尺寸不满足输入条件。反推结果需另建试验版本复核。")
    return dict(report.done(dict(geometry_only=True, remaining_min_mm=float(remaining),
                                 total_gap_max_mm=float(play), groove_window=window, failures=failures)),
                note="只适用同一验收工序的平行直壁。另核形位、镀层、导入、夹紧及承载。")


def unmet_requirements(report: dict) -> list[str]:
    from .insert_fit import unmet_requirements as insert_requirements

    if report["kind"] in ("blind_screw", "groove_fit"):
        return report["result"]["failures"]
    return insert_requirements(report)


CALCS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "blind_screw": screw_stack,
    "cylinder": cylinder, "screw_drive": screw_drive, "belt_drive": belt_drive, "bolt": bolt,
    "slot_travel": slot_travel, "directed_slot_travel": directed_travel_report,
    "seat_fit": cylinder_seat, "insert_fit": seated_insert, "groove_fit": groove_fit,
}


def add_library_matches(rep: dict[str, Any], library: Any) -> None:
    """按选型结果附标准件库候选：只取已核对条目（status: verified）。气缸取缸径、行程够用的最小一个规格。"""
    selection = rep["selection"]
    if not selection.get("model_hint"):
        return
    verified = {code: item for code, item in library.items.items() if item.get("status") == "verified"}
    if rep["kind"] == "cylinder":
        need = float(selection.get("stroke") or 0)
        rows = []
        for code, item in verified.items():
            size = re.fullmatch(r"Φ(\d+)×(\d+)", str(item.get("properties", {}).get("规格", "")))
            if item.get("design_role") == "pneumatic_cylinder" and size \
                    and int(size[1]) >= selection["bore"] and int(size[2]) >= need:
                rows.append((int(size[1]), int(size[2]), code))
        rep["library_matches"] = [min(rows)[2]] if rows else []
    else:
        prefix = f"SRV-{selection.get('flange')}-{selection.get('servo_W')}W"
        rep["library_matches"] = [code for code in verified if code == prefix]


def saved_calculation_kind(stem: str) -> str | None:
    number, _, kind = stem.partition("_")
    return kind if number.isascii() and number.isdigit() and kind in CALCS else None


def run(kind: str, params: dict[str, Any]) -> dict[str, Any]:
    if kind not in CALCS:
        raise CadError(SPEC_INVALID, f"unknown calc {kind!r}", hint=f"可用：{sorted(CALCS)}")
    return CALCS[kind](params)


def _bindable_inputs(kind: str, inputs: dict[str, Any]) -> set[str]:
    """Numeric inputs used by this formula branch, including selection and warnings."""
    if kind == "cylinder":
        fields = {"pressure_MPa", "load_rate", "stroke_mm", "speed_mm_s"}
        if "force_N" in inputs:
            return fields | {"force_N"}
        fields.add("load_kg")
        if inputs.get("orientation") != "vertical":
            fields.add("friction")
        return fields
    if kind in ("screw_drive", "belt_drive"):
        fields = {"load_kg", "stroke_mm", "speed_mm_s", "accel_time_s", "dwell_s",
                  "safety_factor", "max_inertia_ratio", "efficiency"}
        if inputs.get("orientation") != "vertical":
            fields.add("friction")
        if kind == "screw_drive":
            return fields | {"lead_mm", "screw_diameter_mm", "screw_length_mm"}
        return fields | {"pulley_pd_mm", "pulley_kg", "belt_kg"}
    if kind == "bolt":
        # A zero load can itself be driven. Only active checks use the factors.
        fields = {"count", "preload_ratio", "tension_N", "shear_N"}
        if inputs.get("shear_N"):
            fields.add("friction")
        if inputs.get("tension_N") or inputs.get("shear_N"):
            fields.add("safety_factor")
        return fields
    if kind == "groove_fit":
        return _GROOVE_INPUTS.copy()
    if kind == "seat_fit":
        limits = (AXIAL_INPUTS | GUIDE_LIMITS | PROFILE_LIMITS.keys() | {"required_gap_mm"}) & inputs.keys()
        return _SEAT_DIMENSIONS | limits | {"offset_bound_mm", "rotation_bound_deg"}
    if kind == "insert_fit":
        return _INSERT_DIMENSIONS | {"offset_bound_mm"} | (COVER_INPUTS & inputs.keys())
    if kind == "blind_screw":
        return _SCREW_DIMENSIONS
    if kind in {"slot_travel", "directed_slot_travel"}:
        return set()  # Nested slot records have no top-level scalar parameter.
    raise ValueError(f"unknown calculation kind {kind!r}")


def bound_inputs(inputs: dict[str, Any], bindings: dict[str, CalculationParameterBinding],
                 *, kind: str) -> dict[str, float]:
    allowed = _bindable_inputs(kind, inputs)
    if any(b.parameter.startswith("@dim:") for b in bindings.values()):
        seat, post = bindings.get("groove_mm"), bindings.get("post_mm")
        if kind != "groove_fit" or not seat or not post:
            raise ValueError("drawing dimension bindings require both groove_fit dimensions")
        refs = [b.parameter.removeprefix("@dim:").removesuffix(":nominal") for b in (seat, post)]
        expected = groove_drawing_bindings(seat.model, refs[0], post.model, refs[1])
        if (not refs[0].endswith(".width") or refs[1] not in {"overall_x", "overall_y", "overall_z"}
                or {k: b for k, b in bindings.items() if b.parameter.startswith("@dim:")} != expected):
            raise ValueError("groove_fit needs nominal, lower and upper from each matching drawing dimension")
    values = {}
    for argument in bindings:
        if argument not in allowed:
            raise ValueError(f"{argument} is not an active numeric input for {kind} with these inputs")
        value = inputs.get(argument)
        try:
            number = float(value)
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValueError(f"{argument} needs a numeric value before it can be linked to a model parameter") from exc
        if isinstance(value, bool) or not math.isfinite(number):
            raise ValueError(f"{argument} needs a finite numeric value before it can be linked to a model parameter")
        if kind == "bolt" and argument == "count" and (number <= 0 or not number.is_integer()):
            raise ValueError("bolt count requires a positive integer")
        values[argument] = number
    return values


def verify_calculation(report: dict[str, Any], kind: str) -> dict[str, Any]:
    inputs = report["inputs"]
    if report.get("kind") != kind or not isinstance(inputs, dict):
        raise ValueError("计算类别或输入与工作区记录不符")
    checked = run(kind, inputs)
    actual = {key: report[key] for key in checked}
    # 旧计算书的 model_hint 写的是具体型号；只差这一项时仍按一致处理。
    selection, saved = checked.get("selection") or {}, actual.get("selection") or {}
    if "model_hint" in selection:
        legacy = (f"SC{selection['bore']}x{selection['stroke']}" if kind == "cylinder" and selection.get("stroke")
                  else f"SRV-{selection['flange']}-{selection['servo_W']}W" if "servo_W" in selection else None)
        if legacy and saved.get("model_hint") == legacy:
            checked["selection"] = {**selection, "model_hint": legacy}
    if json.dumps(actual, sort_keys=True, allow_nan=False) != json.dumps(checked, sort_keys=True, allow_nan=False):
        raise ValueError("计算书与当前公式复算结果不一致")
    if "library_matches" in report:
        library_matches = report["library_matches"]
        if not isinstance(library_matches, list) or any(not isinstance(code, str) for code in library_matches):
            raise ValueError("工作区选型候选格式无效")
        checked["library_matches"] = library_matches
    return checked


def to_markdown(rep: dict[str, Any]) -> str:
    lines = [f"# 计算书：{rep['kind']}", "", "## 输入", ""]
    lines += [f"- {k}: {v}" for k, v in rep["inputs"].items()]
    lines += ["", "## 计算过程", "", "| 项目 | 公式 | 数值 | 单位 |", "|---|---|---|---|"]
    for s in rep["steps"]:
        value = str(s["value"]) if s.get("full_precision") else format(s["value"], "g")
        lines.append(f"| {s['item']} | {s['formula']} | {value} | {s['unit']} |")
    lines += ["", "## 结论", ""] + [f"- {k}: {v}" for k, v in {**rep["result"], **rep["selection"]}.items()]
    if rep["warnings"]:
        lines += ["", "## 注意", ""] + [f"- {w}" for w in rep["warnings"]]
    lines += ["", f"> {rep['note']}"]
    return "\n".join(lines) + "\n"
