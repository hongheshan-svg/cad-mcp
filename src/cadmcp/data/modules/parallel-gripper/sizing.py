"""平行气爪手指与安装板布置。气爪尺寸和性能全部来自调用方（厂家样本），本文件不带任何气爪数据。"""
import math

from cadmcp import fixture_calc, standards
from cadmcp.errors import CHECKS_NOT_PASSED, CadError
from cadmcp.registry.modules import screw_from_library

FOOT_T_MIN, AL = 6, 2700
RESERVE = 1.0  # 闭合到底时每指比工件面再多走的余量


def _stop(message):
    return CadError(CHECKS_NOT_PASSED, message, details={"reasons": [message]})


def gripper(library, *, gripper_model, body_w_mm, body_d_mm, body_h_mm, jaw_w_mm, jaw_open_x_mm, stroke_per_jaw_mm,
            jaw_screw, jaw_hole_pitch_mm, mount_screw, mount_pitch_x_mm, mount_pitch_y_mm, mount_thread_depth_mm,
            gripper_mass_kg, jaw_force_N, part_width_mm, part_mass_kg, cg_offset_mm, grip_height_mm, pad_height_mm,
            friction, accel_m_s2, safety_factor, open_clearance_mm, max_deflection_mm, prefix, max_part_force_N=None):
    s = stroke_per_jaw_mm
    if max_part_force_N is not None and jaw_force_N > max_part_force_N:
        raise _stop(f"单指力 {jaw_force_N:g} N 超过工件受夹面允许值 {max_part_force_N:g} N，降低气压或换小规格")
    if s < open_clearance_mm + RESERVE:
        raise _stop(f"单爪行程 {s:g} 小于张开间隙 {open_clearance_mm:g} 加夹紧余量 {RESERVE:g}，气爪行程不够")
    closed_x = jaw_open_x_mm - s
    if closed_x <= 0:
        raise _stop("闭合位置爪中心越过气爪中心，请核对 jaw_open_x_mm 与 stroke_per_jaw_mm")

    seat_d, seat_depth = standards.counterbore(jaw_screw)
    screw_d = float(jaw_screw[1:])
    if jaw_hole_pitch_mm < seat_d + 1:
        raise _stop(f"爪上两孔中心距 {jaw_hole_pitch_mm:g} 放不下两个 {jaw_screw} 沉孔（Φ{seat_d:g}），手指须另行设计")
    foot_t = max(FOOT_T_MIN, math.ceil(seat_depth + screw_d / 2 + 0.5))
    inner = part_width_mm / 2 - RESERVE  # 闭合到底时指面位置
    u = inner - closed_x  # 指面相对爪中心
    finger_b = max(math.ceil(jaw_hole_pitch_mm + seat_d + 6), 10)

    for t in (4, 5, 6, 8, 10, 12, 16, 20):
        loads = fixture_calc.gripper_grip(
            part_mass_kg=part_mass_kg, accel_m_s2=accel_m_s2, friction=friction, safety_factor=safety_factor,
            cg_offset_mm=cg_offset_mm, grip_length_mm=grip_height_mm, pad_height_mm=pad_height_mm,
            pad_width_mm=finger_b, jaw_force_N=jaw_force_N, finger_thickness_mm=t, finger_width_mm=finger_b)
        if loads["finger_stress_MPa"] <= 80 and loads["finger_deflection_mm"] <= max_deflection_mm:
            break
    else:
        raise _stop(f"手指厚到 {t} mm 仍超应力或变形（应力 {loads['finger_stress_MPa']:g} MPa，"
                    f"变形 {loads['finger_deflection_mm']:g} mm），缩短夹持点长度或换材料另行设计")

    clear = seat_d / 2 + 1
    if not (u + t <= -clear or u >= clear):
        raise _stop(f"指面相对爪中心 {u:g}、指厚 {t}，立臂压住爪上螺钉沉孔；换开口位置不同的气爪或另行设计手指")
    edge = max(jaw_w_mm / 2, seat_d / 2 + 3)  # 沉孔外至少留 3 mm 壁
    foot_from, foot_to = min(u, -edge), max(u + t, edge)
    if closed_x + foot_from < 0.5:
        raise _stop(f"闭合时两指底脚相碰（间隙 {2 * (closed_x + foot_from):g} mm），工件太窄或爪太宽")
    top = grip_height_mm + pad_height_mm / 2
    upright = top - foot_t
    if upright < pad_height_mm:
        raise _stop(f"夹持点太低：接触面须整个高出 {foot_t} mm 厚的指脚")

    jaw_screw_sel = screw_from_library(library, size=jaw_screw, grip_mm=foot_t - seat_depth,
                                       min_engagement_d=1, max_engagement_mm=2 * screw_d)
    m_d, m_depth = standards.counterbore(mount_screw)
    plate_t = max(12, math.ceil(m_depth + float(mount_screw[1:]) / 2 + 2))
    mount_sel = screw_from_library(library, size=mount_screw, grip_mm=plate_t - m_depth, min_engagement_d=1,
                                   max_engagement_mm=mount_thread_depth_mm - 0.5)
    fix_d = standards.counterbore("M6")[0]
    fix_x = math.ceil(body_w_mm / 2 + fix_d / 2 + 3)
    plate_l = 2 * (fix_x + 10)
    plate_w = max(10 * math.ceil((body_d_mm + 10) / 10), 40)
    fix_y = plate_w / 2 - 10
    components = [dict(id="adapter", source=f"part:{prefix}_GripAdapter"),
                  dict(id="gripper", source=f"part:{prefix}_Gripper",
                       place=dict(to="adapter.CS_Origin", offset=[0, 0, plate_t]))]
    components += [dict(id=f"finger{i}", source=f"part:{prefix}_Finger",
                        place=dict(to=f"gripper.CS_J{i}Open", align="CS_Origin")) for i in (1, 2)]
    volume_m3 = body_w_mm * body_d_mm * body_h_mm * 1e-9
    return dict(
        **loads, finger_t=t, finger_b=finger_b, foot_t=foot_t, foot_l=round(foot_to - foot_from, 3),
        foot_center=round((foot_from + foot_to) / 2, 4), upright_center=round(u + t / 2, 4), upright=round(upright, 3),
        inner=round(u, 4), grip_z=grip_height_mm, pitch_jaw=jaw_hole_pitch_mm,
        open_x=jaw_open_x_mm, closed_x=closed_x, neg_open_x=-jaw_open_x_mm, neg_closed_x=-closed_x,
        density=round(gripper_mass_kg / volume_m3, 1), part_no=gripper_model,
        open_gap=round(2 * (inner + s), 3), closed_gap=round(2 * inner, 3), plate_t=plate_t, plate_l=plate_l,
        plate_w=plate_w, fix_x=fix_x, fix_y=fix_y, mount_x=mount_pitch_x_mm / 2, mount_y=mount_pitch_y_mm / 2,
        jaw_screw_code=jaw_screw_sel["code"], mount_screw_code=mount_sel["code"], components=components)
