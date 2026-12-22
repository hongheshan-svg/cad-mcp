"""轴类公共换算与小工具（断开视图、局部放大、内孔轮廓、尺寸行常量）。"""
from __future__ import annotations

import math
from decimal import Decimal

from ..ir.resolve import ResolvedPart
from .geometry import text_width


def _dia_text(d: float, tol: str | None, deviations: bool = False) -> str:
    if deviations and tol:
        from ..standards import fit_text
        return fit_text(d, tol)
    return f"Φ{d:g}{tol or ''}"


def _shaft_dia_label(p: ResolvedPart, j: int, deviations: bool = True) -> str:
    th = next((f for f in p.shaft_features if f["kind"] in ("thread", "spline") and f["step"] == j), None)
    if th:  # 外螺纹代号 / 矩形花键标记（GB/T 4459.3 图形符号 ⊓ + N×d×D×B 带公差带；偏差数值见花键参数表）
        return th["callout"] if th["kind"] == "thread" else "⊓" + th["code"]
    if (limits := p.shaft_diameter_deviations.get(j)) is not None:
        upper, lower = (format(Decimal(f"{value:.15g}"), "+f") if value else "0" for value in reversed(limits))
        return f"Φ{p.shaft_steps[j][1]:g}({upper}/{lower})"
    tj = p.shaft_tolerances[j] if p.shaft_tolerances else None
    if p.gear and any(f["kind"] == "gear" and f["step"] == j for f in p.shaft_features):
        tj = p.gear["tip_tolerance"]
    return _dia_text(p.shaft_steps[j][1], tj, deviations and j not in getattr(p, "_dia_code_only", ()))


def cross_hole_zone(p: ResolvedPart, h: dict, sc: float) -> tuple[float, float, float, float]:
    """竖直横孔局部剖范围（模型 mm）：z 向孔两侧各留 3 mm 图纸（不越出所在轴段），y 向通孔全径、盲孔到孔底以下 3 mm 图纸。"""
    z0, z1 = p.step_z(h["step"])
    m = 3.0 / sc
    R = h["D"] / 2
    ext = (h["thread"]["d"] if h["thread"] else h["hole"]) / 2
    za, zb = max(h["z"] - ext - m, z0), min(h["z"] + ext + m, z1)
    if h["through"]:
        return za, zb, -R, R
    cone = h["hole"] / 2 * math.tan(math.radians(31))
    return za, zb, max(R - h["drill"] - cone - m, -R), R


def hub_keyway_symmetry_extra(hk: list, ex: float, ey: float, r_out: float) -> dict:
    """轮毂键槽对称度框格的引线（端视图，图纸 mm）：箭头在槽宽右尺寸界线上、与尺寸线对齐，水平向右 4 mm 后折向上，
    框格在端视图外圆上方（避开 d+t2 竖直尺寸及其外移的文字）。hk = hub_keyway_dims 的结果；r_out = 外圆图上半径。"""
    xr, yw = hk[0].extra["sheet_pts"][1][0], hk[0].extra["sheet_pos"][1]
    xk = round(xr + 4, 2)
    y_frame = max(ey + r_out + 6, yw + 6)
    if len(hk) > 1:  # d+t2 文字外移到槽底之上时（小齿轮/薄壁套），框格横向盖住它就再抬到文字之上
        xt, ty = hk[1].extra["sheet_pos"]
        half = text_width(hk[1].text, 3.5) / 2
        if xk - 3.5 - 1 < xt + 1 and xt - 4.5 < xk - 3.5 + 36:
            y_frame = max(y_frame, ty + half + 2)
    y_frame = round(y_frame, 2)
    return {"sheet_at": (xr, yw), "normal": (0, 1), "elbow_h": {"from": (xr, yw), "to": (xk, yw)},
            "reach": round(y_frame - yw, 2), "sheet_pos": (xk, y_frame)}


def draw_elbow_fcf(s, ex_: dict) -> None:
    """按 hub_keyway_symmetry_extra 画：水平段 + 箭头（指向尺寸界线）+ 竖直段上到框格。"""
    from .. import render_gdt
    from ..render_shaft import _arrow
    (xa, ya), (xb, yb) = ex_["elbow_h"]["from"], ex_["elbow_h"]["to"]
    s.line(xa, ya, xb, yb, 0.25)
    _arrow(s, xa, ya, -1, 0)
    render_gdt.fcf(s, xb, yb, (0, 1), ex_["cells"], reach=ex_["reach"], arrow=False)


def _step_bounds(p: ResolvedPart) -> list[float]:
    zs, z = [0.0], 0.0
    for L, _ in p.shaft_steps:
        z += L
        zs.append(z)
    return zs


def bore_steps(p: ResolvedPart) -> list[float]:
    """内孔台阶/孔底的轴向位置（剖视中贯穿孔径的竖线），不含两端面。"""
    Ltot = p.bbox.zmax - p.bbox.zmin
    zs = {round(b[k], 6) for b in p.shaft_bores for k in ("z0", "z1")}
    return sorted(z for z in zs if 1e-6 < z < Ltot - 1e-6
                  and abs(bore_radius_at(p, z - 1e-6) - bore_radius_at(p, z + 1e-6)) > 1e-9)


def bore_radius_at(p: ResolvedPart, z: float) -> float:
    """z 处内孔半径（无孔 0）。"""
    return max([b["d"] / 2 for b in p.shaft_bores if b["z0"] - 1e-9 <= z <= b["z1"] + 1e-9] or [0.0])


def shaft_text_room(p: ResolvedPart, z: float, d: float) -> float:
    """直径尺寸文字（竖写，整段在轴线上方：轴线点画线不穿过数字，GB/T 4458.4）可用的长度（模型 mm）：
    实心 = 半径；剖开的空心段 = 孔半径（文字在孔的空白里，不压剖面线和孔壁轮廓）。文字起于轴线上 1 mm。"""
    rb = bore_radius_at(p, z)
    if rb > 0:
        return rb
    th = next((f for f in p.shaft_features if f["kind"] == "thread" and f["z0"] - 1e-6 <= z <= f["z1"] + 1e-6), None)
    return th["d1"] / 2 if th else d / 2  # 螺纹段：小径细实线以内


DIA_AXIS_GAP = 1.0  # 直径文字下端离轴线（图纸 mm）


def dia_text_center(cy: float, tw: float) -> float:
    """直径文字放在轮廓内时的文字中心 y（图纸）：整段在轴线上方。"""
    return cy + DIA_AXIS_GAP + tw / 2


def _flank_ra_w(text: str) -> float:
    return 2 * 4.2 * 0.58 + len(text) * 2.0 + 2 + 1.0  # 尖端右侧的符号宽（图纸 mm）


def shaft_step_up_z(p: ResolvedPart, sc: float) -> list[float]:
    """向右变粗的轴肩（模型 z）：细段上的 Ra 符号文字向右写（约 21 mm），会撞上右邻粗段的端面轮廓。"""
    out = []
    for j in range(len(p.shaft_steps) - 1):
        if (p.shaft_steps[j + 1][1] - p.shaft_steps[j][1]) / 2 * sc > 1.0:
            out.append(p.step_z(j)[1])
    return out


TRACK_DY = 4.0      # 上方低一道尺寸行比主行低（图纸 mm）：+10 mm 高过剖切字母（3–8.5）与 Ra 符号（≤ 8.4）
GTOL_ROW = 22.0     # 框格第一行底边：主视图最大轮廓上方（图纸 mm）
GTOL_ROW_GAP = 9.0  # 第二行比第一行高（框格 6 + 间隙 3）


def _lay_x0(z: float, sc: float) -> float:
    """shaft_gtol_layout 排出的框格左端（模型 mm）：引线 z 左 3.5 mm；朝左伸的框格再左移 sh。"""
    return z - getattr(z, "sh", 0.0) - 3.5 / sc


BREAK_GAP = 8.0  # 断开处图上间隙（mm）


def shaft_breaks(p: ResolvedPart) -> list[tuple[float, float]]:
    """细长轴的断开区间（模型 z）：轴长 ≥ 8 倍最大直径时，无键槽/环槽/螺纹/齿轮、无基准与几何公差的长光轴段
    （去掉部分 > 2 倍最大直径）中段断开，两端各保留 max(该段直径, 10 mm)。GB/T 4458.1：较长且沿长度方向形状一致的
    机件可断开缩短绘制，尺寸仍注实长。"""
    if not p.shaft_steps or p.shaft_end_tapers:
        return []
    Ltot = p.bbox.zmax - p.bbox.zmin
    Dm = max(d for _, d in p.shaft_steps)
    if Ltot < 8 * Dm:
        return []
    busy = {f["step"] for f in p.shaft_features}
    busy |= {int(x["target"][5:]) for x in (*p.datums, *p.geotols) if x["target"].startswith("step:")}
    for zb in bore_steps(p):  # 内孔台阶/孔底所在轴段不断开
        busy |= {i for i in range(len(p.shaft_steps)) if p.step_z(i)[0] - 1e-6 <= zb <= p.step_z(i)[1] + 1e-6}
    out = []
    for i, (L, d) in enumerate(p.shaft_steps):
        if i in busy:
            continue
        z0, z1 = p.step_z(i)
        keep = max(d, 10.0)
        if (z1 - z0) - 2 * keep > 2 * Dm:
            out.append((round(z0 + keep, 6), round(z1 - keep, 6)))
    return out


def unbreak_z(p: ResolvedPart, z: float) -> float:
    """落在断开区间内的模型 z 移到左侧保留段中部（符号、尺寸线不能放在断开处）。"""
    for a, b in shaft_breaks(p):
        if a - 1e-9 < z < b + 1e-9:
            i = next(j for j in range(len(p.shaft_steps)) if p.step_z(j)[0] <= a <= p.step_z(j)[1])
            return (p.step_z(i)[0] + a) / 2
    return z


def shaft_view_width(v: "ViewPlan", Ltot: float) -> float:
    return (Ltot - sum(b - a for a, b in v.breaks)) * v.scale + len(v.breaks) * v.break_gap_mm


DETAIL_SCALES = (2.0, 2.5, 4.0, 5.0, 10.0)  # GB/T 14690 放大比例
ROMAN = ("I", "II", "III", "IV", "V", "VI", "VII", "VIII")


def detail_geom(f: dict, scale: float) -> tuple[float, float]:
    """局部放大图（环槽）：放大比例 ds（槽深放大后 ≥ 2 mm，且至少为主视图 2 倍）与区域模型半径 rm（图上半径 ≤ 28 mm）。"""
    h = (f["d"] - f["d2"]) / 2
    if f.get("type") == "circlip":  # 挡圈槽（主视图挤不下）：区域含定位端面（轴段起点），定位尺寸注在放大图内
        need = f["offset"] + f["width"] / 2 + 1.5
        ds = max((k for k in DETAIL_SCALES if k >= 2 * scale and need * k <= 28.0), default=2 * scale)
        return ds, min(need, 0.8 * f["d"] / 2)
    ds = next((k for k in DETAIL_SCALES if h * k >= 2.0 and k >= 2 * scale), DETAIL_SCALES[-1])
    rm = min(f["width"] / 2 + 3.0, 28.0 / ds, 0.8 * f["d"] / 2)
    return ds, rm


def circlip_crowded(f: dict, scale: float) -> bool:
    """挡圈槽定位尺寸（自轴段起点）在主视图放不下数字，且放大图（≥ 2 倍主视图、半径 ≤ 28 mm）能容下定位端面。"""
    if f.get("kind") != "groove" or f.get("type") != "circlip" or f["offset"] <= 1e-6:
        return False
    if f["offset"] * scale >= text_width(f"{f['offset']:g}", 3.5) + 1.5:
        return False
    need = f["offset"] + f["width"] / 2 + 1.5
    return need * 2 * scale <= 28.0 and need <= 0.8 * f["d"] / 2


def detail_sheet(v: "ViewPlan"):
    """放大图内模型 (z, y) → 图纸 (x, y)。"""
    xd, yd = v.origin_on_sheet
    zc, yc, ds = v.detail["zc"], v.detail["yc"], v.scale
    return lambda z, y: (xd + (z - zc) * ds, yd + (y - yc) * ds)


def shaft_sx(v: "ViewPlan", Ltot: float | None, z: float) -> float:
    """轴类主视图：模型 z → 图纸 x（考虑断开）。断开区间内线性映射到间隙。Ltot=None 时由视图宽度反推。"""
    sc = v.scale
    if Ltot is None:
        Ltot = (v.size_mm[0] - len(v.breaks) * v.break_gap_mm) / sc + sum(b - a for a, b in v.breaks)
    x = v.origin_on_sheet[0] - shaft_view_width(v, Ltot) / 2 + z * sc
    for a, b in v.breaks:
        if z >= b:
            x -= (b - a) * sc - v.break_gap_mm
        elif z > a:
            x -= (z - a) * sc - (z - a) / (b - a) * v.break_gap_mm
    return x


def _part_memo(p, name: str, key, fn):
    """按零件缓存纯计算结果（出图检查重试里同一零件反复渲染，直径位置等要算上万次）。
    键带上规划中可能增减的列表长度（自动精度会补基准/框格），零件改了自然失效。"""
    fp = (len(p.datums), len(p.geotols), len(p.shaft_features), len(p.cross_holes), len(p.end_holes),
          len(getattr(p, "center_holes", None) or []))
    cache = p.__dict__.setdefault("_memo", {})
    k = (name, fp, key)
    if k not in cache:
        cache[k] = fn()
    return cache[k]


def split_std_ref(text: str) -> tuple[str, str]:
    """引出标注末尾的标准号（如“挡圈槽 Φ30.3×1.6（GB/T 894-32）”）拆成 (折线上文字, 折线下第二行 "GB/T 894-32")；
    长标注在直径线密集的轴上放不下（用户确认：标准号写在折线下方）。没有标准号时第二项为空。"""
    import re as _re
    m = _re.match(r"^(.*?)\s*（((?:GB/T|GB|JB/T)\s[^）]+)）$", text)
    return (m.group(1), m.group(2)) if m else (text, "")


def _segs_cross(a, b) -> bool:
    """两线段 (x0, y0, x1, y1) 真相交（端点相接不算）。"""
    def orient(px, py, qx, qy, rx, ry):
        v = (qx - px) * (ry - py) - (qy - py) * (rx - px)
        return 0 if abs(v) < 1e-9 else (1 if v > 0 else -1)
    o1 = orient(a[0], a[1], a[2], a[3], b[0], b[1])
    o2 = orient(a[0], a[1], a[2], a[3], b[2], b[3])
    o3 = orient(b[0], b[1], b[2], b[3], a[0], a[1])
    o4 = orient(b[0], b[1], b[2], b[3], a[2], a[3])
    return o1 * o2 < 0 and o3 * o4 < 0


def _leader_outside_shaft(p: ResolvedPart, fv: "ViewPlan", ax: float, ay: float, ex: float, ey: float,
                          xa: float, xb: float, gap: float = 0.5) -> bool:
    """主视图引线 (ax, ay) → (ex, ey)：在本段 [xa, xb] 内穿出外轮廓（上或下，按 ey 在轴线哪侧），之后整段在全轴外轮廓之外
    （不穿相邻轴段）。gap：离轴肩角/轮廓的最小间隙（横孔用 1.5，窄槽段用 0.5）。"""
    cy = fv.origin_on_sheet[1]
    up = ey > cy
    spans = [(min(shaft_sx(fv, None, a), shaft_sx(fv, None, b)), max(shaft_sx(fv, None, a), shaft_sx(fv, None, b)), dd / 2 * fv.scale)
             for (a, b), (_, dd) in ((p.step_z(j), st) for j, st in enumerate(p.shaft_steps))]

    def r_at(x_, pad=0.3):
        return max((r_ for a, b, r_ in spans if a - pad <= x_ <= b + pad), default=0.0)
    if abs(ey - ay) < 1e-6:
        return False
    r0 = r_at((xa + xb) / 2)
    yo = cy + r0 if up else cy - r0
    t0 = (yo - ay) / (ey - ay)
    if not 0.0 <= t0 <= 1.0:
        return abs(ay - cy) > r_at(ax) + 0.3  # 起点已在轮廓外
    xc = ax + (ex - ax) * t0
    if not (xa + gap < xc < xb - gap):  # 离轴肩角 gap 以上，引线与轮廓分得清
        return False
    for k in range(1, 21):
        t = t0 + (1 - t0) * k / 20
        xx, yy = ax + (ex - ax) * t, ay + (ey - ay) * t
        if abs(yy - cy) < (r_at(xx, gap) + gap if k > 2 else r_at(xx) + 0.3):  # 轴肩角四周 gap 内也不贴
            return False
    return True


def _cross_pen(sv, segs, box=None, skip=lambda q: False, own_text=None) -> int:
    """新加引线 segs 与出图图元 sv 中别的图线的交叉数；box（文字框）压到的别的文字计 3。"""
    if sv is None:
        return 0
    n = 0
    for q in sv.leaders + sv.outlines + sv.thins:
        if skip(q) or any(abs(q[0] - m[0]) < 1e-3 and abs(q[1] - m[1]) < 1e-3 and abs(q[2] - m[2]) < 1e-3
                          and abs(q[3] - m[3]) < 1e-3 for m in segs):
            continue
        n += sum(_segs_cross(m, q) for m in segs)
    if box is not None:
        n += 3 * sum(t != own_text and b[0] < box[2] and box[0] < b[2] and b[1] < box[3] and box[1] < b[3]
                     for t, b in sv.texts)
    return n


RA_ON_DIM_GAP = 3.0  # 尺寸文字末端到 Ra 符号尖端（√ 短边向文字一侧斜出约 2.4 mm）


def ra_on_dim_len(text: str) -> float:
    """标在竖直尺寸线上的 Ra 符号沿线占的长度（文字末端起：间隙 + 长边 + 横线）。"""
    return RA_ON_DIM_GAP + 2 * 4.2 * 0.58 + len(text) * 2.0 + 2


def shaft_open_step(p: ResolvedPart) -> int | None:
    """阶梯轴长度链的开口环（注成参考尺寸）：段长全注再加总长是封闭尺寸链（GB/T 4458.4 不允许）。
    选最不重要的一段：无配合公差、段上无键槽/环槽/螺纹/齿轮/横孔，其中最长的；都不满足时选无公差段中最长的；
    全部有公差时不设开口环（返回 None，由设计者决定）。"""
    n = len(p.shaft_steps)
    if n < 2:
        return None
    tol = p.shaft_tolerances or [None] * n
    busy = {f["step"] for f in p.shaft_features} | {h["step"] for h in p.cross_holes}
    free = [i for i in range(n) if not tol[i] and i not in busy]
    cand = free or [i for i in range(n) if not tol[i]]
    if not cand:
        return None
    return max(cand, key=lambda i: (p.shaft_steps[i][0], -i))


def _label_row_spans(plan: "DrawingPlan", py: float) -> list[tuple[float, float]]:
    """主视图引出标注（倒角/环槽/横孔/中心孔）文字与水平线在尺寸行 py（数字 py..py+4.3）高度占的 x 区间。"""
    out = []
    for o in plan.dims:
        lb = (o.extra or {}).get("label") or {}
        if o.view == "front" and "elbow" in lb and "end" in lb and py + 0.3 < lb["elbow"][1] + 4.0 and lb["elbow"][1] - 0.3 < py + 3.4:
            out.append((min(lb["elbow"][0], lb["end"][0]), max(lb["elbow"][0], lb["end"][0])))
    fv = next((v for v in plan.views if v.type == "front"), None)
    if fv is not None:  # 剖切符号（轮廓上方 3–8 mm 的短粗线，字母在右侧 1.5 mm，见 render_shaft）
        y_top = fv.origin_on_sheet[1] + fv.size_mm[1] / 2
        for zc in getattr(plan, "_sec_z", []):
            if py + 0.3 < y_top + 8.5 and y_top + 2.5 < py + 3.4:
                x = shaft_sx(fv, None, zc)
                out.append((x - 0.6, x + 4.4))
    return out
