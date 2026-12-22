"""气缸推头尺寸：杆端螺纹规格和长度取自气缸库条目。"""
import math
import re

from cadmcp import standards
from cadmcp.errors import CHECKS_NOT_PASSED, SPEC_INVALID, CadError
from cadmcp.rules import hole_edge_screen_mm

WRENCH_MM = (17, 19, 22, 24, 27, 30, 32, 36, 41, 46, 50, 55)  # 常用扳手对边
MARGIN_MM = 2  # 螺纹深超出杆端螺纹长
WEB_MM = 2.0


def _stop(message, code=CHECKS_NOT_PASSED):
    return CadError(code, message, details={"reasons": [message]})


def _point(diameter):
    return diameter / 2 / math.tan(math.radians(59))  # 118° 钻尖深


def rod_head(library, *, cylinder, top_screw, top_pitch_mm, side_mm, min_engagement_d):
    item = library.items.get(cylinder)
    if not item or item.get("design_role") != "pneumatic_cylinder" or "尺寸核对" not in item.get("properties", {}):
        raise _stop(f"{cylinder} 不是库里尺寸核对过的气缸", SPEC_INVALID)
    part = library.get(cylinder)
    found = re.search(r"M(\d+(?:\.\d+)?)×(\d+(?:\.\d+)?)", part.properties.get("活塞杆", ""))
    if not found:
        raise _stop(f"{cylinder} 没有登记杆端螺纹（properties.活塞杆）", SPEC_INVALID)
    d, pitch, thread = standards.tapped_size(f"M{found[1]}×{found[2]}")
    pilot_dia, pitch_mm = standards.tap_drill(thread), float(found[2])
    am = round(part.references["CS_RodEnd"].origin[2] - part.bbox.zmin, 3)  # 杆肩到杆尖
    nut_code = f"NUT-M{found[1]}x{found[2]}-thin"
    if nut_code not in library.items:
        raise _stop(f"库里没有 {thread} 薄螺母，防松未设计")
    nut = library.get(nut_code)
    nut_m, nut_s = nut.bbox.zmax, float(nut.properties["对边"])
    thread_depth = math.ceil(am + MARGIN_MM)
    pilot_depth = math.ceil(thread_depth + max(0.5 * d, 3 * pitch_mm))
    min_wall = max(4.0, 0.5 * d)
    floor = max(4.0, 0.5 * d)

    top = top_screw != "none"
    if not top and top_pitch_mm:
        raise _stop("给了 top_pitch_mm 但 top_screw 为 none", SPEC_INVALID)
    need_side = max(d + 2 * min_wall, nut_s)
    p, top_holes, top_features, height = 0.0, [], [], pilot_depth + _point(pilot_dia) + floor
    if top:
        tn = float(top_screw[1:])
        # 自动孔距取两者较大：避开中心螺纹孔；对接板上的螺钉沉孔之间留够壁厚
        p = top_pitch_mm or math.ceil(max(math.sqrt(2) * ((d + tn) / 2 + WEB_MM),
                                          standards.counterbore(top_screw)[0] + WEB_MM))
        if p < tn + WEB_MM:
            raise _stop(f"上面螺孔孔距 {p:g} 时孔间壁厚不足 {WEB_MM:g} mm")
        drill = standards.tap_drill(top_screw)
        top_thread = 2 * tn
        top_pilot = math.ceil(top_thread + max(0.5 * tn, 3 * standards.COARSE_PITCH[int(tn)]))
        need_side = max(need_side, p + tn + 2 * hole_edge_screen_mm(tn))
        top_total = top_pilot + _point(drill)
        overlap = p / math.sqrt(2) < (d + tn) / 2 + WEB_MM  # 俯视与中心孔重叠时上下两孔须错开高度
        height = max(height + (top_total if overlap else 0), top_total + floor)
        points = [[sx * p / 2, sy * p / 2] for sx in (-1, 1) for sy in (-1, 1)]
        top_features = [dict(feature="hole", name="TopTap", type="tapped", size=top_screw, face="top",
                             depth=top_pilot, thread_depth=top_thread, positions=points)]
        top_holes = [dict(component="head", feature="TopTap", screw=top_screw)]
    side = side_mm or next((w for w in WRENCH_MM if w >= need_side - 1e-9), None)
    if side is None:
        raise _stop(f"需要边长 {need_side:g} mm，超出扳手系列上限 {WRENCH_MM[-1]} mm")
    if side < need_side - 1e-9:
        raise _stop(f"推块壁厚不够：边长 {side:g} mm，需 {need_side:g} mm，差 {need_side - side:g} mm")
    height = 5 * math.ceil(height / 5)
    socket = dict(feature="hole", name="RodThread", type="tapped", size=thread, face="bottom", depth=pilot_depth,
                  thread_depth=thread_depth, positions=[[0, 0]])
    return dict(thread=thread, d=d, am=am, nut_code=nut_code, nut_m=nut_m, nut_s=nut_s, side=side, height=height,
                thread_depth=thread_depth, pilot_depth=pilot_depth, engagement=round(am - nut_m, 3),
                min_engagement=min_engagement_d * d, wall=(side - d) / 2, min_wall=min_wall, top_pitch=p,
                features=[socket, *top_features], top_holes=top_holes)
