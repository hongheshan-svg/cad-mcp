"""竖直拧紧模组：反力矩、下压力、行程、滑台力矩、反力安装板变形和抱紧座。电批与滑台参数全部来自调用方（厂家样本）。

受力（静力学和梁、矩形截面扭转基本式）：
- 下压力 F = 滑台下压出力 + 运动部分自重；反力作用在批头轴线上。
- 滑台滑架所受俯仰力矩 M = F·e，e = 批头轴线到滑台导向面（滑架背面）的水平距离；反力矩 T 绕行程轴。
- 反力安装板：滑架下方悬臂，长 a = 滑架下排螺钉到抱紧座中心；弯曲 δ = M_b·a²/(2EI)、θ = M_b·a/(EI)
  （M_b = F·e_b，e_b 为板中面到批头轴线距离）；矩形薄截面扭转 φ = T·a/(G·b·t³/3)。
  批头端偏移 = δ + θ·批头到抱紧座中心的高度差。
- 抱紧座：前面一颗顶紧螺钉把电批顶在孔壁上，顶紧力 F = T_螺钉/(0.2·d)；顶紧处与孔壁各一份正压力，
  握持力矩 T_h = μ·F·d_电批。
- 安装板到滑架的螺钉：单颗拉力 ≈ F·e/(2·竖向孔距) + T/(2·横向孔距)，不超过 320·As/n。
"""
import math

from cadmcp import calc, standards
from cadmcp.errors import CHECKS_NOT_PASSED, CadError
from cadmcp.registry.modules import screw_from_library

E, G = 69000.0, 26000.0  # 6061-T6
PLATE_STOCK = (10, 12, 15, 20)
BACK_T = 15


def _stop(message):
    return CadError(CHECKS_NOT_PASSED, message, details={"reasons": [message]})


def screwdriver(library, *, torque_Nm, down_force_min_N, down_force_max_N, screw_len_mm, screw_head_h_mm,
                approach_gap_mm, tool_body_d_mm, tool_body_len_mm, tool_bit_d_mm, tool_bit_len_mm, tool_mass_kg,
                slide_stroke_mm, slide_body_w_mm, slide_body_d_mm, slide_body_len_mm, carriage_w_mm, carriage_t_mm,
                carriage_len_mm, carriage_pitch_x_mm, carriage_pitch_z_mm, carriage_screw, carriage_thread_depth_mm,
                slide_screw, slide_pitch_x_mm, slide_pitch_z_mm, slide_thread_depth_mm, slide_thrust_N,
                slide_lift_N, carriage_mass_kg, slide_mass_kg, allow_pitch_moment_Nm, allow_travel_moment_Nm,
                safety_factor, clamp_screw, clamp_screw_torque_Nm, clamp_friction, max_tip_shift_mm, max_twist_deg, prefix):
    travel = screw_len_mm + approach_gap_mm
    if slide_stroke_mm < travel + 2:
        raise _stop(f"滑台行程 {slide_stroke_mm:g} 不够：螺钉长 {screw_len_mm:g} + 接近间隙 {approach_gap_mm:g} + 余量 2")
    if slide_body_len_mm < carriage_len_mm + slide_stroke_mm:
        raise _stop(f"滑台本体长 {slide_body_len_mm:g} 小于滑架长加行程 {carriage_len_mm + slide_stroke_mm:g}")

    d = float(clamp_screw[1:])
    cbore_d = standards.counterbore(clamp_screw)[0]
    bolt_x = math.ceil(tool_body_d_mm / 2 + d / 2 + 3)
    block_w = 2 * math.ceil(max(tool_body_d_mm, bolt_x + cbore_d / 2 + 3))
    block_d = math.ceil(2 * tool_body_d_mm)  # 抱紧孔四周壁厚不小于半个孔径（与规则 R002 预筛一致）
    block_h = max(30, math.ceil(2.5 * d + cbore_d))
    block_screw_depth = math.ceil(2 * d)
    wall = (block_d - tool_body_d_mm) / 2
    bolt_z = math.floor(block_h / 2 - cbore_d / 2 - 1)

    cz_top, cz_bot = carriage_len_mm / 2 + carriage_pitch_z_mm / 2, carriage_len_mm / 2 - carriage_pitch_z_mm / 2
    carr_cbore, carr_depth = standards.counterbore(carriage_screw)
    if carriage_pitch_x_mm / 2 + carr_cbore / 2 > carriage_w_mm / 2 + 8:
        raise _stop("滑架横向孔距超出滑架宽")
    gap = 4.0  # 抱紧座顶面低于滑架下沿
    block_cz = -(gap + block_h / 2)
    plate_w = max(block_w + 4, math.ceil(carriage_pitch_x_mm + carr_cbore + 6))
    plate_top = carriage_len_mm
    plate_bot = math.floor(-(gap + block_h) - 3)
    moving_kg = tool_mass_kg + carriage_mass_kg + 0.4  # 0.4 kg 为安装板与抱紧座的预估质量
    down = slide_thrust_N + moving_kg * 9.81
    if not down_force_min_N <= down <= down_force_max_N:
        raise _stop(f"下压力 {down:.1f} N 不在要求范围 {down_force_min_N:g}–{down_force_max_N:g} N"
                    "（调整滑台出力/气压、加配重或弹簧）")
    if slide_lift_N < 1.5 * moving_kg * 9.81:
        raise _stop(f"滑台回程出力 {slide_lift_N:g} N 小于运动部分重量 {moving_kg * 9.81:.1f} N 的 1.5 倍")

    a_free = cz_bot - block_cz
    reasons = []
    for t in PLATE_STOCK:
        e_tip = t + block_d / 2 + carriage_t_mm   # 批头轴线到滑台导向面（滑架背面）
        e_b = t / 2 + block_d / 2
        inertia = plate_w * t ** 3 / 12
        bend_m = down * e_b
        delta = bend_m * a_free ** 2 / (2 * E * inertia)
        theta = bend_m * a_free / (E * inertia)
        twist = torque_Nm * 1000 * a_free / (G * plate_w * t ** 3 / 3)
        # 批头端低于抱紧座中心的高度
        drop = tool_bit_len_mm + 10 + block_h / 2
        shift = delta + theta * drop
        if t - carr_depth >= float(carriage_screw[1:]) / 2 and shift <= max_tip_shift_mm \
                and math.degrees(twist) <= max_twist_deg:
            break
        reasons.append(f"板厚 {t}：批头偏移 {shift:.3f} mm，扭转 {math.degrees(twist):.3f}°")
    else:
        raise _stop("安装板到最厚仍超变形：" + "；".join(reasons[-2:]))

    pitch_m = down * e_tip / 1000
    bolt_F = down * e_tip / (2 * carriage_pitch_z_mm) + torque_Nm * 1000 / (2 * carriage_pitch_x_mm)
    press = clamp_screw_torque_Nm * 1000 / (0.2 * d)  # 顶紧力按扭矩系数 0.2（假设值）
    hold = clamp_friction * press * tool_body_d_mm / 1000
    carr_sel = screw_from_library(library, size=carriage_screw, grip_mm=t - carr_depth, min_engagement_d=1,
                                  max_engagement_mm=carriage_thread_depth_mm - 0.5)
    depth = standards.counterbore(clamp_screw)[1]
    block_sel = screw_from_library(library, size=clamp_screw, grip_mm=t - depth, min_engagement_d=1,
                                   max_engagement_mm=block_screw_depth)
    # 顶紧螺钉：从前面拧入顶住电批本体（头下留出可拧紧余量）
    pinch_sel = screw_from_library(library, size=clamp_screw, grip_mm=0, min_engagement_d=(wall + 2) / d,
                                   max_engagement_mm=wall + 15)
    slide_cbore, slide_depth = standards.counterbore(slide_screw)
    slide_sel = screw_from_library(library, size=slide_screw, grip_mm=BACK_T - slide_depth, min_engagement_d=1,
                                   max_engagement_mm=slide_thread_depth_mm - 0.5)
    back_w = max(slide_body_w_mm, slide_pitch_x_mm + slide_cbore) + 36
    back_h = slide_body_len_mm
    if slide_pitch_z_mm + slide_cbore > back_h - 4 or slide_pitch_x_mm + slide_cbore > slide_body_w_mm + 4:
        raise _stop("滑台安装孔距超出滑台本体")
    fix_x = back_w / 2 - 10

    # 装配坐标：安装板前面 y=0，滑台在 y<0；滑台本体下端 z=0
    car_z = slide_body_len_mm - carriage_len_mm - 2  # 缩回时滑架下沿
    car_y = -(slide_body_d_mm)
    plate_back_y = -(slide_body_d_mm + carriage_t_mm)
    axis_y = plate_back_y - t - block_d / 2
    block_z0 = car_z + block_cz - block_h / 2
    tool_z0 = block_z0 + block_h / 2 - block_h / 2 - 10 - tool_bit_len_mm
    body_top = tool_z0 + tool_bit_len_mm + tool_body_len_mm
    if tool_body_len_mm < block_h + 20:
        raise _stop(f"电批本体长 {tool_body_len_mm:g} 不够抱紧座高 {block_h} 加两端余量")
    volume = slide_body_w_mm * slide_body_d_mm * slide_body_len_mm * 1e-9
    car_volume = carriage_w_mm * carriage_t_mm * carriage_len_mm * 1e-9
    tool_volume = math.pi / 4 * (tool_body_d_mm ** 2 * tool_body_len_mm + tool_bit_d_mm ** 2 * tool_bit_len_mm) * 1e-9
    mc = [[x, z] for x in (-slide_pitch_x_mm / 2, slide_pitch_x_mm / 2)
          for z in (back_h / 2 - slide_pitch_z_mm / 2 - back_h / 2, back_h / 2 + slide_pitch_z_mm / 2 - back_h / 2)]
    fix_z = back_h / 2 - 10
    return dict(
        travel=travel, down_force_N=round(down, 1), pitch_moment_Nm=round(pitch_m, 3), e_tip_mm=round(e_tip, 3),
        plate_t=t, plate_w=plate_w, plate_h=round(plate_top - plate_bot, 3),
        plate_center_y=round((plate_top + plate_bot) / 2, 3), tip_shift_mm=round(shift, 4),
        twist_deg=round(math.degrees(twist), 4), arm_a_mm=round(a_free, 3),
        clamp_hold_Nm=round(hold, 3), attach_bolt_N=round(bolt_F, 1),
        attach_allow_N=round(320 * calc.BOLT_AS[carriage_screw] / safety_factor, 1),
        block_w=block_w, block_d=block_d, block_h=block_h, block_screw_depth=block_screw_depth,
        block_tap_depth=math.ceil(block_screw_depth + d / 2 + 1), bolt_x=bolt_x, bolt_z=bolt_z,
        pinch_depth=wall, pinch_thread=round(wall - d / 2, 3),
        carriage_holes=[[x, round(z - (plate_top + plate_bot) / 2, 3)]
                        for x in (-carriage_pitch_x_mm / 2, carriage_pitch_x_mm / 2) for z in (cz_bot, cz_top)],
        block_holes=[[x, round(block_cz + z - (plate_top + plate_bot) / 2, 3)]
                     for x in (-bolt_x, bolt_x) for z in (-bolt_z, bolt_z)],
        car_z=round(car_z, 3), car_y=car_y, plate_back_y=plate_back_y, axis_y=round(axis_y, 3),
        plate_z=round(car_z + (plate_top + plate_bot) / 2, 3), block_z=round(block_z0, 3),
        tool_z=round(tool_z0, 3), body_top=round(body_top, 3),
        back_w=back_w, back_h=back_h, back_t=BACK_T, slide_holes=mc,
        fix_holes=[[x, z] for x in (-fix_x, fix_x) for z in (-fix_z, fix_z)],
        slide_density=round(slide_mass_kg / volume, 1), car_density=round(carriage_mass_kg / car_volume, 1),
        tool_density=round(tool_mass_kg / tool_volume, 1),
        carr_screw_code=carr_sel["code"], block_screw_code=block_sel["code"], pinch_screw_code=pinch_sel["code"],
        slide_screw_code=slide_sel["code"])

