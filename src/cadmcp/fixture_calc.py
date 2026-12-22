"""工装机构计算：一面两销。长度 mm，角度 rad/度；公式出处写在各函数里。"""
from __future__ import annotations

import math

from . import standards
from .errors import CHECKS_NOT_PASSED, SPEC_INVALID, CadError


def _stop(message: str, code: str = CHECKS_NOT_PASSED) -> CadError:
    return CadError(code, message, details={"reasons": [message]})


# 削边（菱形）销：按孔径 D 分档的 (上限, 刃带弦宽 b, D − 侧尖宽 B)。机床夹具手册“削边销尺寸”表；
# 仅 8~20 一档（b=4、B=D−2）经两个来源核对，其余档位只见到一个来源，按设计值使用。
DIAMOND_PIN = ((6, 2, 0.5), (8, 3, 1), (20, 4, 2), (25, 5, 3), (32, 5, 4), (40, 6, 5), (50, 8, 5))


def diamond_allowance(hole_min: float, pin_max: float, land: float) -> float:
    """削边销沿两销中心连线方向能补偿的孔心偏移 e：圆柱刃带端点 (land/2, y) 偏移 e 后仍在孔内。
    y² = (pin_max/2)² − (land/2)²，e = √((hole_min/2)² − y²) − land/2（平面几何，无经验系数）。"""
    inside = (hole_min / 2) ** 2 - (pin_max / 2) ** 2 + (land / 2) ** 2
    return math.sqrt(max(inside, 0.0)) - land / 2


def _band(d: float, code: str) -> tuple[float, float]:
    found = standards.limit_deviations(d, code)
    if found is None:
        raise _stop(f"Φ{d:g} {code} 超出公差表范围", SPEC_INVALID)
    return found


def two_pin(*, hole1_mm: float, hole1_upper: float, hole1_lower: float, hole2_mm: float, hole2_upper: float,
            hole2_lower: float, pitch_mm: float, pitch_pm_mm: float, fixture_pm_mm: float = 0.0,
            land_mm: float = 0.0, round_fit: str = "g6") -> dict[str, float]:
    """一面两销：圆销基本尺寸取孔 1 最小尺寸、公差带 round_fit；削边销最大直径由中心距误差反算。

    推导（只用平面几何，连心线为 x 轴）：
    1. 需补偿量 e：工件两孔中心距最多偏 δ工件，夹具两销偏 δ夹具，最坏时同向相减成 δ工件+δ夹具；
       圆销一端有最小间隙 X1min，工件可沿 x 移动 X1min/2，故 e = δ工件 + δ夹具 − X1min/2。
    2. 削边销截面为菱形：上下两段半径 r、弦宽 b 的圆弧刃带，圆弧端点直线斜削到两侧尖点 (±B/2, 0)。孔半径 R = D2min/2。
       截面是凸的，只需圆弧端点和侧尖在孔内（侧尖另核对 B/2 + e ≤ R）。
       沿 x 偏移 e 后最先碰孔壁的是圆弧端点 (b/2, y)，y² = r² − (b/2)²。
    3. 装得下 ⇔ (b/2 + e)² + y² ≤ R² ⇔ r² ≤ R² − e² − e·b，即 d2max = 2·√(R² − e² − e·b)。
    4. 略去 e² 并取 R − r ≈ (R² − r²)/(2R)，得近似最小间隙 X2min = D2min − d2max ≈ 2·b·e/D2min
       （返回值 x2_min_textbook，仅供对照；取值用第 3 步的精确式）。
    转角误差：两销处最大间隙使两端沿 y 反向各偏 X1max/2、X2max/2，跨距 L，θ = atan((X1max + X2max)/(2L))。
    """
    if hole1_upper <= hole1_lower or hole2_upper <= hole2_lower:
        raise _stop("孔的上偏差须大于下偏差", SPEC_INVALID)
    hole1_min, hole2_min = round(hole1_mm + hole1_lower, 4), round(hole2_mm + hole2_lower, 4)
    es1, ei1 = _band(hole1_min, round_fit)
    fixture = fixture_pm_mm or math.floor(pitch_pm_mm / 3 * 1000) / 1000
    if fixture < 0.01:
        raise _stop(f"夹具两销孔中心距偏差 ±{fixture:g} 小于坐标镗/精铣经济精度 ±0.01，"
                    "放宽工件中心距公差或给出 fixture_pm_mm")
    if fixture > pitch_pm_mm / 2 + 1e-9:
        raise _stop(f"夹具中心距偏差 ±{fixture:g} 超过工件公差 ±{pitch_pm_mm:g} 的一半")
    x1_min, x1_max = -es1, hole1_upper - hole1_lower - ei1
    need = max(pitch_pm_mm + fixture - x1_min / 2, 0.0)
    band = _band(hole2_min, "h6")
    it6 = band[0] - band[1]
    _, table_b, relief = next((row for row in DIAMOND_PIN if hole2_mm <= row[0]), DIAMOND_PIN[-1])
    land, side = land_mm or table_b, round(hole2_mm - relief, 3)
    if not land < side:
        raise _stop(f"削边销刃带宽 {land:g} 须小于侧尖宽 {side:g}", SPEC_INVALID)
    if not 1 <= land <= 0.6 * hole2_min:
        raise _stop(f"削边销刃带宽 {land:g} 须在 1 到 0.6 倍孔径之间", SPEC_INVALID)
    radicand = (hole2_min / 2) ** 2 - need ** 2 - need * land
    # 削边销直径比孔小 8% 以上时定位已无意义（经验界限）
    if radicand <= (0.46 * hole2_min) ** 2:
        raise _stop(f"中心距误差 {need:.3f} mm 过大，削边销无法补偿（孔 Φ{hole2_min:g}，刃带 {land:g}）")
    pin2_max = math.floor(min(2 * math.sqrt(radicand), hole2_min + _band(hole2_min, "g6")[0]) * 1000 + 1e-6) / 1000
    if side / 2 + need > hole2_min / 2:
        raise _stop(f"削边销侧尖宽 {side:g} 偏移 {need:.3f} mm 后碰孔壁（孔 Φ{hole2_min:g}）")
    x2_min = hole2_min - pin2_max
    x2_max = hole2_mm + hole2_upper - (pin2_max - it6)
    return dict(
        pin1_nominal=hole1_min, pin1_upper=es1, pin1_lower=ei1, x1_min=round(x1_min, 4), x1_max=round(x1_max, 4),
        pin2_nominal=hole2_mm, pin2_upper=round(pin2_max - hole2_mm, 4),
        pin2_lower=round(pin2_max - it6 - hole2_mm, 4), pin2_max=pin2_max, land=land, side=side, fixture_pm=fixture,
        need_compensation=round(need, 4), x2_min=round(x2_min, 4), x2_max=round(x2_max, 4),
        x2_min_textbook=round(2 * land * need / hole2_min, 4),
        compensation=round(diamond_allowance(hole2_min, pin2_max, land), 5),
        angle_error_deg=round(math.degrees(math.atan((x1_max + x2_max) / (2 * pitch_mm))), 4),
        position_error_mm=round(x1_max / 2, 4))


def clamp_force(*, process_force_N: float, clamps: int, friction_support: float, friction_pad: float,
                safety_factor: float = 2.5) -> dict[str, float]:
    """切向工艺力只靠摩擦抵抗时每个压板需要的夹紧力 W = K·F / (n·(μ1 + μ2))。
    推导：工件上下两面（支承面 μ1、压点 μ2）在夹紧力下各产生摩擦力 μ·W，n 个压板合计须抵住 K 倍工艺力：
    n·(μ1 + μ2)·W ≥ K·F。μ1、μ2、K 均为假设值，须确认；有可靠的挡块或定位销承受切向力时不用本式。"""
    if friction_support + friction_pad <= 0:
        raise _stop("摩擦系数之和须大于 0", SPEC_INVALID)
    w = safety_factor * process_force_N / (clamps * (friction_support + friction_pad))
    return dict(clamp_force_N=round(w, 1), safety_factor=safety_factor, friction_support=friction_support,
                friction_pad=friction_pad)


# 内六角螺钉 8.8 级：应力截面积 mm²（GB/T 3098.1，同 calc.BOLT_AS），屈服 640 MPa
STRAP_STRESS_MPa = 150.0  # 45# 压板许用弯曲应力：屈服按保守值 300 MPa、安全系数 2（均为假设）


def strap_clamp(*, clamp_force_N: float, a_mm: float, b_mm: float, size: str, strap_width_mm: float,
                strap_thickness_mm: float, slot_width_mm: float, torque_factor_low: float = 0.15,
                torque_factor_high: float = 0.25) -> dict[str, float]:
    """螺旋压板（螺钉在压点与支承之间）：杠杆平衡 F螺钉 = W·(a+b)/b，支承反力 R = W·a/b；
    危险截面在螺钉处长槽，M = W·a，Z = (B − 槽宽)·H²/6，σ = M/Z。
    拧紧力矩 T = K·F·d（扭矩系数法，K 随润滑和表面在 0.15–0.25 之间，为假设值）：
    按 K 上限给出达到夹紧力所需力矩，按 K 下限给出该力矩下可能出现的最大预紧力和压紧力。"""
    from .calc import BOLT_AS

    d = float(size[1:])
    force = clamp_force_N * (a_mm + b_mm) / b_mm
    torque = torque_factor_high * force * d / 1000
    force_max = torque * 1000 / (torque_factor_low * d)
    clamp_max = force_max * b_mm / (a_mm + b_mm)
    modulus = (strap_width_mm - slot_width_mm) * strap_thickness_mm ** 2 / 6
    return dict(screw_force_N=round(force, 1), heel_force_N=round(clamp_force_N * a_mm / b_mm, 1),
                torque_Nm=round(torque, 2), screw_force_max_N=round(force_max, 1),
                clamp_force_max_N=round(clamp_max, 1),
                screw_allow_N=round(0.7 * 640 * BOLT_AS[size], 1),
                strap_stress_MPa=round(clamp_max * a_mm / modulus, 2))


def guided_unit_loads(*, orientation: str, payload_kg: float, carried_kg: float, rod_kg: float, cg_ahead_mm: float,
                      cg_offset_mm: float, pitch_mm: float, gap_mm: float, stroke_mm: float, plate_mm: float,
                      rod_d_mm: float, bush_mm: float, bush_clearance_mm: float, friction: float,
                      process_force_N: float, speed_mm_s: float, accel_time_s: float) -> dict[str, float]:
    """双导杆导向单元在全伸出（最不利）位置的载荷、挠度和气缸所需力。长度 mm，质量 kg。

    模型与推导（静力学和梁的基本式，不含经验系数）：
    - 每根导杆在导套两端简支（跨距 = 导套长 L），外伸段受载。水平使用时重力垂直于导杆：对导套前端面
      取矩 M = Σ G_i·a_i，等效外伸长 a = M/F；两端反力 R前 = F(a+L)/L、R后 = F·a/L；
      外伸端挠度 δ = F·a²·(a+L)/(3EI)。负载重心的横向偏移按杠杆分给两杆，受力大的一根占 0.5 + e/P。
    - 竖直上推时重力沿导杆方向，偏心只产生力矩 M = G·e，两杆各分一半，两端反力 R = M/(2L)，
      外伸端挠度 δ = (M/2)·a·(2L+3a)/(6EI)。导杆与推板的框架作用忽略（偏保守）。
    - 导套间隙：最大直径间隙 c 时导杆在导套内一端靠一侧、另一端靠另一侧，轴线倾角 c/L、前端面处偏 c/2，
      距前端面 p 处偏移 c·(1/2 + p/L)。水平时由重力压向下方（下垂）；竖直时由偏心力矩压向一侧（横向偏移，
      偏心为零时导杆在间隙内仍可处于任意位置，同样计入）。
    - 末端偏移在推板前面（p = gap+stroke+推板厚；水平且等效外伸 a 更大时取 a，偏保守）：
      间隙项与梁变形（弹性项，载荷点以外按转角直线外推）相加。
    - 弯曲应力 σ = M杆/W；导套比压 p = R大/(d·L/2)（假设反力分布在端部半长上）；pv = p·v。
    - 气缸伸出力 = μ·ΣR + 工艺力 + m·v/t（竖直再加重力）；动能 E = m·v²/2。
    """
    if orientation not in ("horizontal", "vertical_up"):
        raise _stop("orientation 只支持 horizontal 或 vertical_up", SPEC_INVALID)
    g, young = 9.81, 206000.0
    inertia, modulus = math.pi * rod_d_mm ** 4 / 64, math.pi * rod_d_mm ** 3 / 32
    total_kg = payload_kg + carried_kg + rod_kg
    reach = gap_mm + stroke_mm
    point = reach + plate_mm
    out_kg = rod_kg * reach / (reach + bush_mm)  # 导杆只有外伸部分计悬臂
    if orientation == "horizontal":
        if cg_offset_mm > pitch_mm / 2:
            raise _stop(f"负载重心横向偏移 {cg_offset_mm:g} 超过导杆中心距的一半 {pitch_mm / 2:g}")
        loads = [(payload_kg * g, reach + plate_mm + cg_ahead_mm), (carried_kg * g, reach + plate_mm / 2),
                 (out_kg * g, reach / 2)]
        force = sum(f for f, _ in loads)
        moment = sum(f * a for f, a in loads)
        share = 0.5 + cg_offset_mm / pitch_mm
        rod_force = loads[0][0] * share + (force - loads[0][0]) / 2
        rod_moment = loads[0][0] * loads[0][1] * share + (moment - loads[0][0] * loads[0][1]) / 2
        arm = rod_moment / rod_force if rod_force else 0.0
        r_max = rod_force * (arm + bush_mm) / bush_mm
        r_sum = force + 2 * moment / bush_mm
        point = max(point, arm)
        elastic = (rod_force * arm ** 2 * (arm + bush_mm) / (3 * young * inertia)
                   + rod_force * arm * (2 * bush_mm + 3 * arm) / (6 * young * inertia) * (point - arm))
        weight_axial = 0.0
    else:
        moment = payload_kg * g * cg_offset_mm
        rod_moment = moment / 2
        r_max = rod_moment / bush_mm
        r_sum = 2 * moment / bush_mm
        elastic = (rod_moment * reach * (2 * bush_mm + 3 * reach) / (6 * young * inertia)
                   + rod_moment * (bush_mm + 3 * reach) / (3 * young * inertia) * plate_mm)
        weight_axial = total_kg * g
    play = bush_clearance_mm * (0.5 + point / bush_mm)
    speed = speed_mm_s / 1000
    inertial = total_kg * speed / accel_time_s
    friction_N = friction * r_sum
    pressure = r_max / (rod_d_mm * bush_mm / 2)
    return dict(
        total_kg=round(total_kg, 3), reaction_max_N=round(r_max, 1), friction_N=round(friction_N, 1),
        extend_force_N=round(friction_N + process_force_N + inertial + weight_axial, 1),
        retract_force_N=round(max(friction_N + inertial - weight_axial, 0.0), 1),
        deflection_elastic_mm=round(elastic, 4), clearance_sag_mm=round(play, 4),
        deflection_mm=round(elastic + play, 4), stress_MPa=round(rod_moment / modulus, 1),
        bush_pressure_MPa=round(pressure, 3), pv=round(pressure * speed, 3),
        kinetic_J=round(total_kg * speed ** 2 / 2, 3))


def gripper_grip(*, part_mass_kg: float, accel_m_s2: float, friction: float, safety_factor: float,
                 cg_offset_mm: float, grip_length_mm: float, pad_height_mm: float, pad_width_mm: float,
                 jaw_force_N: float, finger_thickness_mm: float, finger_width_mm: float) -> dict[str, float]:
    """平行气爪外夹、靠摩擦保持时的夹持力和手指校核。

    推导：
    - 两指各提供摩擦力 μN，须抵住 S 倍的重力加惯性力：2μN ≥ S·m·(g+a)，故 N需 = S·m·(g+a)/(2μ)。
    - 重心偏离夹持轴线 e 时，绕夹持轴的力矩只靠两接触面的扭转摩擦：均匀压力圆面 T = (2/3)·μ·N·R，
      R 取与接触面同面积的圆半径，两面合计 Tmax = 2·(2/3)·μ·N·R，偏载力矩 T = S·m·(g+a)·e。
    - 直线摩擦与扭转摩擦共用同一法向力，须合成校核：u = S·m(g+a)/(2μN) + T/Tmax ≤ 1。摩擦极限面是凸的，
      连接纯直线与纯扭转两个端点的直线在其内侧，故线性叠加不依赖接触压力模型且偏保守
      （常用的椭圆近似 √(u线²+u扭²) 结果更宽）。
    - 手指按矩形悬臂梁：气爪按样本夹持力 F 顶在高度 L 处，σ = 6·F·L/(b·t²)，δ = F·L³/(3·E·I)，I = b·t³/12。
    - 爪根力矩 M = F·L。
    """
    if not 0 < friction <= 1:
        raise _stop("摩擦系数须在 0 到 1 之间", SPEC_INVALID)
    young = 69000.0  # 6061-T6 弹性模量 MPa
    load = safety_factor * part_mass_kg * (9.81 + accel_m_s2)
    need = load / (2 * friction)
    radius = math.sqrt(pad_height_mm * pad_width_mm / math.pi)
    torque_capacity = 2 * (2 / 3) * friction * jaw_force_N * radius / 1000
    inertia = finger_width_mm * finger_thickness_mm ** 3 / 12
    linear = need / jaw_force_N
    torsion = load * cg_offset_mm / 1000 / torque_capacity
    return dict(
        linear_utilization=round(linear, 4), torsion_utilization=round(torsion, 4),
        combined_utilization=round(linear + torsion, 4),
        required_force_N=round(need, 2), torque_Nm=round(load * cg_offset_mm / 1000, 4),
        torque_capacity_Nm=round(torque_capacity, 4), jaw_moment_Nm=round(jaw_force_N * grip_length_mm / 1000, 3),
        finger_stress_MPa=round(6 * jaw_force_N * grip_length_mm / (finger_width_mm * finger_thickness_mm ** 2), 1),
        finger_deflection_mm=round(jaw_force_N * grip_length_mm ** 3 / (3 * young * inertia), 4))
