"""顶板厚度选择（四角支承板按对角跨度的简支梁偏保守估算）与底板附加孔组。"""
import math
from itertools import combinations

from cadmcp import standards
from cadmcp.errors import CHECKS_NOT_PASSED, SPEC_INVALID, CadError
from cadmcp.rules import hole_edge_screen_mm

STOCK_MM = (12, 15, 20, 25, 30)
YIELD_MPA = 235.0
E_MPA = 206000.0


def _floor_min_T(size):
    """开内六角沉孔的板最小厚度：沉孔深 + 头下余厚 d/2（与 pneumatic-push、base-plate 同一准则，经验值）。"""
    return standards.counterbore(size)[1] + float(size[1:]) / 2


def plate_thickness(library, *, load_N, length_mm, width_mm, safety_factor, max_deflection_mm, post_screw,
                    fix_screw=None, fix_hole=None, mount_screw=None):
    """取同时满足弯曲应力、挠度和各沉孔头下余厚的最薄档位（顶板底板同厚）。"""
    screws = [post_screw, mount_screw, fix_screw if fix_hole != "clearance" else None]
    min_T = max(_floor_min_T(s) for s in screws if s)
    span, breadth = math.hypot(length_mm, width_mm), min(length_mm, width_mm)
    if breadth <= 0:
        raise CadError(CHECKS_NOT_PASSED, "板尺寸放不下四根立柱",
                       details={"reasons": [f"立柱中心距为 {length_mm:g}×{width_mm:g} mm，板长宽须加大"]})
    allowable = YIELD_MPA / safety_factor
    for t in STOCK_MM:
        if t < min_T - 1e-9:
            continue
        stress = 1.5 * load_N * span / (breadth * t * t)
        deflection = load_N * span ** 3 / (4 * E_MPA * breadth * t ** 3)
        if stress <= allowable and deflection <= max_deflection_mm:
            break
    else:
        reason = (f"最厚 {t} mm 仍不够：应力 {stress:.1f}/{allowable:.1f} MPa，"
                  f"挠度 {deflection:.3f}/{max_deflection_mm:g} mm")
        raise CadError(CHECKS_NOT_PASSED, reason, details={"reasons": [reason]})
    return dict(T=t, stress_MPa=round(stress, 3), allowable_MPa=round(allowable, 3),
                deflection_mm=round(deflection, 5))


WEB_MM = 2.0  # 规则 R006 的孔间壁厚预筛值


def bottom_holes(library, *, plate_T, length_mm, width_mm, PX, PY, post_D, post_screw, fix_screw=None,
                 fix_hole=None, fix_offset_mm=None, mount_screw=None, mount_pitch_mm=None):
    """底板固定孔（四个，位于两立柱之间靠近立柱处，不占通道）和中央连接孔组。"""
    if fix_screw is None and (fix_hole is not None or fix_offset_mm is not None):
        raise CadError(SPEC_INVALID, "给了固定孔参数但没有 fix_screw")
    if (mount_screw is None) != (mount_pitch_mm is None):
        raise CadError(SPEC_INVALID, "mount_screw 与 mount_pitch_mm 须同时给出")
    post_cbore = standards.counterbore(post_screw)[0]
    posts = [(sx * PX / 2, sy * PY / 2) for sx in (-1, 1) for sy in (-1, 1)]
    features, holes, reasons, placed, notes, checks = [], [], [], [], [], []

    def group(name, label, size, form, points):
        cbore, depth = standards.counterbore(size)
        opening = cbore if form == "counterbore" else standards.clearance(size)
        if form == "counterbore" and plate_T < _floor_min_T(size) - 1e-9:
            reasons.append(f"{label}沉孔深 {depth:g}，板厚 {plate_T:g}，底下余厚 {plate_T - depth:g} 小于 "
                           f"{float(size[1:]) / 2:g} mm")
        points = [[round(x, 6), round(y, 6)] for x, y in points]
        features.append(dict(feature="hole", name=name, type=form, size=size, face="top", positions=points))
        holes.append(dict(component="Bottom", feature=name, screw=size))
        for x, y in points:
            # 钉头占位按沉孔直径（过孔时同样取它，偏保守）
            edge = min(length_mm / 2 - abs(x), width_mm / 2 - abs(y)) - cbore / 2
            need = hole_edge_screen_mm(float(size[1:]))
            if edge < need - 1e-9:
                reasons.append(f"{label}({x:g}, {y:g}) 孔边距不足：壁厚 {edge:.2f}，需 {need:.2f} mm")
            gap = min(math.dist((x, y), p) for p in posts)
            if gap - (post_cbore + opening) / 2 < WEB_MM - 1e-9:
                reasons.append(f"{label}({x:g}, {y:g}) 与立柱螺钉沉孔相碰：间壁 {gap - (post_cbore + opening) / 2:.2f}，"
                               f"需 {WEB_MM:g} mm")
            elif gap - (post_D + cbore) / 2 < 1 - 1e-9:
                reasons.append(f"{label}({x:g}, {y:g}) 钉头与立柱相碰：净距 {gap - (post_D + cbore) / 2:.2f}，需 1 mm")
            placed.append((f"{label}({x:g}, {y:g})", x, y, cbore / 2))

    if fix_screw is not None:
        form = fix_hole or "counterbore"
        cbore = standards.counterbore(fix_screw)[0]
        offset = post_D / 2 + cbore / 2 + 2 if fix_offset_mm is None else fix_offset_mm
        y = PY / 2 - offset
        if y <= 0:
            reasons.append(f"固定孔放不下：立柱中心距 Y {PY:g} 的一半小于偏距 {offset:g} mm")
        group("FrameFix", "固定孔", fix_screw, form, [(sx * PX / 2, sy * y) for sx in (-1, 1) for sy in (-1, 1)])
        notes.append(f"固定孔 4×{fix_screw}（{'沉孔' if form == 'counterbore' else '过孔'}）位于立柱列上、立柱内侧 "
                     f"{offset:g} mm")
        checks.append(f"固定孔中心距 X {PX:g}、Y {2 * y:g} mm 与机架螺纹孔一致")
    if mount_screw is not None:
        h = mount_pitch_mm / 2
        group("Mount", "中央连接孔", mount_screw, "counterbore", [(sx * h, sy * h) for sx in (-1, 1) for sy in (-1, 1)])
        notes.append(f"中央连接孔 4×{mount_screw} 孔距 {mount_pitch_mm:g}×{mount_pitch_mm:g}，钉头沉入底板上面")
        checks.append(f"中央连接螺钉头不高出底板上面，孔距 {mount_pitch_mm:g} mm")
    for a, b in combinations(placed, 2):
        wall = math.dist(a[1:3], b[1:3]) - a[3] - b[3]
        if wall < WEB_MM - 1e-9:
            reasons.append(f"{a[0]} 与 {b[0]} 间壁厚 {wall:.2f}，需 {WEB_MM:g} mm")
    if reasons:
        raise CadError(CHECKS_NOT_PASSED, "底板孔位校核不通过：" + "；".join(reasons[:8]),
                       details={"reasons": reasons})
    return dict(features=features, base_holes=holes,
                port_note="底板下面（" + "；".join(notes) + "）",
                assumption="；".join(notes) + "。这些螺钉从底板上面装入，须在装顶板前拧紧；螺钉未列入明细表，强度和预紧未校核",
                acceptance=checks)
