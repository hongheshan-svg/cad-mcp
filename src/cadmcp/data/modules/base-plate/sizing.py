"""底板孔位展开与校核：孔到板边、孔与孔之间的壁厚不够就停下并说明差多少。"""
from itertools import combinations
from math import hypot

from cadmcp import standards
from cadmcp.errors import CHECKS_NOT_PASSED, CadError
from cadmcp.rules import hole_edge_screen_mm

WEB_MM = 2.0  # 规则 R006 的孔间壁厚预筛值


def hole_layout(library, *, holes, length_mm, width_mm, thickness_mm, frame_screw, frame_inset_mm):
    features, port_holes, placed, reasons = [], [], [], []
    for index, group in enumerate(holes):
        size = group["screw"]
        xs, ys = (sorted({group[f"center_{a}"] - group[f"pitch_{a}"] / 2,
                          group[f"center_{a}"] + group[f"pitch_{a}"] / 2}) for a in "xy")
        points = [[round(x, 6), round(y, 6)] for x in xs for y in ys]
        name = f"Group{index + 1}"
        features.append(dict(feature="hole", name=name, type="tapped", size=size, positions=points))
        port_holes.append(dict(component="base", feature=name, screw=size))
        nominal = float(size[1:])
        placed += [(f"holes[{index}] {size} ({x:g}, {y:g})", x, y, nominal / 2, nominal) for x, y in points]
        if thickness_mm < 1.125 * nominal - 1e-9:
            reasons.append(f"holes[{index}] {size} 螺纹深度不足：板厚 {thickness_mm:g} mm，需 {1.125 * nominal:g} mm，"
                           f"差 {1.125 * nominal - thickness_mm:g} mm")
    diameter, depth = standards.counterbore(frame_screw)
    nominal = float(frame_screw[1:])
    x, y = length_mm / 2 - frame_inset_mm, width_mm / 2 - frame_inset_mm
    corners = [[sx * x, sy * y] for sx in (-1, 1) for sy in (-1, 1)]
    features.append(dict(feature="hole", name="FrameFix", type="counterbore", size=frame_screw, positions=corners))
    placed += [(f"固定孔 {frame_screw} ({u:g}, {v:g})", u, v, diameter / 2, nominal) for u, v in corners]
    floor = depth + nominal / 2
    if thickness_mm < floor - 1e-9:
        reasons.append(f"固定孔沉孔深 {depth:g} mm，板厚 {thickness_mm:g} mm，需 {floor:g} mm，"
                       f"差 {floor - thickness_mm:g} mm")
    for label, u, v, radius, d in placed:
        wall = min(length_mm / 2 - abs(u), width_mm / 2 - abs(v)) - radius
        need = hole_edge_screen_mm(d)
        if wall < need - 1e-9:
            reasons.append(f"{label} 孔边距不足：到板边壁厚 {wall:.2f} mm，需 {need:.2f} mm，差 {need - wall:.2f} mm")
    for a, b in combinations(placed, 2):
        wall = hypot(a[1] - b[1], a[2] - b[2]) - a[3] - b[3]
        if wall < WEB_MM - 1e-9:
            reasons.append(f"{a[0]} 与 {b[0]} 间壁厚 {wall:.2f} mm，需 {WEB_MM:g} mm，差 {WEB_MM - wall:.2f} mm")
    if reasons:
        more = f"（另有 {len(reasons) - 8} 项）" if len(reasons) > 8 else ""
        raise CadError(CHECKS_NOT_PASSED, "孔位校核不通过：" + "；".join(reasons[:8]) + more,
                       details={"reasons": reasons})
    return dict(features=features, top_holes=port_holes, hole_count=len(placed))
