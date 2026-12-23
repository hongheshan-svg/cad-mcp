"""气动旋转夹紧：安装座高度、压臂强度与变形、螺钉拉力。夹紧缸参数全部来自调用方（厂家样本）。

受力（静力学和梁的基本式）：
- 缸拉下活塞杆带动压臂压紧工件：缸体受向上反力 F 并受力矩 F·L（L = 杆轴线到压点的水平距离）。
  缸底螺钉单颗拉力 F/4 + F·L/(2·孔距)；安装座固定螺钉同式（孔距取安装座固定孔沿压臂方向的间距）。
- 压臂在杆孔处截面 Z = (B − 孔径)·t²/6，σ = F·L/Z；悬臂挠度 δ = F·L³/(3·E·I)，I = B·t³/12（偏保守）。
"""
import math

from cadmcp import calc, standards
from cadmcp.errors import CHECKS_NOT_PASSED, CadError
from cadmcp.registry.modules import screw_from_library

E = 206000.0
ARM_STRESS = 150.0       # 45# 许用弯曲应力（屈服保守取 300、安全系数 2）
FIX_SCREW = "M8"
PAD_MIN_H, PAD_MAX_H, BASE_MAX_H = 26, 80, 150
STOCK = (12, 16, 20, 25, 30)


def _stop(message):
    return CadError(CHECKS_NOT_PASSED, message, details={"reasons": [message]})


def clamp(library, *, clamp_force_N, rated_force_N, rated_arm_mm, max_arm_mm, reach_mm, stroke_clamp_mm,
          stroke_swing_mm, body_sq_mm, body_h_mm, rod_clamp_mm, rod_thread, rod_thread_len_mm, bottom_screw,
          bottom_pitch_mm, bottom_thread_depth_mm, work_height_mm, height_tol_mm, load_gap_mm, pad_d_mm,
          safety_factor, max_arm_deflection_mm, cylinder_mass_kg, force_at_reach_N, prefix, max_press_N=None):
    # 臂越短出力越大：够不够夹按两值中较小的，强度和受压面按较大的
    low, high = min(rated_force_N, force_at_reach_N), max(rated_force_N, force_at_reach_N)
    if low < clamp_force_N * safety_factor:
        raise _stop(f"缸出力 {low:g} N，小于夹紧力 {clamp_force_N:g}×{safety_factor:g}")
    if reach_mm > min(max_arm_mm, rated_arm_mm):
        raise _stop(f"压点距 {reach_mm:g} 超过样本出力对应臂长 {rated_arm_mm:g} 或最大臂长 {max_arm_mm:g}")
    if max_press_N is not None and high > max_press_N:
        raise _stop(f"缸出力 {high:g} N 超过工件受压面允许值 {max_press_N:g} N，降低气压或换小缸")
    if stroke_clamp_mm / 2 < height_tol_mm + 0.5:
        raise _stop(f"夹紧行程 {stroke_clamp_mm:g} 的一半不够吸收压点高度偏差 ±{height_tol_mm:g}（另留 0.5）")
    total = stroke_clamp_mm + stroke_swing_mm
    if total < load_gap_mm:
        raise _stop(f"松开后抬起量 {total:g} 小于取放间隙 {load_gap_mm:g}")
    edge = reach_mm - pad_d_mm / 2
    if edge < body_sq_mm / 2 + 3:
        raise _stop(f"压点距 {reach_mm:g} 太小：压块内缘须在缸体外缘之外至少 3 mm（缸体半宽 {body_sq_mm / 2:g}）")
    nominal, _, label = standards.tapped_size(rod_thread)
    nut_code = f"NUT-{rod_thread}-thin"
    if nut_code not in library.items:
        raise _stop(f"库里没有 {label} 薄螺母")
    nut = library.get(nut_code)
    nut_h, nut_s = nut.bbox.zmax, float(nut.properties["对边"])
    bd = float(bottom_screw[1:])
    bcbore, bdepth = standards.counterbore(bottom_screw)
    fcbore, fdepth = standards.counterbore(FIX_SCREW)
    base_min = math.ceil(max(bdepth + bd / 2 + 1, fdepth + 5, 12))
    pad_h = max(PAD_MIN_H, math.ceil(base_min + body_h_mm + rod_clamp_mm - work_height_mm))
    base_h = work_height_mm + pad_h - body_h_mm - rod_clamp_mm
    if pad_h > PAD_MAX_H:
        raise _stop(f"压点高度 {work_height_mm:g} 低于缸体可达范围：压块须高 {pad_h} mm（上限 {PAD_MAX_H}），换矮缸或垫高夹具")
    if base_h > BASE_MAX_H:
        raise _stop(f"安装座须高 {base_h:g} mm（上限 {BASE_MAX_H}），压点太高，换长行程缸或另行设计支架")

    width = math.ceil(max(pad_d_mm + 6, nut_s / math.cos(math.radians(30)) + 4, 30))
    hole = nominal + 0.5
    fmax = high
    reasons = []
    for t in STOCK:
        z = (width - hole) * t ** 2 / 6
        sigma = fmax * reach_mm / z
        delta = fmax * reach_mm ** 3 / (3 * E * width * t ** 3 / 12)
        if t + nut_h + 1 > rod_thread_len_mm:
            raise _stop(f"杆端螺纹长 {rod_thread_len_mm:g} 装不下压臂 {t} 加薄螺母 {nut_h:g}" +
                        ("；" + "；".join(reasons) if reasons else ""))
        if sigma <= ARM_STRESS and delta <= max_arm_deflection_mm:
            break
        reasons.append(f"臂厚 {t}：应力 {sigma:.0f} MPa，变形 {delta:.3f} mm")
    else:
        raise _stop("压臂到最厚仍超限：" + "；".join(reasons[-2:]))

    margin = math.ceil(fcbore / 2 + 4)
    fix_x = math.ceil(body_sq_mm / 2 + margin)
    base_l = 2 * (fix_x + margin)
    base_w = max(math.ceil(body_sq_mm + 10), 40)
    fix_y = base_w / 2 - margin
    bottom_force = fmax / 4 + fmax * reach_mm / (2 * bottom_pitch_mm)
    fix_force = fmax / 4 + fmax * reach_mm / (2 * (2 * fix_x))
    hub = math.ceil(width / 2 + 2)
    tip = math.ceil(reach_mm + pad_d_mm / 2 + 3)
    grip = min(12, base_h - bdepth)  # 安装座高时用深沉孔，螺钉只夹持底部一段
    bsel = screw_from_library(library, size=bottom_screw, grip_mm=grip, min_engagement_d=1,
                              max_engagement_mm=bottom_thread_depth_mm - 0.5)
    psel = screw_from_library(library, size="M6", grip_mm=t - standards.counterbore("M6")[1], min_engagement_d=1,
                              max_engagement_mm=10)
    volume = (body_sq_mm ** 2 * body_h_mm + math.pi / 4 * hole ** 2 * rod_clamp_mm) * 1e-9
    return dict(
        force_low_N=low, force_high_N=high,
        base_h=round(base_h, 3), pad_h=pad_h, arm_t=t, arm_w=width, arm_hole=hole, hub=hub, arm_l=hub + tip,
        arm_center=round((tip - hub) / 2, 3), arm_stress_MPa=round(sigma, 2), arm_deflection_mm=round(delta, 5),
        arm_allow_MPa=ARM_STRESS, bottom_screw_N=round(bottom_force, 1),
        bottom_allow_N=round(320 * calc.BOLT_AS[bottom_screw], 1), fix_screw_N=round(fix_force, 1),
        fix_allow_N=round(320 * calc.BOLT_AS[FIX_SCREW], 1), base_l=base_l, base_w=base_w, fix_x=fix_x,
        fix_y=fix_y, half=bottom_pitch_mm / 2, cyl_clear=standards.clearance(bottom_screw), cyl_cbore_d=bcbore,
        cyl_cbore_depth=round(base_h - grip, 3), density=round(cylinder_mass_kg / volume, 1),
        total_stroke=total, released_gap=round(total, 3), nut_code=nut_code, nut_h=nut_h,
        bottom_screw_code=bsel["code"], pad_screw_code=psel["code"])
