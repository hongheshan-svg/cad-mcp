"""X-Z 气缸取放：推力、力矩、下垂、动能、节拍、Z 轴连接板应力变形。气缸参数全部由调用方按厂家样本给出。

坐标：X 轴沿装配 +X 伸出，Z 轴向下伸出。力矩矩心取 X 缸体前端面（导向处），弯曲按两根导杆悬臂梁。"""
import math

from cadmcp import standards
from cadmcp.errors import CHECKS_NOT_PASSED, CadError
from cadmcp.registry.modules import screw_from_library

G = 9.81
AL_E, STEEL_E = 69000.0, 206000.0  # MPa
AL_DENSITY = 2700.0  # kg/m³


def _stop(message):
    return CadError(CHECKS_NOT_PASSED, message, details={"reasons": [message]})


def _five(value):
    return 5 * math.ceil(value / 5 - 1e-9)


def _cbore(screw):
    return standards.counterbore(screw)


def transfer(library, *, x_model, x_source, x_body_l_mm, x_body_w_mm, x_body_h_mm, x_plate_t_mm, x_plate_w_mm,
             x_plate_h_mm, x_plate_gap_mm, x_stroke_mm, x_guide_rod_mm, x_rod_pitch_mm, x_extend_force_N,
             x_retract_force_N, x_total_mass_kg, x_moving_mass_kg, x_allow_kinetic_J, x_max_speed_mm_s,
             x_plate_screw, x_plate_pitch_w_mm, x_plate_pitch_h_mm, x_plate_thread_depth_mm, x_mount_screw,
             x_mount_pitch_l_mm, x_mount_pitch_w_mm, x_mount_thread_depth_mm, x_time_s, z_model, z_source,
             z_body_l_mm, z_body_w_mm, z_body_h_mm, z_plate_t_mm, z_plate_w_mm, z_plate_h_mm, z_plate_gap_mm,
             z_stroke_mm, z_guide_rod_mm, z_rod_pitch_mm, z_extend_force_N, z_retract_force_N, z_total_mass_kg,
             z_moving_mass_kg, z_allow_kinetic_J, z_max_speed_mm_s, z_plate_screw, z_plate_pitch_w_mm,
             z_plate_pitch_h_mm, z_plate_thread_depth_mm, z_mount_screw, z_mount_pitch_l_mm, z_mount_pitch_w_mm,
             z_mount_thread_depth_mm, z_time_s, x_allow_moment_Nm, x_guide_play_mm, tool_mass_kg,
             tool_cg_drop_mm, tool_pitch_x_mm, tool_pitch_y_mm, grip_time_s, cycle_time_s, load_rate, friction, max_deflection_mm,
             allow_stress_MPa, prefix):
    for a, pitch_w, pitch_l, screw, w, length in (
            ("X", x_mount_pitch_w_mm, x_mount_pitch_l_mm, x_mount_screw, x_body_w_mm, x_body_l_mm),
            ("Z", z_mount_pitch_w_mm, z_mount_pitch_l_mm, z_mount_screw, z_body_w_mm, z_body_l_mm)):
        d = float(screw[1:])
        if pitch_w + d > w or pitch_l + d > length:
            raise _stop(f"{a} 轴缸体安装螺孔超出缸体外形，核对样本孔距")
    for a, pw, ph, screw, w, h in (
            ("X", x_plate_pitch_w_mm, x_plate_pitch_h_mm, x_plate_screw, x_plate_w_mm, x_plate_h_mm),
            ("Z", z_plate_pitch_w_mm, z_plate_pitch_h_mm, z_plate_screw, z_plate_w_mm, z_plate_h_mm)):
        d = float(screw[1:])
        if pw + d > w or ph + d > h:
            raise _stop(f"{a} 轴端板螺孔超出端板外形，核对样本孔距")

    # ---- Z 轴连接板：上部孔接 X 端板，下部从背面接 Z 缸体 ----
    x_cb, x_cd = _cbore(x_plate_screw)
    z_cb, z_cd = _cbore(z_mount_screw)
    x_d, z_d = float(x_plate_screw[1:]), float(z_mount_screw[1:])
    bracket_t = max(12, math.ceil(max(x_cd, z_cd) + max(x_d, z_d) / 2 + 3))
    # Z 螺钉头在连接板背面，须在 X 端板下缘以下才装得进、拧得到
    uz = _five(x_plate_h_mm / 2 + z_cb / 2 + 2 + z_mount_pitch_l_mm / 2)
    u_top = -_five(max(x_plate_h_mm / 2, x_plate_pitch_h_mm / 2 + x_cb / 2 + 6))
    u_bot = _five(uz + z_mount_pitch_l_mm / 2 + z_cb / 2 + 6)
    bracket_w = _five(max(x_plate_w_mm, x_plate_pitch_w_mm + x_cb + 12, z_mount_pitch_w_mm + z_cb + 12))
    bracket_h = u_bot - u_top

    # ---- 末端连接板 ----
    zp_cb, zp_cd = _cbore(z_plate_screw)
    tool_t = max(12, math.ceil(zp_cd + float(z_plate_screw[1:]) / 2 + 3))
    tool_l = _five(max(z_plate_h_mm, tool_pitch_x_mm + 18, z_plate_pitch_h_mm + zp_cb + 8))
    tool_w = _five(max(z_plate_w_mm, tool_pitch_y_mm + 18, z_plate_pitch_w_mm + zp_cb + 8))
    need = zp_cb / 2 + 3 + 2
    clash = [(sx, sy) for sx in (-1, 1) for sy in (-1, 1)
             if math.hypot((tool_pitch_x_mm - z_plate_pitch_h_mm) / 2 * sx,
                           (tool_pitch_y_mm - z_plate_pitch_w_mm) / 2 * sy) < need]
    if clash:
        raise _stop(f"末端 M6 孔与 Z 端板沉头孔重叠（中心距须 ≥ {need:g} mm）：改末端孔距 tool_pitch，或换气爪安装板")

    # ---- 质量与力 ----
    bracket_kg = bracket_h * bracket_w * bracket_t * 1e-9 * AL_DENSITY
    tool_kg = tool_l * tool_w * tool_t * 1e-9 * AL_DENSITY
    m_z = z_moving_mass_kg + tool_kg + tool_mass_kg  # Z 轴运动质量
    m_x = x_moving_mass_kg + bracket_kg + z_total_mass_kg + tool_kg + tool_mass_kg  # X 轴运动质量（含整个 Z 轴）
    sx, sz = x_stroke_mm / 1000, z_stroke_mm / 1000
    ax, az = 4 * sx / x_time_s ** 2, 4 * sz / z_time_s ** 2
    vx, vz = 2 * sx / x_time_s, 2 * sz / z_time_s
    fx = m_x * (friction * G + ax)
    fz_up = m_z * (G + az + friction * G)
    fz_down = max(m_z * (az - G), 0.0) + m_z * friction * G
    # ---- X 全伸出：力矩与下垂 ----
    gap_ext = x_plate_gap_mm + x_stroke_mm  # 缸体前端面到端板背面
    # 各质量重心距端板背面的水平距离 mm
    x_bracket = x_plate_t_mm + bracket_t / 2
    x_zaxis = x_plate_t_mm + bracket_t + z_body_h_mm / 2
    # 端板与导杆自重按端板中心计（导杆重心更靠后，偏保守）
    loads = [(x_moving_mass_kg, x_plate_t_mm / 2), (bracket_kg, x_bracket), (z_total_mass_kg, x_zaxis),
             (tool_kg + tool_mass_kg, x_zaxis)]
    weight = G * sum(m for m, _ in loads)
    a_cg = sum(m * x for m, x in loads) / sum(m for m, _ in loads)
    moment = weight * (gap_ext + a_cg) / 1000
    # 加减速附加力矩：按互锁，X 只在 Z 缩回时动、Z 只在 X 停止时动，两者不同时出现
    z_front = uz + z_body_l_mm / 2 + z_plate_gap_mm  # Z 缩回时端板背面在 X 导向中心以下的距离
    hanging = [(z_total_mass_kg - z_moving_mass_kg, uz), (z_moving_mass_kg, z_front + z_plate_t_mm / 2),
               (tool_kg, z_front + z_plate_t_mm + tool_t / 2),
               (tool_mass_kg, z_front + z_plate_t_mm + tool_t + tool_cg_drop_mm)]
    moment_x = ax * (bracket_kg * abs(u_top + u_bot) / 2 + sum(m * down for m, down in hanging)) / 1000
    moment_z = m_z * az * (gap_ext + x_zaxis) / 1000
    moment_total = moment + max(moment_x, moment_z)
    ei = STEEL_E * 2 * math.pi * x_guide_rod_mm ** 4 / 64
    rod = gap_ext
    tip = weight * (rod ** 3 / 3 + rod ** 2 * a_cg / 2) / ei  # 导杆端挠度（端力 + 端力矩 W·a）
    slope = weight * (rod ** 2 / 2 + rod * a_cg) / ei
    droop_rod = tip + slope * x_zaxis
    # ---- Z 轴连接板：X 端板下缘以下的外伸段 ----
    weight_z = G * (z_total_mass_kg + tool_kg + tool_mass_kg)
    arm = bracket_t / 2 + z_body_h_mm / 2  # Z 轴重心到连接板中面
    m_br = weight_z * arm  # N·mm
    # 应力另计加减速：Z 加速加重端部，或 X 加速使悬挂件对 X 端板下缘产生弯矩
    m_dyn = max(m_z * az * arm, ax * sum(m * max(down - x_plate_h_mm / 2, 0) for m, down in hanging))
    stress = 6 * (m_br + m_dyn) / (bracket_w * bracket_t ** 2)
    free = max(uz - x_plate_h_mm / 2, 1.0)  # 外伸长度取到螺钉组中心
    inertia = bracket_w * bracket_t ** 3 / 12
    theta = m_br * free / (AL_E * inertia)
    deflect = m_br * free ** 2 / (2 * AL_E * inertia)  # 连接板端部水平位移
    # 竖直下垂：板的转角把 Z 轴重心（距中面 arm）往下带
    droop_bracket = theta * arm
    droop = x_guide_play_mm + droop_rod + droop_bracket
    cycle = 2 * x_time_s + 4 * z_time_s + 2 * grip_time_s

    # ---- 螺钉 ----
    pick = lambda size, grip, depth: screw_from_library(library, size=size, grip_mm=grip, min_engagement_d=1,
                                                        max_engagement_mm=depth - 0.5)["code"]
    base_t = max(15, math.ceil(_cbore(x_mount_screw)[1] + float(x_mount_screw[1:]) / 2 + 3))
    x_m_d = _cbore(x_mount_screw)[0]
    f_d = _cbore("M8")[0]
    # 安装板前端不超过缸体前端面：Z 轴连接板缩回时就在缸体前方向下伸出
    base_w = _five(max(x_body_w_mm, x_mount_pitch_w_mm + x_m_d) + 2 * (f_d + 8))
    base_l = _five(x_body_l_mm + f_d + 16)
    base_cx = x_body_l_mm / 2 - base_l / 2
    x_screw = pick(x_mount_screw, base_t - _cbore(x_mount_screw)[1], x_mount_thread_depth_mm)
    xp_screw = pick(x_plate_screw, bracket_t - x_cd, x_plate_thread_depth_mm)
    zm_screw = pick(z_mount_screw, bracket_t - z_cd, z_mount_thread_depth_mm)
    zp_screw = pick(z_plate_screw, tool_t - zp_cd, z_plate_thread_depth_mm)
    z_axis_x = x_body_l_mm / 2 + x_plate_gap_mm + x_plate_t_mm + bracket_t + z_body_h_mm / 2
    x_center_z = base_t + x_body_h_mm / 2
    z_bottom = x_center_z - uz - z_body_l_mm / 2  # Z 缸体下端面
    return dict(
        bracket_t=bracket_t, bracket_w=bracket_w, bracket_h=bracket_h, bracket_uc=(u_top + u_bot) / 2,
        uz=uz, xp_u=x_plate_pitch_h_mm / 2, xp_y=x_plate_pitch_w_mm / 2, zm_u0=uz - z_mount_pitch_l_mm / 2,
        zm_u1=uz + z_mount_pitch_l_mm / 2, zm_y=z_mount_pitch_w_mm / 2, zm_z=uz,
        base_t=base_t, base_l=base_l, base_w=base_w, base_cx=base_cx, xm_x=x_mount_pitch_l_mm / 2,
        xm_y=x_mount_pitch_w_mm / 2, frame_x0=base_cx - base_l / 2 + f_d / 2 + 4,
        frame_x1=base_cx + base_l / 2 - f_d / 2 - 4, frame_y=base_w / 2 - f_d / 2 - 4,
        tool_t=tool_t, tool_l=tool_l, tool_w=tool_w, zp_x=z_plate_pitch_h_mm / 2, zp_y=z_plate_pitch_w_mm / 2,
        tool_x=tool_pitch_x_mm / 2, tool_y=tool_pitch_y_mm / 2,
        x_rod_env=min(x_rod_pitch_mm + x_guide_rod_mm, x_body_h_mm, x_body_w_mm),
        z_rod_env=min(z_rod_pitch_mm + z_guide_rod_mm, z_body_h_mm, z_body_w_mm),
        x0=x_body_l_mm / 2 + x_plate_gap_mm, x1=x_body_l_mm / 2 + x_plate_gap_mm + x_stroke_mm,
        x_mid=x_body_h_mm / 2, z0=-z_plate_gap_mm, z1=-z_plate_gap_mm - z_stroke_mm,
        z_back=-z_body_h_mm / 2, z_mid=z_body_l_mm / 2,
        m_x=round(m_x, 4), m_z=round(m_z, 4), x_force=round(fx, 3), x_force_required=round(fx / load_rate, 3),
        x_force_min=min(x_extend_force_N, x_retract_force_N),
        z_force=round(fz_up, 3), z_force_required=round(fz_up / load_rate, 3),
        z_down_required=round(fz_down / load_rate, 3),
        x_load_rate=round(fx / min(x_extend_force_N, x_retract_force_N), 4),
        z_load_rate=round(fz_up / z_retract_force_N, 4),
        a_cg=round(a_cg, 3), moment=round(moment, 4), moment_x=round(moment_x, 4), moment_z=round(moment_z, 4),
        moment_total=round(moment_total, 4), droop_rod=round(droop_rod, 4),
        droop_bracket=round(droop_bracket, 4), droop=round(droop, 4), bracket_deflection=round(deflect, 4),
        stress=round(stress, 3), x_kinetic=round(m_x * vx ** 2 / 2, 5), z_kinetic=round(m_z * vz ** 2 / 2, 5),
        x_speed=round(vx * 1000, 2), z_speed=round(vz * 1000, 2), cycle=round(cycle, 3),
        z_bottom=z_bottom, z_axis_x=z_axis_x,
        xb_density=_density(x_total_mass_kg - x_moving_mass_kg, x_body_l_mm * x_body_w_mm * x_body_h_mm, "X"),
        xp_density=_density(x_moving_mass_kg, x_plate_t_mm * x_plate_w_mm * x_plate_h_mm, "X"),
        zb_density=_density(z_total_mass_kg - z_moving_mass_kg, z_body_l_mm * z_body_w_mm * z_body_h_mm, "Z"),
        zp_density=_density(z_moving_mass_kg, z_plate_t_mm * z_plate_w_mm * z_plate_h_mm, "Z"),
        x_screw=x_screw, xp_screw=xp_screw, zm_screw=zm_screw, zp_screw=zp_screw)


def _density(mass_kg, volume_mm3, axis):
    if mass_kg <= 0:
        raise _stop(f"{axis} 轴运动部分质量须小于整缸质量")
    return round(mass_kg / (volume_mm3 * 1e-9), 1)
