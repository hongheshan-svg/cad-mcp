"""短距平带输送段：牵引力、扭矩功率、滚筒轴弯扭、带速节拍、侧板变形。带和减速电机参数由调用方（厂家样本）给出。

计算（Euler 带传动与梁、圆轴基本式，经验取值单独注明）：
- 带上产品数 n = ceil(C / 节距)；带速 v = 节距/节拍。
- 牵引力 F_u = μ·g·(m_产品 + m_带上段) + (m_产品 + m_带上段)·v/t_a。
- 不打滑紧边 T1 = F_u·k/(k−1)，k = e^(μ_鼓·π)；松边 T2 = T1 − F_u；预紧以 T2 为下限。
- 驱动轴扭矩 T = F_u·(D+t_带)/2；电机扭矩要求 ≥ T·S，功率 P = F_u·v/η。
- 轴：两轴承间简支，径向力 R = T1+T2 按跨中集中力（偏保守）：M = R·L/4，当量应力
  σ = 32·sqrt(M² + 0.75·T²)/(π·d³)；跨中挠度 δ = R·L³/(48·E·I)。
- 侧板：支腿间距内简支、均布载荷（带、产品、托板各一半），δ = 5·w·L⁴/(384·E·I)，I = t·h³/12。
"""
import math

from cadmcp import standards
from cadmcp.errors import CHECKS_NOT_PASSED, CadError
from cadmcp.registry.modules import screw_from_library

E_STEEL, E_AL, G = 206000.0, 69000.0, 9.81
SIDE_T = 15            # 侧板厚（轴承座孔须容下轴承宽）
SHAFT_STRESS = 80.0    # 45# 调质轴许用当量应力（偏保守取值）
BEARINGS = ((20, "BRG-6004"), (25, "BRG-6005"), (30, "BRG-6006"))
BED_T = 10


def _stop(message):
    return CadError(CHECKS_NOT_PASSED, message, details={"reasons": [message]})


def _five(v):
    return 5 * math.ceil(v / 5 - 1e-9)


def conveyor(library, *, centre_mm, belt_width_mm, belt_thickness_mm, belt_mass_kg_m2, belt_min_pulley_mm,
             belt_allow_N_mm, drum_d_mm, product_mass_kg, product_len_mm, product_width_mm, pitch_mm, takt_s,
             accel_time_s, belt_friction, drum_friction, efficiency, motor_rpm, motor_torque_Nm, motor_power_W,
             motor_flange_mm, motor_len_mm, motor_screw, motor_pitch_mm, motor_bore_mm, motor_bore_depth_mm,
             motor_mass_kg, motor_has_speed_control, support_span_mm, safety_factor, takeup_percent,
             max_side_deflection_mm, max_shaft_deflection_mm, prefix):
    if drum_d_mm < belt_min_pulley_mm:
        raise _stop(f"滚筒直径 {drum_d_mm:g} 小于带的最小带轮直径 {belt_min_pulley_mm:g}")
    if pitch_mm < product_len_mm:
        raise _stop(f"产品节距 {pitch_mm:g} 小于产品长度 {product_len_mm:g}（本结构不支持积放）")
    drum_len = belt_width_mm + 10
    inner = drum_len + 8  # 两端各 4 mm 隔套
    if product_width_mm > inner - 4:
        raise _stop(f"产品宽 {product_width_mm:g} 超过两侧板间净宽 {inner:g} 减 4（本模板侧板高出带面兼作挡边）")
    if support_span_mm > centre_mm:
        raise _stop("支腿间距不能大于中心距")

    count = math.ceil(centre_mm / pitch_mm)
    speed = pitch_mm / 1000 / takt_s  # m/s
    product_total = count * product_mass_kg
    belt_top_kg = belt_mass_kg_m2 * belt_width_mm * centre_mm * 1e-6
    moving = product_total + belt_top_kg
    pull = belt_friction * G * moving + moving * speed / accel_time_s
    k = math.exp(drum_friction * math.pi)
    t1 = pull * k / (k - 1)
    t2 = t1 - pull
    radial = t1 + t2
    torque = pull * (drum_d_mm + belt_thickness_mm) / 2000
    rpm_need = speed * 60 / (math.pi * (drum_d_mm + belt_thickness_mm) / 1000)
    power = pull * speed / efficiency
    if motor_rpm < rpm_need:
        raise _stop(f"电机输出转速 {motor_rpm:g} 低于需要的 {rpm_need:.1f} rpm")
    if not motor_has_speed_control and motor_rpm > 1.15 * rpm_need:
        raise _stop(f"电机无调速时输出转速 {motor_rpm:g} 超过需要值 {rpm_need:.1f} 的 115%")

    reasons = []
    for d, bearing in BEARINGS:
        if motor_bore_mm != d:
            continue
        brg = library.get(bearing)
        od = brg.bbox.size[0]
        brg_w = brg.bbox.size[2]
        if drum_d_mm < od + 10:
            reasons.append(f"滚筒直径 {drum_d_mm:g} 装不下轴承 {bearing}（外径 {od:g} 加壁厚 5）")
            continue
        span = inner + SIDE_T
        moment = radial * span / 4
        sigma = 32 * math.sqrt(moment ** 2 + 0.75 * (torque * 1000) ** 2) / (math.pi * d ** 3)
        delta = radial * span ** 3 / (48 * E_STEEL * math.pi * d ** 4 / 64)
        break
    else:
        raise _stop(f"电机空心孔径须为 20/25/30（配 6004/6005/6006 轴承），收到 {motor_bore_mm:g}"
                    + ("；" + "；".join(reasons) if reasons else ""))

    motor_half = motor_pitch_mm / 2
    screw_d = float(motor_screw[1:])
    if motor_half * math.sqrt(2) - screw_d / 2 < od / 2 + 3:
        raise _stop(f"电机安装孔距 {motor_pitch_mm:g} 与轴承座孔 Φ{od:g} 间壁厚不足 3")
    if motor_half + screw_d > motor_flange_mm / 2:
        raise _stop("电机安装孔距超出法兰")

    top = max(drum_d_mm / 2 + 12, motor_half + screw_d + 4)
    bottom = max(od / 2 + 12, motor_half + screw_d + 4, 45)
    height = top + bottom
    travel = takeup_percent / 100 * centre_mm
    end = max(od / 2 + 12, motor_half + screw_d + 6, travel + 14)
    length = centre_mm + 2 * end

    # 侧板变形：支腿间距内均布载荷；电机自重作用在驱动端（靠近支腿，忽略其弯矩）
    bed_l = math.floor(centre_mm - drum_d_mm - 10)
    if bed_l < 40:
        raise _stop(f"中心距 {centre_mm:g} 太小，放不下滚筒间托板")
    bed_kg = bed_l * inner * BED_T * 2700e-9
    w = G * (moving + bed_kg) / 2 / support_span_mm
    inertia = SIDE_T * height ** 3 / 12
    side_delta = 5 * w * support_span_mm ** 4 / (384 * E_AL * inertia)

    # 轴段（自电机端）：空心轴伸出段 / 侧板内段 / 隔套段 / 滚筒 / 隔套段 / 侧板内段
    ext = motor_bore_depth_mm
    drive_steps = [ext, SIDE_T + 4, drum_len, 4 + SIDE_T]
    idler_axle_l = inner
    journal = 4 + brg_w
    bed_x = [round(-bed_l / 2 + bed_l * f, 1) for f in (0.15, 0.85)]
    bed_screw = "M5"
    bed_sel = screw_from_library(library, size=bed_screw, grip_mm=SIDE_T - standards.counterbore(bed_screw)[1],
                                 min_engagement_d=1.5, max_engagement_mm=20)
    motor_sel = screw_from_library(library, size=motor_screw, grip_mm=8, min_engagement_d=1,
                                   max_engagement_mm=SIDE_T - 1)
    axle_screw = "M8"
    axle_sel = screw_from_library(library, size=axle_screw, grip_mm=SIDE_T, min_engagement_d=1,
                                  max_engagement_mm=16)
    mount_x = [-support_span_mm / 2, support_span_mm / 2]
    if support_span_mm / 2 + 8 > length / 2:
        raise _stop("支腿间距超出侧板长")
    axle_end = -centre_mm / 2
    slot_l = round(2 * travel, 2)
    side_c = (top - bottom) / 2  # 侧板几何中心相对轴线的高度
    left_holes = [[centre_mm / 2 + x, round(y - side_c, 3)] for x in (-motor_half, motor_half)
                  for y in (-motor_half, motor_half)]
    return dict(
        count=count, speed_m_s=round(speed, 4), pull_N=round(pull, 2), tight_N=round(t1, 2), slack_N=round(t2, 2),
        radial_N=round(radial, 2), torque_Nm=round(torque, 3), torque_need_Nm=round(torque * safety_factor, 3),
        power_W=round(power, 2), power_need_W=round(power * safety_factor, 2), rpm_need=round(rpm_need, 2),
        belt_tension_N_mm=round(t1 / belt_width_mm, 3), shaft_d=d, bearing=bearing, bearing_od=od,
        bearing_w=brg_w, shaft_stress_MPa=round(sigma, 3), shaft_stress_allow_MPa=SHAFT_STRESS,
        shaft_deflection_mm=round(delta, 5), side_deflection_mm=round(side_delta, 5),
        drum_len=drum_len, inner=inner, side_t=SIDE_T, side_h=round(height, 3), side_l=round(length, 3),
        side_c=round(side_c, 3), slot_x=round(axle_end, 3), slot_l=round(slot_l + 8.5, 2), travel=round(travel, 2),
        bore_x=centre_mm / 2, bore_y=round(-side_c, 3), bed_l=bed_l, bed_t=BED_T,
        bed_y=round(drum_d_mm / 2 - BED_T / 2 - side_c, 3), bed_x=bed_x,
        bed_holes=[[x, round(drum_d_mm / 2 - BED_T / 2 - side_c, 3)] for x in bed_x],
        bed_side=[[x, BED_T / 2] for x in bed_x],
        slot_y=round(-side_c, 3), mount_x=mount_x, mount_holes=[[x, SIDE_T / 2] for x in mount_x],
        motor_holes=left_holes, motor_half=motor_half,
        ext=ext, side_step=SIDE_T + 4, drum_step=drum_len,
        axle_tap=14, spacer_od=d + 6, journal_d=d, journal_l=journal, idler_mid_d=d + 5, idler_bore_d=d + 8,
        belt_z=drum_d_mm / 2, idler_x=axle_end, motor_y0=-(inner / 2 + SIDE_T),
        drive_y0=-(inner / 2 + SIDE_T + ext), bed_w=inner,
        motor_density=round(motor_mass_kg / (motor_flange_mm ** 2 * motor_len_mm * 1e-9), 1),
        belt_density=round(belt_mass_kg_m2 / (belt_thickness_mm / 1000), 1),
        axle_l=idler_axle_l, mount_screw_len=axle_sel["length"],
        bed_screw_code=bed_sel["code"], motor_screw_code=motor_sel["code"], axle_screw_code=axle_sel["code"])
