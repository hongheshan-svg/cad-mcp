"""几何与文字宽度原语：线段/框相交、图纸坐标换算、引线求交、一维排开。"""
from __future__ import annotations

import math
import re

from .base import VIEW_AXES, ViewPlan, vrange


def _leader_enters_box(start, end, box) -> bool:
    """Clip to the open interior of a sheet rectangle. A tangent does not cross it."""
    first, last = 0.0, 1.0
    for axis in (0, 1):
        at = start[axis]
        delta = end[axis] - at
        lo, hi = box[axis], box[axis + 2]
        if max(at, end[axis]) <= lo or min(at, end[axis]) >= hi or hi <= lo:
            return False
        if delta:
            entry, exit_ = sorted(((lo - at) / delta, (hi - at) / delta))
            first, last = max(first, entry), min(last, exit_)
        if first >= last:
            return False
    return True


def _leaders_cross(a, b, c, d) -> bool:
    """两线段（不含端点接触）是否相交。"""
    def orient(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    o1, o2, o3, o4 = orient(a, b, c), orient(a, b, d), orient(c, d, a), orient(c, d, b)
    return o1 * o2 < 0 and o3 * o4 < 0


def _seg_point_dist(p, a, b) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / ((dx * dx + dy * dy) or 1)))
    return math.dist(p, (a[0] + t * dx, a[1] + t * dy))


LABEL_H = 3.0  # 引出标注字高
FACE_AXIS = {"top": "z", "bottom": "z", "front": "y", "back": "y", "left": "x", "right": "x"}
_DEV_RE = re.compile(r"^(.*?)\(([+-]?\d+(?:\.\d+)?)/([+-]?\d+(?:\.\d+)?)\)(.*)$")
DEV_RATIO = 0.7  # 极限偏差字高比尺寸数字小一号（GB/T 4458.5）
DEV_GAP = 0.35  # 代号与偏差之间的间隙（× 字高）：字宽估算偏小时也不贴字


def split_deviation(s: str):
    """'Φ20k6(+0.015/+0.002) 通' → ('Φ20k6', '+0.015', '+0.002', ' 通')；无偏差返回 None。"""
    m = _DEV_RE.match(s)
    return m.groups() if m else None


def _plain_w(s: str, size: float) -> float:
    return sum(size if ord(ch) > 0x2E80 else 0.6 * size for ch in s)


def text_width(s: str, size: float) -> float:
    """文字宽度估算；带极限偏差的按上下叠写计（偏差小一号）。"""
    sp = split_deviation(s)
    if not sp:
        return _plain_w(s, size)
    main, up, lo, tail = sp
    return (_plain_w(main, size) + DEV_GAP * size + max(_plain_w(up, size * DEV_RATIO), _plain_w(lo, size * DEV_RATIO))
            + text_width(tail, size))  # 配合 H7(..)/k6(..)：第二组偏差同样叠写


def _tw(s: str, size: float = LABEL_H) -> float:
    return text_width(s, size)


def _uv_sheet(view: "ViewPlan", bbox, uv: tuple[float, float]) -> tuple[float, float]:
    ha, va = VIEW_AXES[view.type]
    (ulo, uhi), (wlo, whi) = vrange(bbox, ha), vrange(bbox, va)
    cx, cy = view.origin_on_sheet
    return cx + (uv[0] - (ulo + uhi) / 2) * view.scale, cy + (uv[1] - (wlo + whi) / 2) * view.scale


def _box_hit(a, b) -> float:
    if a[2] <= b[0] or a[0] >= b[2] or a[3] <= b[1] or a[1] >= b[3]:
        return 0.0
    ox, oy = min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1])
    return ox * oy if ox > 0 and oy > 0 else 0.0


def _seg_cross(p1, p2, p3, p4) -> bool:
    def o(a, b, c):
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    return o(p1, p2, p3) * o(p1, p2, p4) < 0 and o(p3, p4, p1) * o(p3, p4, p2) < 0


def _seg_box(p1, p2, b) -> bool:
    # Most label candidates are far from most obstacles. Reject disjoint
    # extents before constructing the four edges. Keep strict crossings for
    # contacts, and preserve the edge test for reversed boxes.
    if b[0] <= b[2] and b[1] <= b[3] and (
            (p1[0] < b[0] and p2[0] < b[0]) or (p1[0] > b[2] and p2[0] > b[2])
            or (p1[1] < b[1] and p2[1] < b[1]) or (p1[1] > b[3] and p2[1] > b[3])):
        return False
    corners = [(b[0], b[1]), (b[2], b[1]), (b[2], b[3]), (b[0], b[3])]
    return any(_seg_cross(p1, p2, corners[i], corners[(i + 1) % 4]) for i in range(4))


def _seg_through(p1, p2, b) -> bool:
    """线段穿过框内部。_seg_box 只认与四边的严格相交，45° 引线正好沿对角线过孔心（只碰两个角）时会漏掉。"""
    return (_seg_box(p1, p2, b) or _seg_cross(p1, p2, (b[0], b[1]), (b[2], b[3]))
            or _seg_cross(p1, p2, (b[0], b[3]), (b[2], b[1])))


def ra_reach(nx: float, text: str, hole_r: float | None = None) -> float:
    """侧向表面结构符号的引出长度：向左引出时符号（√ + 向右的 Ra 横线）整体须落在轮廓外，引线加长；
    孔左侧（hole_r = 孔在图上的半径）小孔时 Ra 值文字（底边约在尖端上方 4.6 mm）高出孔顶，不必加长。"""
    if nx >= 0 or hole_r is not None and hole_r < 4.2:
        return 8.0
    return 8.0 + 2 * 4.2 * 0.58 + len(text) * 2.0 + 3


def _ra_box(x, y, nx, ny, text, reach=None):
    """侧向表面结构符号（render_gdt.roughness）的占位框：引出 reach（缺省 ra_reach）后画 √ 与 Ra 值。"""
    r = ra_reach(nx, text) if reach is None else reach
    sx, sy = x + nx * r, y + ny * r + (0 if ny >= 0 else -9)
    return (min(x, sx - 3), min(y, sy - 1), max(x, sx + 7 + len(text) * 2.0), max(y, sy + 9))


def _flip_hole_roughness(plan: "DrawingPlan", vmap, bbox, part, hard=(), feat=()) -> None:
    """孔的表面结构默认在孔左侧；标注排完后选边：不被任何引线穿过、不压已放标注文字的一侧（左侧优先）。"""
    if part is None:
        return
    for d in plan.dims:
        if d.kind != "roughness" or not d.ref.startswith("ra:hole:") or d.at is None or d.view not in vmap:
            continue
        name = d.ref[len("ra:hole:"):]
        h = next((h for h in part.holes if h.name == name), None)
        if h is None or tuple(d.extra.get("normal", ())) != (-1, 0):
            continue
        lbs = [(d2.extra or {})["label"] for d2 in plan.dims if d2.view == d.view and (d2.extra or {}).get("label")]
        v = vmap[d.view]
        rs = h.max_dia / 2 * v.scale

        def bad(at_, nx):
            x, y = _uv_sheet(v, bbox, at_)
            rb = _ra_box(x, y, nx, 0, d.text, ra_reach(nx, d.text, rs))
            n = sum(1 for lb in lbs if _seg_box(lb["anchor"], lb["elbow"], rb))
            n += sum(1 for lb in lbs if _box_hit(rb, (min(lb["elbow"][0], lb["end"][0]), lb["elbow"][1] - 1,
                                                       max(lb["elbow"][0], lb["end"][0]), lb["elbow"][1] + LABEL_H)) > 0)
            n += sum(1 for hb in hard if _box_hit(rb, hb) > 0)  # 总体尺寸带、其他文字
            n += sum(1 for fb in feat if _box_hit(rb, fb) > 0)  # 别的孔、型腔（符号不压图形）
            return n
        at2 = (d.at[0] + h.max_dia, d.at[1])
        if bad(d.at, -1) and bad(at2, 1) < bad(d.at, -1):
            d.at, d.extra = at2, {**d.extra, "normal": (1, 0)}
        d.extra = {**d.extra, "reach": ra_reach(d.extra["normal"][0], d.text, rs)}


def leader_segments(pts, arrow_len: float = 3.0, half_w: float = 0.5) -> list:
    """引线折线 + 实心箭头（首点）的线段（图纸坐标）：箭头用尖端到底边的 5 条细线填满，
    供没有箭头接口的原生端（SW 视图草图线、Creo 草绘线）照画。"""
    import math
    (ax, ay), (bx, by) = pts[0], pts[1]
    L = math.hypot(bx - ax, by - ay) or 1.0
    ux, uy = (bx - ax) / L, (by - ay) / L
    segs = [[tuple(pts[k]), tuple(pts[k + 1])] for k in range(len(pts) - 1)]
    cx, cy = ax + ux * arrow_len, ay + uy * arrow_len
    for k in range(5):
        t = -half_w + 2 * half_w * k / 4
        segs.append([(round(ax, 2), round(ay, 2)), (round(cx - uy * t, 2), round(cy + ux * t, 2))])
    return segs


def _seg_cross(p1, p2, q1, q2) -> bool:
    def o(a, b, c):
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    return o(p1, p2, q1) * o(p1, p2, q2) < 0 and o(q1, q2, p1) * o(q1, q2, p2) < 0


def dim_line_overlaps(plan: "DrawingPlan", tol: float = 0.5) -> list[tuple[str, str]]:
    """同一视图里两条线性尺寸的尺寸线共线且区间重叠（首尾相接的链式尺寸不算）：看起来连成一条，读不出各自范围。
    文字冲突检测查不出（线压线不算穿字）。用规划层 sheet_pts / sheet_pos（orient h/v）。"""
    rows = []
    for d in plan.dims:
        e = d.extra or {}
        o = e.get("orient")
        if d.kind != "linear" or o not in ("h", "v") or "sheet_pts" not in e or "sheet_pos" not in e:
            continue
        k = 0 if o == "h" else 1  # 沿线方向的坐标分量
        a, b = sorted(q[k] for q in e["sheet_pts"])
        rows.append((d.view, o, round(e["sheet_pos"][1 - k], 1), a, b, d.ref))
    return [(x[5], y[5]) for i, x in enumerate(rows) for y in rows[i + 1:]
            if x[:3] == y[:3] and x[3] < y[4] - tol and y[3] < x[4] - tol]


def view_overlaps(plan: "DrawingPlan", pad: float = 1.0) -> list[tuple[str, str]]:
    """视图本体（包围框）两两重叠的列表：排布回归用（文字冲突检测查不到视图叠在一起）。"""
    bx = []
    for v in plan.views:
        cx, cy = v.origin_on_sheet
        w, h = v.size_mm
        bx.append((f"{v.type}:{v.label or v.target}", (cx - w / 2 + pad, cy - h / 2 + pad, cx + w / 2 - pad, cy + h / 2 - pad)))
    W, H = plan.sheet_size
    out = [(n, "frame") for n, b in bx if b[0] < plan.frame_left_mm or b[1] < 5 or b[2] > W - 5 or b[3] > H - 5]
    return out + [(a, b) for i, (a, ba) in enumerate(bx) for b, bb in bx[i + 1:] if _box_hit(ba, bb) > 0]


def spread_1d(xs: list[float], gap: float) -> list[float]:
    """一维摊开：保持顺序，相邻间距 ≥ gap，每串挤在一起的整体以原位置均值为中心。"""
    n = len(xs)
    if n == 0:
        return []
    order = sorted(range(n), key=lambda i: xs[i])
    groups: list[list[int]] = []
    for i in order:
        groups.append([i])
        while len(groups) > 1:  # 与前一串重叠则合并
            g0, g1 = groups[-2], groups[-1]
            c0 = sum(xs[j] for j in g0) / len(g0)
            c1 = sum(xs[j] for j in g1) / len(g1)
            end0 = c0 + gap * (len(g0) - 1) / 2
            start1 = c1 - gap * (len(g1) - 1) / 2
            if start1 - end0 >= gap - 1e-9:
                break
            groups[-2:] = [g0 + g1]
    out = [0.0] * n
    for g in groups:
        c = sum(xs[j] for j in g) / len(g)
        for k, j in enumerate(g):
            out[j] = c + gap * (k - (len(g) - 1) / 2)
    return out


ORD_H = 3.5  # 坐标尺寸数字字高，与其他尺寸和 CAD 图框的国标字高一致
ORD_GAP = 4.5  # 相邻坐标数字的最小间距：字高 + 1 mm


def ordinate_layout(plan: "DrawingPlan", view: ViewPlan, bbox) -> dict[int, float]:
    """坐标尺寸数字沿边线的位置（图纸坐标：横向标注为 x，纵向为 y）：按要素位置摊开，相邻 ≥ ORD_GAP，
    摊开后的数字用折线引线接到要素位置。返回 id(Dim) → 数字位置；预览与 CAD 共用。"""
    if view.type not in VIEW_AXES:
        return {}
    ha, va = VIEW_AXES[view.type]
    out: dict[int, float] = {}
    for axis, k in ((ha, 0), (va, 1)):
        ds = [d for d in plan.dims if d.view == view.type and d.kind == "ordinate" and d.at is not None and d.axis == axis]
        # ord_nudge：出图检查后让开别的符号引线（基准三角形等）的偏移，摊开前加上，邻居仍保持间距
        xs = [_uv_sheet(view, bbox, d.at)[k] + (d.extra or {}).get("ord_nudge", 0.0) for d in ds]
        for d, x in zip(ds, spread_1d(xs, ORD_GAP)):
            out[id(d)] = x
    return out
