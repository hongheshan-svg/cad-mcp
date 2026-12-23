"""四柱压装工位：立柱、螺钉、板厚、行程和对中。压机参数全部来自调用方（厂家样本），本文件不带任何产品数据。

受力（静力学与梁的基本式，不含经验系数，经验取值单独注明）：
- 强度（立柱、螺纹、螺钉、板应力、接触应力）按设计力 F = 执行元件最大出力（或有依据的限力值）；变形按工作压装力。
- F 由承压座经下板、上板经压机后端面闭合；立柱受拉。偏心 e 时单根立柱最大拉力
  F_柱 = F/4 + F·e/(2·min(PX,PY))。
- 立柱端面攻丝处净截面拉应力 σ = F_柱/(π/4·(D² − d²))；内螺纹剪应力 τ = F_柱/(π·d·Le·0.5)（牙型有效长度系数
  0.5 为偏保守取值）；螺钉 8.8 级拉应力 F_柱/As ≤ 640/n（不计预紧，预紧须另行给定）。
- 板：跨距取立柱对角线、宽取板的较小边的简支梁中点集中力（偏保守，未做板壳计算）：
  σ = 1.5·F·L/(b·t²)，δ = F·L³/(4·E·b·t³)。总张口变形 = 上板δ + 下板δ + 立柱伸长。
"""
import math

from cadmcp import calc, standards
from cadmcp.errors import CHECKS_NOT_PASSED, CadError
from cadmcp.registry.modules import screw_from_library

E = 206000.0
POST_YIELD = 355.0          # 45# 正火屈服强度（GB/T 699）
BOLT_YIELD = 640.0          # 8.8 级
STOCK = (16, 20, 25, 30, 40, 50)
POSTS = (25, 30, 35, 40, 50, 60)
FIX_SCREW = "M8"


def plate_yield(t):
    """Q235 按厚度的屈服强度（GB/T 700）。"""
    return 235.0 if t <= 16 else 225.0 if t <= 40 else 215.0


def _stop(message):
    return CadError(CHECKS_NOT_PASSED, message, details={"reasons": [message]})


def _five(v):
    return 5 * math.ceil(v / 5 - 1e-9)


def press(library, *, press_force_N, actuator_force_N, actuator_pull_N, actuator_mass_kg, stroke_mm, act_body_mm,
          act_len_mm, rod_d_mm, rod_retract_mm, rod_thread, rod_thread_len_mm, act_screw, act_pitch_mm,
          act_thread_depth_mm, rod_play_mm, work_w_mm, work_d_mm, work_h_mm, press_travel_mm, load_gap_mm,
          press_offset_mm, seat_d_mm, seat_h_mm, head_d_mm, hole_pos_mm, set_accuracy_mm, align_tol_mm,
          safety_factor, max_deflection_mm, prefix, limited_force_N=None, force_limit_basis=None):
    if actuator_force_N < press_force_N:
        raise _stop(f"压机样本出力 {actuator_force_N:g} N 小于压装力 {press_force_N:g} N")
    # 强度按执行元件能顶出的最大力（压到底/顶死时出全力）；只有给出可靠限力及依据时才按限力值
    if limited_force_N is None:
        design_force, basis = actuator_force_N, "执行元件样本最大出力"
    else:
        if not (force_limit_basis or "").strip():
            raise _stop("给了 limited_force_N 必须写 force_limit_basis（压力闭环/溢流阀等限力措施及其依据）")
        if not press_force_N <= limited_force_N <= actuator_force_N:
            raise _stop(f"限力值 {limited_force_N:g} N 须在压装力 {press_force_N:g} 与样本出力 {actuator_force_N:g} N 之间")
        design_force, basis = limited_force_N, f"限力值（依据：{force_limit_basis}）"
    act_clear = standards.clearance(act_screw)
    act_cbore, act_depth = standards.counterbore(act_screw)
    if act_pitch_mm / 2 + float(act_screw[1:]) / 2 > act_body_mm / 2 - 1:
        raise _stop(f"压机安装孔距 {act_pitch_mm:g} 超出缸体端面 {act_body_mm:g}")
    if press_offset_mm > min(work_w_mm, work_d_mm) / 2:
        raise _stop(f"压点偏心 {press_offset_mm:g} 超过工件半宽")

    nominal, _, _ = standards.tapped_size(rod_thread)
    rod_tap_depth = math.ceil(rod_thread_len_mm + 1 + nominal / 2 + 1)
    head_l = max(2 * rod_tap_depth + 2, 30)  # 轴端螺孔底孔深不超过压头长一半
    if head_d_mm < nominal + 10:
        raise _stop(f"压头外径 {head_d_mm:g} 小于杆端螺纹 {rod_thread} 加壁厚（至少 {nominal + 10:g}）")

    # 立柱：从细到粗，取螺钉、螺纹、拉应力全过的最小外径
    reasons, chosen = [], None
    for post_d in POSTS:
        px = _five(max(work_w_mm + 20 + post_d, act_body_mm + post_d + 20))
        py = _five(max(work_d_mm + 20 + post_d, act_body_mm + post_d + 20))
        force = design_force / 4 + design_force * press_offset_mm / (2 * min(px, py))
        for screw in ("M8", "M10", "M12"):
            cbore, depth = standards.counterbore(screw)
            d = float(screw[1:])
            engage = 1.5 * d
            sigma_screw = force / calc.BOLT_AS[screw]
            sigma_post = force / (math.pi / 4 * (post_d ** 2 - d ** 2))
            tau = force / (math.pi * d * engage * 0.5)
            if post_d < cbore + 6:
                continue
            if (sigma_screw <= BOLT_YIELD / safety_factor and sigma_post <= POST_YIELD / safety_factor
                    and tau <= 0.6 * POST_YIELD / safety_factor):
                chosen = (post_d, px, py, force, screw, sigma_screw, sigma_post, tau, engage)
                break
            reasons.append(f"Φ{post_d}/{screw}：螺钉 {sigma_screw:.0f}、立柱 {sigma_post:.0f}、螺纹剪 {tau:.0f} MPa")
        if chosen:
            break
    if not chosen:
        raise _stop("立柱到 Φ60、螺钉到 M12 仍不够：" + "；".join(reasons[-3:]))
    post_d, px, py, force, screw, sigma_screw, sigma_post, tau, engage = chosen
    cbore, depth = standards.counterbore(screw)
    d = float(screw[1:])

    seat_screw = "M8"
    seat_cbore = standards.counterbore(seat_screw)
    seat_r = seat_d_mm / 2 - seat_cbore[0] / 2 - 2
    if seat_r < 12:
        raise _stop(f"承压座外径 {seat_d_mm:g} 太小，放不下 {seat_screw} 固定螺钉")

    # 开口高度与行程：上板下面挂压机，缩回时压头底面高出工件 ≥ load_gap
    need_h = seat_h_mm + work_h_mm + load_gap_mm + head_l + rod_retract_mm + act_len_mm
    post_h = math.ceil(need_h - 1e-9)
    gap = post_h - act_len_mm - rod_retract_mm - head_l - seat_h_mm - work_h_mm
    travel = gap + press_travel_mm
    if stroke_mm < travel + 2:
        raise _stop(f"压机行程 {stroke_mm:g} 不够：空行程 {gap:.1f} + 压入 {press_travel_mm:g} + 余量 2")
    # 变形按工作压装力算
    work_force = press_force_N / 4 + press_force_N * press_offset_mm / (2 * min(px, py))
    stretch = work_force * post_h / (E * math.pi / 4 * post_d ** 2)

    plate_l = px + post_d + 10
    plate_w = py + post_d + 10
    fix_x = px / 2 + post_d / 2 + 14
    base_l = _five(2 * (fix_x + 14))
    span, breadth = math.hypot(px, py), min(plate_l, plate_w)

    def plate(label, extra):
        for t in STOCK:
            if t < extra - 1e-9:
                continue
            stress = 1.5 * design_force * span / (breadth * t * t)
            delta = press_force_N * span ** 3 / (4 * E * breadth * t ** 3)
            if stress <= plate_yield(t) / safety_factor and delta <= (max_deflection_mm - stretch) / 2:
                return t, round(stress, 2), round(delta, 5)
        raise _stop(f"{label}厚 {STOCK[-1]} 仍超应力或变形（跨距 {span:.0f}，宽 {breadth:g}，"
                    f"允许总变形 {max_deflection_mm:g}，立柱伸长 {stretch:.3f}）")

    if stretch >= max_deflection_mm:
        raise _stop(f"仅立柱伸长 {stretch:.3f} mm 已超过允许变形 {max_deflection_mm:g}")
    top_t, top_stress, top_delta = plate("上板", depth + d / 2)
    top_t2 = max(top_t, next(t for t in STOCK if t - act_depth >= float(act_screw[1:]) / 2))
    if top_t2 != top_t:
        top_t = top_t2
        top_stress = round(1.5 * design_force * span / (breadth * top_t ** 2), 2)
        top_delta = round(press_force_N * span ** 3 / (4 * E * breadth * top_t ** 3), 5)
    fix_depth = standards.counterbore(FIX_SCREW)[1]
    bot_t, bot_stress, bot_delta = plate("下板", max(depth + d / 2, fix_depth + 4,
                                                  seat_cbore[1] + float(seat_screw[1:]) / 2))

    # 立柱两端螺钉
    def post_screw(t):
        return screw_from_library(library, size=screw, grip_mm=t - depth, min_engagement_d=engage / d,
                                  max_engagement_mm=2.5 * d)
    top_screw, bot_screw = post_screw(top_t), post_screw(bot_t)
    tap_thread = math.ceil(max(top_screw["engagement"], bot_screw["engagement"]) + 2)
    tap_depth = math.ceil(tap_thread + d / 2 + 1)
    if post_h < 2 * tap_depth + d:
        raise _stop(f"立柱长 {post_h} 放不下两端 {screw} 螺纹孔")

    act_screw_sel = screw_from_library(library, size=act_screw, grip_mm=top_t - act_depth, min_engagement_d=1,
                                       max_engagement_mm=act_thread_depth_mm - 0.5)
    act_pull = actuator_pull_N + actuator_mass_kg * 9.81
    act_screw_stress = act_pull / 4 / calc.BOLT_AS[act_screw]
    seat_screw_sel = screw_from_library(library, size=seat_screw, grip_mm=bot_t - seat_cbore[1],
                                        min_engagement_d=1, max_engagement_mm=min(16, seat_h_mm - 5))

    # 对中：装配时靠立柱和压机安装孔的过孔间隙找正，须盖得住孔位误差；残差为杆游隙加找正精度
    adjust = (standards.clearance(screw) - d) / 2 + (act_clear - float(act_screw[1:])) / 2
    need_adjust = 3 * hole_pos_mm
    residual = rod_play_mm + set_accuracy_mm

    volume_m3 = (act_body_mm ** 2 * act_len_mm + math.pi / 4 * rod_d_mm ** 2 * rod_retract_mm) * 1e-9
    return dict(
        design_force_N=design_force, force_basis=basis, act_density=round(actuator_mass_kg / volume_m3, 1), post_d=post_d, post_screw=screw, PX=px, PY=py, post_h=post_h, post_force_N=round(force, 1),
        screw_stress_MPa=round(sigma_screw, 2), post_stress_MPa=round(sigma_post, 2),
        thread_shear_MPa=round(tau, 2), engage_min_mm=engage,
        engage_top_mm=top_screw["engagement"], engage_bottom_mm=bot_screw["engagement"],
        post_tap_thread=tap_thread, post_tap_depth=tap_depth,
        top_t=top_t, bot_t=bot_t, plate_l=plate_l, plate_w=plate_w, base_l=base_l, fix_x=fix_x, fix_y=py / 2,
        top_stress_MPa=top_stress, bot_stress_MPa=bot_stress, top_allow_MPa=round(plate_yield(top_t) / safety_factor, 2),
        bot_allow_MPa=round(plate_yield(bot_t) / safety_factor, 2), top_deflection_mm=top_delta,
        bot_deflection_mm=bot_delta, post_stretch_mm=round(stretch, 5),
        total_deflection_mm=round(top_delta + bot_delta + stretch, 5),
        gap=round(gap, 3), travel=round(travel, 3), travel_ratio=round(travel / stroke_mm, 6),
        daylight=round(work_h_mm + gap, 3), head_l=head_l, rod_thread_depth=math.ceil(rod_thread_len_mm + 1),
        rod_tap_depth=rod_tap_depth,
        actuator_z=bot_t + post_h, seat_r=round(seat_r, 2), seat_screw=seat_screw,
        act_half=act_pitch_mm / 2, act_screw_stress_MPa=round(act_screw_stress, 2),
        act_screw_allow_MPa=round(BOLT_YIELD / safety_factor, 2), act_screw_code=act_screw_sel["code"],
        post_top_code=top_screw["code"], post_bot_code=bot_screw["code"], seat_screw_code=seat_screw_sel["code"],
        adjust_mm=round(adjust, 3), adjust_need_mm=round(need_adjust, 3), residual_mm=round(residual, 4))
