"""直线导向单元选型与布置：从小到大试导杆直径，气缸按算出的伸出力从库里选。"""
import math

from cadmcp import fixture_calc, pneumatic_screen, calc, standards
from cadmcp.errors import CHECKS_NOT_PASSED, CadError
from cadmcp.registry.modules import cylinder_from_library, screw_from_library

# 导杆直径: (铜套外径, 尾端螺钉)
RODS = {12: (18, "M5"), 16: (22, "M6"), 20: (28, "M8"), 25: (35, "M8")}
BODY_T, PUSH_T = 15, 20
BUSH_RATIOS = (2, 2.5, 3, 4)
AL, STEEL = 2700e-9, 7850e-9  # kg/mm³


def _ten(value):
    return 10 * math.ceil(value / 10 - 1e-9)


def unit(library, *, stroke_mm, orientation, payload_kg, cg_ahead_mm, cg_offset_mm, process_force_N, speed_mm_s,
         pressure_MPa, load_rate, friction, allow_pressure_MPa, allow_pv, max_deflection_mm, accel_time_s, prefix):
    reasons = []
    def size(d, bush_od, rod_screw, clearance, bush_l):
        thrust, seen = max(process_force_N, 1.0), []
        for _ in range(6):  # 气缸尺寸影响中心距和质量，推力又决定气缸：迭代到缸不再变
            cyl = cylinder_from_library(library, stroke_mm=stroke_mm, thrust_N=thrust, pressure_MPa=pressure_MPa,
                                        load_rate=load_rate)
            pitch = _ten(cyl["body_width"] + bush_od + 10)
            nut_code = "NUT-" + cyl_thread_of(library, cyl["code"]) + "-thin"
            nut = library.items[nut_code]["properties"]
            nut_t, nut_s = float(nut["厚度"]), float(nut["对边"])
            nut_cbore = math.ceil(nut_s * 1.7)
            seat_d = standards.counterbore(rod_screw)[0]
            push_l = _ten(pitch + seat_d + 16)
            push_w = max(50, _ten(nut_cbore + 20))
            gap = cyl["rod_retract"] - BODY_T
            length = gap + cyl["stroke"] + bush_l + 2
            loads = fixture_calc.guided_unit_loads(
                orientation=orientation, payload_kg=payload_kg, carried_kg=push_l * push_w * PUSH_T * AL,
                rod_kg=2 * math.pi / 4 * d * d * length * STEEL, cg_ahead_mm=cg_ahead_mm, cg_offset_mm=cg_offset_mm,
                pitch_mm=pitch, gap_mm=gap, stroke_mm=cyl["stroke"], plate_mm=PUSH_T, rod_d_mm=d, bush_mm=bush_l, bush_clearance_mm=clearance,
                friction=friction, process_force_N=process_force_N, speed_mm_s=speed_mm_s, accel_time_s=accel_time_s)
            if loads["extend_force_N"] <= cyl["available_N"]:
                break
            if cyl["code"] in seen:
                break
            seen.append(cyl["code"])
            thrust = loads["extend_force_N"]
        return loads, cyl, pitch, gap, length, nut_code, nut_t, nut_cbore, push_l, push_w

    for d, (bush_od, rod_screw) in RODS.items():
        clearance = round(standards.limit_deviations(d, "H7")[0] - standards.limit_deviations(d, "g6")[1], 4)
        # 导套长从 2d 起逐级加长（间隙引起的下垂与 1/L 相关），到 4d 仍超限才换粗一档导杆
        for ratio in BUSH_RATIOS:
            bush_l = max(int(ratio * d), BODY_T)
            loads, cyl, pitch, gap, length, nut_code, nut_t, nut_cbore, push_l, push_w = size(d, bush_od, rod_screw,
                                                                                         clearance, bush_l)
            if loads["deflection_mm"] <= max_deflection_mm:
                break
        bore = cyl["bore"]
        areas = pneumatic_screen.single_rod_areas(bore, calc.CYL_BORES[bore])
        retract_available = round(pressure_MPa * areas["pull_area_mm2"] * load_rate, 1)
        failed = [text for text, bad in (
            (f"末端下垂 {loads['deflection_mm']:g} > {max_deflection_mm:g}", loads["deflection_mm"] > max_deflection_mm),
            (f"应力 {loads['stress_MPa']:g} > 120", loads["stress_MPa"] > 120),
            (f"比压 {loads['bush_pressure_MPa']:g} > {allow_pressure_MPa:g}",
             loads["bush_pressure_MPa"] > allow_pressure_MPa),
            (f"pv {loads['pv']:g} > {allow_pv:g}", loads["pv"] > allow_pv)) if bad]
        if not failed:
            break
        reasons.append(f"Φ{d}：" + "、".join(failed))
    else:
        raise CadError(CHECKS_NOT_PASSED, "导杆直径到 Φ25 仍不够：" + "；".join(reasons), details={"reasons": reasons})

    mount = library.items[cyl["code"]]["mount"]
    cyl_screw = screw_from_library(library, size=mount["screw"], grip_mm=BODY_T, min_engagement_d=1,
                                   max_engagement_mm=cyl["thread_depth"] - 2)
    seat_dia, seat_depth = standards.counterbore(rod_screw)
    size = float(rod_screw[1:])
    end_screw = screw_from_library(library, size=rod_screw, grip_mm=PUSH_T - seat_depth, min_engagement_d=1,
                                   max_engagement_mm=2 * size)
    head_gap = round(gap - float(mount["screw"][1:]), 2)
    mx = math.ceil(pitch / 2 + bush_od / 2 + 12)
    body_w = max(60, _ten(cyl["body_width"] + 30))
    body_l, my = 2 * (mx + 12), body_w / 2 - 12
    tool_x, tool_y = math.floor(pitch / 2 - seat_dia / 2 - 8), push_w / 2 - 10
    nut_depth = nut_t + 1
    half = pitch / 2
    components = [dict(id="body", source=f"part:{prefix}_GuideBody"),
                  dict(id="cyl", source=f"lib:{cyl['code']}", place=dict(align="CS_Mount", to="body.CS_Cyl")),
                  dict(id="push", source=f"part:{prefix}_PushPlate",
                       place=dict(to="cyl.CS_RodEnd", rotate=[180, 0, 0])),  # 装在运动基准上随杆移动；转回正面
                  dict(id="nut", source=f"lib:{nut_code}",
                       place=dict(to="push.CS_Origin", offset=[0, 0, PUSH_T - nut_depth]))]
    for i, x in enumerate((-half, half)):
        components.append(dict(id=f"bush{i + 1}", source=f"part:{prefix}_Bush",
                               place=dict(to="body.CS_Origin", offset=[x, 0, BODY_T - bush_l])))
        components.append(dict(id=f"rod{i + 1}", source=f"part:{prefix}_GuideRod",
                               place=dict(to="push.CS_Origin", offset=[x, 0, -length])))
    return dict(
        **loads, bush_clearance=clearance, rod_d=d, bush_od=bush_od, bush_l=bush_l, pitch=pitch, gap=gap, rod_l=length,
        cyl_code=cyl["code"], cyl_stroke=cyl["stroke"], extend_available_N=cyl["available_N"],
        retract_available_N=retract_available, body_t=BODY_T, body_l=body_l, body_w=body_w, push_t=PUSH_T,
        push_l=push_l, push_w=push_w, mx=mx, my=my, tool_x=tool_x, tool_y=tool_y, nut_cbore=nut_cbore,
        nut_depth=nut_depth, cyl_rod_dia=cyl["rod_dia"], cyl_rod_am=cyl["rod_am"], thread_hole=standards.clearance(f"M{cyl_thread_of(library, cyl['code']).split('x')[0][1:]}"),
        thread_out=max(cyl["rod_am"] - PUSH_T, 0), tail=cyl["stroke"] + 2, head_gap=head_gap,
        rod_screw=end_screw["code"], rod_screw_size=rod_screw, rod_thread_depth=math.ceil(end_screw["engagement"] + 2),
        cyl_screw=cyl_screw["code"], nut_code=nut_code, components=components,
        asm_sheet="A2" if length > 180 else "auto")  # 长行程装配图在小图幅上引线会穿过技术要求


def cyl_thread_of(library, code):
    """活塞杆螺纹，如 'Φ12 M10×1.25' → 'M10x1.25'。"""
    return str(library.items[code]["properties"]["活塞杆"]).split()[1].replace("×", "x")
