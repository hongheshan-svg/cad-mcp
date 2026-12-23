"""摆动臂：转臂厚度选取，扭矩、动能、载荷、力矩、变形。摆动缸参数全部由调用方按厂家样本给出。"""
import math

from cadmcp import standards
from cadmcp.errors import CHECKS_NOT_PASSED, CadError
from cadmcp.registry.modules import screw_from_library

G = 9.81
AL_DENSITY, AL_E = 2700.0, 69000.0  # kg/m³、MPa（6061-T6）
THICKNESS = (8, 10, 12, 15, 20, 25)


def _stop(message):
    return CadError(CHECKS_NOT_PASSED, message, details={"reasons": [message]})


def _ten(value):
    return 10 * math.ceil(value / 10 - 1e-9)


def arm(library, *, actuator_model, body_w_mm, body_d_mm, body_h_mm, actuator_mass_kg, output_flange_d_mm,
        output_pcd_mm, output_screw, output_holes, output_thread_depth_mm, pilot_d_mm, pilot_h_mm, mount_screw,
        mount_pitch_x_mm, mount_pitch_y_mm, mount_thread_depth_mm, arm_length_mm, tool_mass_kg, tool_cg_height_mm,
        tool_screw, tool_pitch_x_mm, tool_pitch_y_mm, swing_angle_deg, swing_time_s, axis_orientation,
        tool_inertia_kgm2, load_rate, max_deflection_mm, allow_stress_MPa, prefix):
    seat_d, seat_depth = standards.counterbore(output_screw)
    screw_d, tool_d = float(output_screw[1:]), float(tool_screw[1:])
    r = arm_length_mm
    if output_pcd_mm / 2 - seat_d / 2 < pilot_d_mm / 2 + 2:
        raise _stop(f"输出台分布圆 Φ{output_pcd_mm:g} 上的 {output_screw} 沉孔压到止口孔 Φ{pilot_d_mm:g}，核对样本尺寸")
    if output_pcd_mm / 2 + screw_d / 2 + 1 > output_flange_d_mm / 2:
        raise _stop(f"输出台螺孔超出外径 Φ{output_flange_d_mm:g}")
    if min(tool_pitch_x_mm, tool_pitch_y_mm) < 2.5 * tool_d:
        raise _stop(f"末端螺孔中心距须不小于 2.5d = {2.5 * tool_d:g}")
    if r - tool_pitch_x_mm / 2 - tool_d < output_flange_d_mm / 2 + 2:
        raise _stop(f"臂长 {r:g} 太短，末端螺孔与输出台干涉，至少 "
                    f"{output_flange_d_mm / 2 + tool_pitch_x_mm / 2 + tool_d + 2:g}")
    width = _ten(max(output_flange_d_mm, tool_pitch_y_mm + 4 * tool_d, 30))
    x0 = -(output_flange_d_mm / 2 + 2)
    x1 = r + tool_pitch_x_mm / 2 + 2 * tool_d
    length, center = x1 - x0, (x0 + x1) / 2
    theta = math.radians(abs(swing_angle_deg))
    alpha, omega = 4 * theta / swing_time_s ** 2, 2 * theta / swing_time_s
    span = r - output_flange_d_mm / 2
    need_t = max(seat_depth + screw_d / 2 + 1, pilot_h_mm + 3, 1.25 * tool_d)
    horizontal = axis_orientation == "horizontal"
    for t in (v for v in THICKNESS if v >= need_t - 1e-9):
        mass = length * width * t * 1e-9 * AL_DENSITY  # 不扣孔
        j_arm = mass * ((length / 1000) ** 2 + (width / 1000) ** 2) / 12 + mass * (center / 1000) ** 2
        # 弯曲方向：竖直轴时重力垂直臂面（厚度方向）；水平轴时重力和切向惯性力在臂面内（宽度方向）
        load = tool_mass_kg * (G + (alpha * r / 1000 if horizontal else 0))
        inertia_section = (t * width ** 3 if horizontal else width * t ** 3) / 12
        section_modulus = (t * width ** 2 if horizontal else width * t ** 2) / 6
        deflection = load * span ** 3 / (3 * AL_E * inertia_section)
        stress = load * span / section_modulus
        if deflection <= max_deflection_mm and stress <= allow_stress_MPa:
            break
    else:
        raise _stop(f"转臂厚到 {THICKNESS[-1]} mm 仍超变形或应力（变形 {deflection:.3f} mm），缩短臂长或减小质量")
    inertia = j_arm + tool_mass_kg * (r / 1000) ** 2 + tool_inertia_kgm2
    unbalance = (tool_mass_kg * r + mass * center) / 1000  # kg·m
    gravity_torque = G * unbalance if horizontal else 0.0
    torque = inertia * alpha + gravity_torque
    total = G * (tool_mass_kg + mass)
    if horizontal:
        moment = G * (tool_mass_kg * (t + tool_cg_height_mm) + mass * t / 2) / 1000
        radial = total + unbalance * omega ** 2
    else:
        moment = G * unbalance
        radial = total

    m_d, m_depth = standards.counterbore(mount_screw)
    base_t = max(15, math.ceil(m_depth + float(mount_screw[1:]) / 2 + 3))
    f_d = standards.counterbore("M8")[0]
    base_l = _ten(max(body_w_mm, mount_pitch_x_mm + m_d) + 2 * (f_d + 12))
    base_w = _ten(max(body_d_mm, mount_pitch_y_mm + m_d) + 2 * (f_d + 6))
    mount_sel = screw_from_library(library, size=mount_screw, grip_mm=base_t - m_depth, min_engagement_d=1,
                                   max_engagement_mm=mount_thread_depth_mm - 0.5)
    out_sel = screw_from_library(library, size=output_screw, grip_mm=t - seat_depth, min_engagement_d=1,
                                 max_engagement_mm=output_thread_depth_mm - 0.5)
    return dict(
        arm_t=t, arm_w=width, arm_l=round(length, 3), arm_center=round(center, 4), arm_kg=round(mass, 4),
        inertia=round(inertia, 6), alpha=round(alpha, 3), omega=round(omega, 3),
        torque=round(torque, 4), torque_required=round(torque / load_rate, 4),
        kinetic=round(inertia * omega ** 2 / 2, 5), moment=round(moment, 4), load=round(radial, 3),
        deflection=round(deflection, 4), stress=round(stress, 3),
        sweep_radius=math.ceil(math.hypot(x1, width / 2)),
        base_t=base_t, base_l=base_l, base_w=base_w, frame_x=base_l / 2 - f_d / 2 - 5,
        frame_y=base_w / 2 - f_d / 2 - 5, mount_x=mount_pitch_x_mm / 2, mount_y=mount_pitch_y_mm / 2,
        out_radius=output_pcd_mm / 2, tool_x0=r - tool_pitch_x_mm / 2, tool_x1=r + tool_pitch_x_mm / 2,
        tool_y=tool_pitch_y_mm / 2, density=round(actuator_mass_kg / (body_w_mm * body_d_mm * body_h_mm * 1e-9), 1),
        part_no=actuator_model, out_screw_code=out_sel["code"], mount_screw_code=mount_sel["code"])
