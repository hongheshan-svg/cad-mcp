"""伺服丝杠直线轴：沿运动方向布置外购件和自制件，校核电机、丝杠、导轨。外购件参数全部由调用方按样本给出。

世界坐标：X 为运动方向（电机在 -X 端），Z 向上，z=0 为底板上面；滑台中心行程中点为 x=0。
"""
import math
from itertools import combinations

from cadmcp import calc, standards
from cadmcp.errors import CHECKS_NOT_PASSED, CadError
from cadmcp.registry.modules import screw_from_library

G = 9.81
STEEL_E, STEEL_DENSITY, AL_DENSITY = 206000.0, 7850.0, 2700.0
SEAT_SCREW = "M5"


def _stop(message):
    return CadError(CHECKS_NOT_PASSED, message, details={"reasons": [message]})


def _ten(value):
    return 10 * math.ceil(value / 10 - 1e-9)


def _clear(holes, label):
    """同一面上的孔（含沉孔外径）两两留 1.5 mm 以上。"""
    for (a, x1, y1, r1), (b, x2, y2, r2) in combinations(holes, 2):
        wall = math.hypot(x1 - x2, y1 - y2) - r1 - r2
        if wall < 1.5:
            raise _stop(f"{label}：{a} 与 {b} 间壁厚 {wall:.1f} mm，不足 1.5 mm，调整导轨间距、孔距或板件尺寸")


def axis(library, *, motor_model, motor_flange_mm, motor_length_mm, motor_shaft_d_mm, motor_shaft_l_mm, motor_pcd_mm,
         motor_pilot_d_mm, motor_flange_t_mm, motor_screw, motor_mass_kg, motor_rated_Nm, motor_peak_Nm,
         motor_inertia_kgm2, motor_rated_rpm, coupling_d_mm, coupling_l_mm, coupling_inertia_kgm2, screw_d_mm,
         screw_root_d_mm, screw_end_d_mm, screw_lead_mm, screw_dynamic_N, nut_body_d_mm, nut_flange_d_mm, nut_flange_t_mm, nut_pcd_mm,
         nut_screw, brg_width_mm, brg_height_mm, brg_center_height_mm, fixed_brg_length_mm, support_brg_length_mm,
         brg_pitch_mm, brg_screw, brg_screw_grip_mm, rail_screw_grip_mm, rail_width_mm, rail_height_mm, rail_hole_pitch_mm, rail_screw,
         rail_assembly_height_mm, block_width_mm, block_length_mm, block_hole_px_mm, block_hole_py_mm, block_screw,
         block_thread_depth_mm, block_mass_kg, block_dynamic_N, block_static_N, rail_spacing_mm, block_spacing_mm,
         stroke_mm, speed_mm_s, load_mass_kg, cg_x_mm, cg_y_mm, cg_z_mm, process_axial_N, process_down_N, tool_screw,
         tool_pitch_x_mm, tool_pitch_y_mm, carriage_t_mm, limit_margin_mm, accel_time_s, dwell_s, emergency_stop_s,
         friction, efficiency, motor_safety, max_inertia_ratio, guide_safety, load_factor, required_life_km,
         rating_distance_km, prefix):
    h, H, S, tc = brg_center_height_mm, rail_assembly_height_mm, rail_spacing_mm, carriage_t_mm
    pitch_b = block_spacing_mm
    if screw_root_d_mm >= screw_d_mm:
        raise _stop("丝杠底径须小于公称直径")
    if screw_end_d_mm >= screw_d_mm:
        raise _stop("丝杠驱动端轴颈须小于公称直径")
    if rail_height_mm >= H - 4:
        raise _stop(f"滑块组合高 {H:g} 须大于导轨高 {rail_height_mm:g}+4")
    if pitch_b < block_length_mm + 5:
        raise _stop(f"同轨两滑块中心距 {pitch_b:g} 须不小于滑块长+5 = {block_length_mm + 5:g}")
    if brg_height_mm > H - 1:
        raise _stop(f"轴承座高 {brg_height_mm:g} 碰到滑台下面（滑块顶面高 {H:g}），须换高组合导轨或加高滑块垫板")
    if h - screw_d_mm / 2 < 2:
        raise _stop("丝杠轴线太低，丝杠碰底板")

    nut_d, seat_d = float(nut_screw[1:]), float(SEAT_SCREW[1:])
    if nut_pcd_mm / 2 < nut_body_d_mm / 2 + nut_d / 2 + 1:
        raise _stop("螺母法兰螺孔分布圆压到螺母座孔，核对样本尺寸")
    if nut_flange_d_mm < nut_pcd_mm + nut_d + 2:
        raise _stop("螺母法兰外径小于螺孔分布圆加孔径")
    xs = math.ceil(nut_body_d_mm / 2 + seat_d + 1)  # 螺母座顶面螺孔横向半距
    seat_w = 2 * math.ceil(max(xs + seat_d, nut_body_d_mm / 2 + 8, nut_pcd_mm / 2 * 0.707 + 1.5 * nut_d))
    bottom = math.ceil(max(nut_body_d_mm / 2 + 6, nut_pcd_mm / 2 * 0.707 + nut_d + 2))
    top = H - h
    if top < max(nut_body_d_mm / 2 + 4, nut_pcd_mm / 2 * 0.707 + nut_d + 2, 14):
        raise _stop(f"滑台下面到丝杠轴线只有 {top:g} mm，放不下螺母座；提高导轨组合高或降低轴承座中心高")
    if h - bottom < 1:
        raise _stop(f"螺母座下端碰底板（轴线高 {h:g}，需 {bottom + 1}）")
    seat_l = 2 * math.ceil(2 * nut_d + seat_d / 2 + 3)
    clear_between = S - block_width_mm
    if max(seat_w, brg_width_mm, motor_shaft_d_mm) + 2 > clear_between:
        raise _stop(f"两导轨内侧净宽 {clear_between:g} 放不下螺母座 {seat_w} 或轴承座 {brg_width_mm:g}，加大导轨中心距")
    if brg_pitch_mm + float(brg_screw[1:]) + 3 > brg_width_mm:
        raise _stop("轴承座螺孔中心距超出座宽")
    if coupling_d_mm / 2 > h - 1:
        raise _stop(f"联轴器外径 {coupling_d_mm:g} 在轴线高 {h:g} 处碰底板")

    car_l = pitch_b + block_length_mm
    car_w = S + max(block_width_mm, block_hole_py_mm + standards.counterbore(block_screw)[0] + 8)
    reach = stroke_mm / 2 + limit_margin_mm
    x_bk = -(reach + seat_l / 2)
    x_bf = reach + seat_l / 2 + nut_flange_t_mm
    bracket_t = max(10, math.ceil(motor_shaft_l_mm - 2 - coupling_l_mm / 2))
    engage = motor_shaft_l_mm - bracket_t - 2
    if bracket_t > 30 or engage < 0.3 * coupling_l_mm:
        raise _stop(f"电机轴长 {motor_shaft_l_mm:g} 与联轴器长 {coupling_l_mm:g} 配不上电机座厚度：插入深度 {engage:g} mm，"
                    f"需 {0.3 * coupling_l_mm:g}–{coupling_l_mm / 2:g} mm")
    x_br = min(x_bk - fixed_brg_length_mm - coupling_l_mm - 4, -(reach + car_l / 2 + 5))
    coupling_x = x_br + 2
    screw_x0 = coupling_x + coupling_l_mm / 2 + 1
    screw_x1 = x_bf + support_brg_length_mm
    screw_l = screw_x1 - screw_x0
    rail_l = 2 * reach + pitch_b + block_length_mm
    base_x1 = _ten(max(rail_l / 2, screw_x1) + 5)
    base_l = math.ceil(base_x1 - x_br)
    xc = x_br + base_l / 2
    base_w = _ten(S + rail_width_mm + 60)
    base_t = max(20, math.ceil(motor_flange_mm / 2 - h + 2))
    if base_t > 40:
        raise _stop(f"轴线高 {h:g} 对电机法兰 {motor_flange_mm:g} 太低，底板需厚 {base_t} mm；换小法兰电机或加高轴承座")

    # ---- 运动与电机 ----
    seat_kg = seat_w * (top + bottom) * seat_l * 1e-9 * AL_DENSITY
    car_kg = car_l * car_w * tc * 1e-9 * AL_DENSITY
    moving_kg = load_mass_kg + car_kg + seat_kg + 4 * block_mass_kg
    report = calc.run("screw_drive", dict(
        load_kg=moving_kg, stroke_mm=stroke_mm, speed_mm_s=speed_mm_s, lead_mm=screw_lead_mm,
        screw_diameter_mm=screw_d_mm, screw_length_mm=screw_l, accel_time_s=accel_time_s, dwell_s=dwell_s,
        friction=friction, efficiency=efficiency))
    step = {s["item"]: s["value"] for s in report["steps"]}
    v, rpm, j_load = step["最高速度"], report["result"]["rpm"], report["result"]["J_load_kgm2"] + coupling_inertia_kgm2
    accel = v / 1000 / accel_time_s
    alpha = rpm * 2 * math.pi / 60 / accel_time_s
    extra = (friction * process_down_N + process_axial_N)
    t_load = step["负载转矩"] + extra * screw_lead_mm / 1000 / (2 * math.pi * efficiency)
    t_accel = (j_load + motor_inertia_kgm2) * alpha / efficiency
    t_peak = t_load + t_accel
    cruise = max(stroke_mm - v * accel_time_s, 0) / v
    cycle = 2 * accel_time_s + cruise + dwell_s
    t_rms = math.sqrt((t_peak ** 2 * accel_time_s + t_load ** 2 * cruise
                       + (t_load - t_accel) ** 2 * accel_time_s) / cycle)

    # ---- 丝杠 ----
    axial_run = friction * (moving_kg * G + process_down_N) + process_axial_N
    axial_peak = axial_run + moving_kg * accel
    span = (screw_x1 - support_brg_length_mm / 2) - (x_bk - fixed_brg_length_mm / 2)
    d = screw_root_d_mm / 1000
    inertia_area, area = math.pi * d ** 4 / 64, math.pi * d ** 2 / 4
    omega = (3.927 / (span / 1000)) ** 2 * math.sqrt(STEEL_E * 1e6 * inertia_area / (STEEL_DENSITY * area))
    critical_rpm = 0.8 * omega * 60 / (2 * math.pi)
    buckling = 2.046 * math.pi ** 2 * STEEL_E * (math.pi * screw_root_d_mm ** 4 / 64) / span ** 2 / 2
    screw_life = (screw_dynamic_N / (load_factor * max(axial_peak, 1.0))) ** 3 * screw_lead_mm  # 10⁶ 转×导程 mm = km

    # ---- 导轨 ----
    weight = moving_kg * G + process_down_N
    load_down = load_mass_kg * G + process_down_N
    lever = (cg_z_mm + tc + H - h) / 1000  # 惯性力、工艺阻力到丝杠轴线的力臂
    pitch_moment = load_down * abs(cg_x_mm) / 1000 + (load_mass_kg * accel + process_axial_N) * lever
    roll_moment = load_down * abs(cg_y_mm) / 1000
    block_load = weight / 4 + pitch_moment / (2 * pitch_b / 1000) + roll_moment / (2 * S / 1000)
    guide_life = (block_dynamic_N / (load_factor * block_load)) ** 3 * rating_distance_km

    # ---- 孔位与螺钉 ----
    pitch_r = rail_hole_pitch_mm
    count = int((rail_l - 2 * max(10, float(rail_screw[1:]) * 2)) // pitch_r) + 1
    if count < 2:
        raise _stop(f"导轨长 {rail_l:g} 按孔距 {pitch_r:g} 放不下两个安装孔")
    rail_x0 = -(count - 1) * pitch_r / 2 - xc
    rail_holes = [dict(feature="hole", name="Rail", type="tapped", size=rail_screw,
                       pattern=dict(kind="grid", origin=[round(rail_x0, 4), -S / 2], nx=count, ny=2, dx=pitch_r, dy=S))]
    bk_x, bf_x = x_bk - fixed_brg_length_mm / 2 - xc, x_bf + support_brg_length_mm / 2 - xc
    f_d = standards.counterbore("M8")[0]
    frame_x, frame_y = base_l / 2 - 15, base_w / 2 - 14
    brg_d = float(brg_screw[1:])
    holes = [("固定孔", sx * frame_x, sy * frame_y, f_d / 2) for sx in (-1, 1) for sy in (-1, 1)]
    holes += [("导轨孔", rail_x0 + i * pitch_r, y, float(rail_screw[1:]) / 2) for i in range(count)
              for y in (-S / 2, S / 2)]
    holes += [("轴承座孔", x, sy * brg_pitch_mm / 2, brg_d / 2) for x in (bk_x, bf_x) for sy in (-1, 1)]
    _clear(holes, "底板")

    brk_w = math.ceil(max(motor_flange_mm + 16, motor_pcd_mm * 0.707 + 20))
    if brk_w > base_w:
        raise _stop(f"电机座宽 {brk_w} 超过底板宽 {base_w}")
    m_seat, m_depth = standards.counterbore("M6")
    if bracket_t < m_depth + 3:
        raise _stop(f"电机座厚 {bracket_t} 放不下 M6 沉孔")
    brk_y = brk_w / 2 - m_seat / 2 - 3.5
    brk_z = -(h + base_t / 2)  # 相对丝杠轴线
    brk_top, brk_bottom = math.ceil(motor_flange_mm / 2 + 6), h + base_t
    pilot_r = motor_pilot_d_mm / 2
    mot_r = motor_pcd_mm / 2
    brk_holes = [("中心孔", 0, 0, pilot_r)]
    brk_holes += [("电机螺孔", mot_r * math.cos(a), mot_r * math.sin(a), float(motor_screw[1:]) / 2)
                  for a in (math.radians(45 + 90 * k) for k in range(4))]
    brk_holes += [("底板螺钉", sy * brk_y, brk_z, m_seat / 2) for sy in (-1, 1)]
    _clear(brk_holes, "电机座")
    if mot_r * 0.707 + float(motor_screw[1:]) / 2 + 2 > min(brk_w / 2, brk_bottom):
        raise _stop("电机螺孔超出电机座外形")

    b_d = float(block_screw[1:])
    b_seat, b_depth = standards.counterbore(block_screw)
    t_tool = float(tool_screw[1:])
    s_seat, s_depth = standards.counterbore(SEAT_SCREW)
    if tc < max(b_depth + b_d / 2, s_depth + seat_d / 2) + 1:
        raise _stop(f"滑台板厚 {tc:g} 放不下沉孔")
    block_points = [[round(bx + px, 4), round(by + py, 4)]
                    for bx in (-pitch_b / 2, pitch_b / 2) for by in (-S / 2, S / 2)
                    for px in (-block_hole_px_mm / 2, block_hole_px_mm / 2)
                    for py in (-block_hole_py_mm / 2, block_hole_py_mm / 2)]
    tool_points = [[sx * tool_pitch_x_mm / 2, sy * tool_pitch_y_mm / 2] for sx in (-1, 1) for sy in (-1, 1)]
    if tool_pitch_x_mm / 2 + t_tool + 2 > car_l / 2 or tool_pitch_y_mm / 2 + t_tool + 2 > car_w / 2:
        raise _stop("工装螺孔超出滑台板")
    _clear([("滑块螺钉", x, y, b_seat / 2) for x, y in block_points]
           + [("螺母座螺钉", 0, sy * xs, s_seat / 2) for sy in (-1, 1)]
           + [("工装螺孔", x, y, t_tool / 2) for x, y in tool_points], "滑台板")

    def screw(size, grip, deepest):
        return screw_from_library(library, size=size, grip_mm=grip, min_engagement_d=1, max_engagement_mm=deepest)

    block_screw_sel = screw(block_screw, tc - b_depth, block_thread_depth_mm - 0.5)
    seat_screw_sel = screw(SEAT_SCREW, tc - s_depth, 2 * seat_d)
    bracket_depth = 2.5 * 6
    bracket_screw_sel = screw("M6", bracket_t - m_depth, bracket_depth - 1)
    motor_screw_sel = screw(motor_screw, motor_flange_t_mm, bracket_t)
    nut_screw_sel = screw(nut_screw, nut_flange_t_mm, 2 * nut_d)
    rail_screw_sel = screw(rail_screw, rail_screw_grip_mm, base_t)
    brg_screw_sel = screw(brg_screw, brg_screw_grip_mm, base_t)
    block_h = H - rail_height_mm

    def density(mass, volume_mm3):
        return round(mass / (volume_mm3 * 1e-9), 1)

    return dict(
        rpm=rpm, torque_rms=round(t_rms, 4), torque_peak=round(t_peak, 4),
        torque_rms_required=round(t_rms * motor_safety, 4), torque_peak_required=round(t_peak * motor_safety, 4),
        inertia_ratio=round(j_load / motor_inertia_kgm2, 4), j_load=round(j_load, 9), moving_kg=round(moving_kg, 4),
        critical_rpm=round(critical_rpm, 1), axial_peak=round(axial_peak, 3), buckling_allow=round(buckling, 1),
        screw_life_km=round(screw_life, 1), block_load=round(block_load, 2), pitch_moment=round(pitch_moment, 3),
        roll_moment=round(roll_moment, 3), static_safety=round(block_static_N / block_load, 3),
        guide_life_km=round(guide_life, 1), overrun=round(speed_mm_s * emergency_stop_s / 2, 3), span=round(span, 2),
        base_l=base_l, base_w=base_w, base_t=base_t, frame_x=frame_x, frame_y=frame_y, rail_l=round(rail_l, 3),
        rail_holes=rail_holes, rail_x=round(-xc, 4), bk_x=round(bk_x, 4), bf_x=round(bf_x, 4),
        brg_y=brg_pitch_mm / 2, brk_y=round(brk_y, 4), brk_hole_z=base_t / 2, brk_drill=bracket_depth,
        brk_t=bracket_t, brk_w=brk_w, brk_h=brk_top + brk_bottom, brk_center=(brk_top - brk_bottom) / 2,
        brk_screw_y=round(brk_z, 4), motor_radius=mot_r, axis_z=base_t + h,
        bracket_x=round(x_br - bracket_t - xc, 4), motor_x=round(x_br - bracket_t - motor_length_mm - xc, 4),
        coupling_x=round(coupling_x - xc, 4), screw_x=round(screw_x0 - xc, 4), screw_journal=round(x_bk - screw_x0, 3),
        screw_thread=round(screw_x1 - x_bk, 3), coupling_bore=max(motor_shaft_d_mm, screw_end_d_mm), nut_bore=screw_d_mm + 1,
        home_x=round(-stroke_mm / 2 - xc, 4), end_x=round(stroke_mm / 2 - xc, 4),
        car_l=car_l, car_w=car_w, block_points=block_points, tool_points=tool_points, seat_y=xs,
        block_h=block_h, block_px=pitch_b / 2, rail_y=S / 2, rail_neg_y=-S / 2,
        seat_w=seat_w, seat_l=seat_l, seat_h=top + bottom, seat_center=(top - bottom) / 2, seat_top=top,
        seat_back=-seat_l / 2, seat_front=seat_l / 2, seat_tap=2.5 * seat_d + 1, seat_thread=2 * seat_d,
        nut_tap=2 * nut_d + 3, nut_thread=2 * nut_d, nut_radius=nut_pcd_mm / 2,
        motor_density=density(motor_mass_kg, motor_flange_mm ** 2 * motor_length_mm
                              + math.pi / 4 * motor_shaft_d_mm ** 2 * motor_shaft_l_mm),
        block_density=density(block_mass_kg, block_length_mm * block_width_mm * block_h),
        part_no=motor_model, block_screw_code=block_screw_sel["code"], seat_screw_code=seat_screw_sel["code"],
        bracket_screw_code=bracket_screw_sel["code"], motor_screw_code=motor_screw_sel["code"],
        nut_screw_code=nut_screw_sel["code"], rail_screw_code=rail_screw_sel["code"],
        brg_screw_code=brg_screw_sel["code"], rail_screw_qty=2 * count,
        assumptions=[f"移动质量 {moving_kg:.3f} kg（负载 {load_mass_kg:g} + 滑台、螺母座、滑块）；丝杠跨距 {span:.0f} mm"])
