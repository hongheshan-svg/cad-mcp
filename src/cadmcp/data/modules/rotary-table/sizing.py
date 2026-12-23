"""转台分度：转盘和底座布置，驱动扭矩、倾覆力矩、转盘挠度、节拍。转台参数全部由调用方按厂家样本给出。"""
import math

from cadmcp import standards
from cadmcp.errors import CHECKS_NOT_PASSED, CadError
from cadmcp.registry.modules import screw_from_library

G = 9.81
AL_DENSITY, AL_E = 2700.0, 69000.0  # kg/m³、MPa（6061-T6）


def _stop(message):
    return CadError(CHECKS_NOT_PASSED, message, details={"reasons": [message]})


def _ten(value):
    return 10 * math.ceil(value / 10 - 1e-9)


def table(library, *, indexer_model, body_w_mm, body_d_mm, body_h_mm, indexer_mass_kg, output_flange_d_mm,
          output_pcd_mm, output_screw, output_holes, output_thread_depth_mm, pilot_d_mm, pilot_h_mm, mount_screw,
          mount_pitch_x_mm, mount_pitch_y_mm, mount_thread_depth_mm, stations, load_mass_kg, load_inertia_kgm2,
          station_radius_mm, station_width_mm, station_screw, station_hole_pitch_mm, disc_diameter_mm,
          disc_thickness_mm, process_force_N, index_time_s, lock_time_s, work_time_s, accel_coefficient,
          friction_torque_Nm, safety_factor, prefix):
    n, r, t = stations, station_radius_mm, disc_thickness_mm
    seat_d, seat_depth = standards.counterbore(output_screw)
    screw_d = float(output_screw[1:])
    station_d = float(station_screw[1:])
    if output_pcd_mm / 2 - seat_d / 2 < pilot_d_mm / 2 + 2:
        raise _stop(f"输出法兰分布圆 Φ{output_pcd_mm:g} 上的 {output_screw} 沉孔压到止口孔 Φ{pilot_d_mm:g}，核对样本尺寸")
    if output_pcd_mm / 2 + screw_d / 2 + 1 > output_flange_d_mm / 2:
        raise _stop(f"输出法兰螺孔超出法兰外径 Φ{output_flange_d_mm:g}")
    need = max(seat_depth + screw_d / 2 + 1, pilot_h_mm + 3)
    if t < need - 1e-9:
        raise _stop(f"转盘厚 {t:g} mm 放不下输出法兰沉孔和止口，至少 {need:g} mm")
    # 工位：两个螺纹孔沿切向，工装占地宽 station_width
    if station_hole_pitch_mm < station_d * 2.5:
        raise _stop(f"工位两螺孔中心距 {station_hole_pitch_mm:g} 太小，须不小于 2.5d = {2.5 * station_d:g}")
    if station_hole_pitch_mm + 2 * station_d > station_width_mm:
        raise _stop(f"工位螺孔超出工装占地宽 {station_width_mm:g} mm")
    chord = 2 * r * math.sin(math.pi / n)
    if station_width_mm > chord - 2 + 1e-9:
        raise _stop(f"{n} 个工位在半径 {r:g} 处弦长 {chord:.1f} mm，放不下宽 {station_width_mm:g} 的工装（须留 2 mm 间隙）")
    inner = r - station_width_mm / 2
    if inner < output_flange_d_mm / 2:
        raise _stop(f"工装内缘半径 {inner:g} 进入输出法兰 Φ{output_flange_d_mm:g}，加大工位半径")
    if math.hypot(r, station_hole_pitch_mm / 2) + station_d / 2 + 3 > disc_diameter_mm / 2:
        raise _stop(f"工位螺孔到盘外缘壁厚不足 3 mm，加大盘径（当前 Φ{disc_diameter_mm:g}）")
    if r - station_d / 2 - 2 < output_pcd_mm / 2 + seat_d / 2:
        raise _stop("工位螺孔与输出法兰沉孔重叠，加大工位半径")

    features, port_holes = [], []
    for k in range(n):
        a = 2 * math.pi * k / n
        u, v = (math.cos(a), math.sin(a)), (-math.sin(a), math.cos(a))
        points = [[round(r * u[0] + s * station_hole_pitch_mm / 2 * v[0], 4),
                   round(r * u[1] + s * station_hole_pitch_mm / 2 * v[1], 4)] for s in (-1, 1)]
        features.append(dict(feature="hole", name=f"Station{k + 1}", type="tapped", size=station_screw,
                             positions=points))
        port_holes.append(dict(component="disc", feature=f"Station{k + 1}", screw=station_screw))

    disc_kg = math.pi / 4 * (disc_diameter_mm / 1000) ** 2 * t / 1000 * AL_DENSITY  # 不扣孔，偏大
    j_disc = disc_kg * (disc_diameter_mm / 2000) ** 2 / 2
    j_load = n * (load_mass_kg * (r / 1000) ** 2 + load_inertia_kgm2)
    inertia = j_disc + j_load
    angle = 2 * math.pi / n
    alpha = accel_coefficient * angle / index_time_s ** 2
    torque = inertia * alpha + friction_torque_Nm
    point = load_mass_kg * G + process_force_N
    moment = point * r / 1000  # 最不利：只有一个工位有载且受工艺力
    axial = (disc_kg + n * load_mass_kg) * G + process_force_N
    span = r - output_flange_d_mm / 2
    section = station_width_mm * t ** 3 / 12
    deflection = point * span ** 3 / (3 * AL_E * section)
    stress = 6 * point * span / (station_width_mm * t * t)

    # 底座：转台从下面用沉头螺钉固定，四角 M8 沉头固定到机架
    m_d, m_depth = standards.counterbore(mount_screw)
    base_t = max(15, math.ceil(m_depth + float(mount_screw[1:]) / 2 + 3))
    f_d = standards.counterbore("M8")[0]
    base_l = _ten(max(body_w_mm, mount_pitch_x_mm + m_d) + 2 * (f_d + 12))
    base_w = _ten(max(body_d_mm, mount_pitch_y_mm + m_d) + 2 * (f_d + 6))
    frame_x, frame_y = base_l / 2 - f_d / 2 - 5, base_w / 2 - f_d / 2 - 5
    mount_screw_sel = screw_from_library(library, size=mount_screw, grip_mm=base_t - m_depth, min_engagement_d=1,
                                         max_engagement_mm=mount_thread_depth_mm - 0.5)
    out_screw_sel = screw_from_library(library, size=output_screw, grip_mm=t - seat_depth, min_engagement_d=1,
                                       max_engagement_mm=output_thread_depth_mm - 0.5)
    return dict(
        inertia=round(inertia, 6), inertia_disc=round(j_disc, 6), inertia_load=round(j_load, 6),
        disc_kg=round(disc_kg, 3), alpha=round(alpha, 3), angle=round(360 / n, 6), torque=round(torque, 3),
        torque_required=round(torque * safety_factor, 3), moment=round(moment, 3), axial=round(axial, 2),
        deflection=round(deflection, 4), stress=round(stress, 3), span=round(span, 3),
        busy=round(index_time_s + lock_time_s + work_time_s, 3),
        base_t=base_t, base_l=base_l, base_w=base_w, frame_x=frame_x, frame_y=frame_y,
        mount_x=mount_pitch_x_mm / 2, mount_y=mount_pitch_y_mm / 2, out_radius=output_pcd_mm / 2,
        density=round(indexer_mass_kg / (body_w_mm * body_d_mm * body_h_mm * 1e-9), 1), part_no=indexer_model,
        pilot_upper=standards.limit_deviations(pilot_d_mm, "H7")[0], station_features=features, station1_holes=port_holes[:1], out_screw_code=out_screw_sel["code"],
        mount_screw_code=mount_screw_sel["code"], station_pitch=station_hole_pitch_mm, station_count=n,
        asm_sheet="A2" if disc_diameter_mm > 250 else "auto")
