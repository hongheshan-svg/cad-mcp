"""手动螺旋压板的尺寸：坐标原点在工件压点正下方的底板上面，+X 指向支承柱。"""
import math

from cadmcp.errors import CHECKS_NOT_PASSED, CadError
from cadmcp.fixture_calc import STRAP_STRESS_MPa, strap_clamp

SIZES = ("M8", "M10", "M12")
THICKNESS = (10, 12, 16, 20, 25)
PAD_L, PAD_H, WASHER_T = 8, 3, 4
TIP = PAD_L / 2  # 压板前端超出压点


def _stop(message, reasons=None):
    return CadError(CHECKS_NOT_PASSED, message, details={"reasons": reasons or [message]})


def _layout(clamp_force_N, size, edge_mm, retract_mm, a_mm, b_mm, torque_low, torque_high):
    d = int(size[1:])
    washer = math.ceil(2.2 * d)
    slot = d + 1
    post = 2 * d
    # 螺钉须让开工件，长槽后退时前端仍留 6 mm 实体
    a = a_mm or math.ceil(max(edge_mm + washer / 2 + 3, retract_mm + slot / 2 + 6 + TIP))
    b = b_mm or math.ceil(max(a, retract_mm + post / 2 + slot / 2 + 3, washer / 2 + post / 2 + 3))
    # 先加厚，厚到头再加宽
    widths = [w for w in (25, 30, 32, 40, 50) if w >= 2.5 * d]
    for width, thickness in ((w, t) for w in widths for t in THICKNESS):
        calc = strap_clamp(clamp_force_N=clamp_force_N, a_mm=a, b_mm=b, size=size, strap_width_mm=width,
                           strap_thickness_mm=thickness, slot_width_mm=slot, torque_factor_low=torque_low,
                           torque_factor_high=torque_high)
        if calc["strap_stress_MPa"] <= STRAP_STRESS_MPa:
            break
    return dict(calc, d=d, washer=washer, slot=slot, post=post, width=width, thickness=thickness, a=a, b=b)


def strap(library, *, clamp_force_N, work_height_mm, edge_mm, retract_mm, screw, a_mm, b_mm, hand_torque_Nm,
          torque_low, torque_high, angle_deg, press_x, press_y, prefix, height_tol_mm, max_press_N=None):
    if torque_low > torque_high:
        raise _stop("torque_factor_low 不能大于 torque_factor_high")
    tried = []
    for size in (SIZES if screw == "auto" else (screw,)):
        v = _layout(clamp_force_N, size, edge_mm, retract_mm, a_mm, b_mm, torque_low, torque_high)
        if (v["screw_force_max_N"] <= v["screw_allow_N"] and v["torque_Nm"] <= hand_torque_Nm
                and v["strap_stress_MPa"] <= STRAP_STRESS_MPa):
            break
        tried.append(f"{size}: 螺钉最大预紧 {v['screw_force_max_N']:g}/{v['screw_allow_N']:g} N，"
                     f"力矩 {v['torque_Nm']:g}/{hand_torque_Nm:g} N·m，压板应力 {v['strap_stress_MPa']:g}/150 MPa")
    else:
        raise _stop("夹紧力超出手动螺旋压板能力：" + "；".join(tried), tried)
    d, a, b, slot, post, washer = v["d"], v["a"], v["b"], v["slot"], v["post"], v["washer"]
    reasons = []
    if a - washer / 2 < edge_mm + 2:
        reasons.append(f"a={a:g} 时垫圈压到工件，需 a ≥ {edge_mm + washer / 2 + 2:g}")
    if a - TIP - retract_mm - slot / 2 < 6 - 1e-9:
        reasons.append(f"后退 {retract_mm:g} mm 时长槽开到前端，需 a ≥ {retract_mm + slot / 2 + 6 + TIP:g}")
    if b < retract_mm + post / 2 + slot / 2 + 3 - 1e-9:
        reasons.append(f"后退后支承柱落进长槽，需 b ≥ {retract_mm + post / 2 + slot / 2 + 3:g}")
    if reasons:
        raise _stop("压板布置不通过：" + "；".join(reasons), reasons)

    if max_press_N is not None and v["clamp_force_max_N"] > max_press_N:
        raise _stop(f"扭矩系数取下限时压紧力可达 {v['clamp_force_max_N']:g} N，超过工件受压面允许值 {max_press_N:g} N")
    end = a + b + post / 2 + 3  # 后端盖住支承柱
    length = math.ceil(end + TIP)
    end = length - TIP
    slot_from, slot_to = a - retract_mm - slot / 2, a + slot / 2
    width = v["width"]
    strap_h = work_height_mm + PAD_H  # 压板下面距底板上面
    base_t = 25
    base_x0, base_x1 = a - 2 * d, a + b + post / 2 + 8
    base_l, base_w = math.ceil(base_x1 - base_x0), math.ceil(width + 50)
    base_cx = base_x0 + base_l / 2
    fix_x = [round(base_x0 + 12 - base_cx, 3), round(base_x0 + base_l - 12 - base_cx, 3)]
    fix_y = base_w / 2 - 12
    post_screw = dict(feature="hole", name="PostFix", type="counterbore", size="M8", face="bottom",
                      positions=[[round(a + b - base_cx, 3), 0]])
    base_features = [
        dict(feature="hole", name="ClampTap", type="tapped", size=size, positions=[[round(a - base_cx, 3), 0]]),
        post_screw,
        dict(feature="hole", name="Fix", type="counterbore", size="M8",
             positions=[[x, y] for x in fix_x for y in (-fix_y, fix_y)])]
    rad = math.radians(angle_deg)

    def world(x, y, z):
        return [round(press_x + x * math.cos(rad) - y * math.sin(rad), 4),
                round(press_y + x * math.sin(rad) + y * math.cos(rad), 4), round(z, 4)]

    turn = [0, 0, angle_deg]
    components = [
        dict(id="base", source=f"part:{prefix}_ClampBase", place=dict(offset=world(base_cx, 0, 0), rotate=turn)),
        dict(id="heel", source=f"part:{prefix}_Heel", place=dict(offset=world(a + b, 0, base_t), rotate=turn)),
        dict(id="strap", source=f"part:{prefix}_Strap",
             # 凸台只能建在顶面：压板整体翻面装配，压块朝下
             place=dict(offset=world(0, 0, base_t + strap_h + v["thickness"]), rotate=[180, 0, angle_deg])),
        dict(id="washer", source=f"part:{prefix}_Washer",
             place=dict(offset=world(a, 0, base_t + strap_h + v["thickness"]), rotate=turn))]
    return dict(
        v, size=size, length=length, end=end, center_x=round((end - TIP) / 2, 4),
        slot_length=slot_to - slot_from, slot_center=round((slot_from + slot_to) / 2, 4),
        slot_from_tip=round((slot_from + slot_to) / 2 + TIP, 3), pad_l=PAD_L, pad_h=PAD_H,
        washer_t=WASHER_T, strap_h=strap_h, heel_h=strap_h,
        # 支承柱矮时缩短底孔，留 4 mm 孔底（H ≥ 24 时为螺纹 16、底孔 20）
        heel_drill=min(20, strap_h - 4), heel_thread=min(16, strap_h - 8), base_t=base_t, base_l=base_l, base_w=base_w,
        base_features=base_features, components=components, work_height=work_height_mm,
        tilt_deg=round(math.degrees(math.atan(height_tol_mm / (a + b))), 3),
        grip=strap_h + v["thickness"] + WASHER_T, post_grip=base_t - 9, retract=retract_mm)
