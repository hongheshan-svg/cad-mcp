"""图纸空间：视图让位、技术要求与「其余」符号位置、框格引线、尺寸文字点、表格落位。"""
from __future__ import annotations

import dataclasses
import math

from ..ir.resolve import ResolvedPart
from .base import bom_above_h, MARGIN, _tbh, _view_box
from .geometry import _box_hit, text_width


# ---------------- 焊接件图 ----------------
HOLE_TABLE_MIN = 16      # 一个视图孔数达到此值用孔表
HOLE_TABLE_ORD = 14      # 或某方向坐标值个数超过此值
HOLE_TABLE_W = 180.0


def right_column_bottom(plan: "DrawingPlan") -> float:
    """右侧栏（标题栏、技术要求、切割清单、"其余"粗糙度）已占到的高度。"""
    return 5 + _tbh(plan) + 14 + notes_col_h(plan) + 6 + (7 * (len(plan.cut_list) + 1) + 16 if plan.cut_list else 0) + 16


GR_W, GR_H = 48.0, 10.0  # 「其余」表面结构符号的保留区
GR_SYMBOL_X = 36.0  # 符号顶点相对保留区左边的距离（mm）


def _balance_views(plan: "DrawingPlan") -> None:
    moves = _balance_moves(plan)
    # Use part of the available top margin for angled slot callouts between
    # the two rows. Move an entire aligned row, never a single end view.
    count = sum(role == "top" for role, _ in plan.required_slot_notes.values())
    top = next((v for v in plan.views if v.type == "top"), None)
    front = next((v for v in plan.views if v.type == "front"), None)
    reserve = 0.
    if (count and top and front and top.origin_on_sheet[1] < front.origin_on_sheet[1]
            and all(v.type in ("front", "left", "right", "top", "iso") for v in plan.views)
            and all(v.origin_on_sheet[1] < front.origin_on_sheet[1] for v in plan.views if v.type == "iso")):
        gap = _view_box(front)[1] - _view_box(top)[3]
        # Reserve the overall and pitch chains plus one 12 mm lane per note.
        reserve = min(max(0., 38 + count * 12 - gap), max((m for v, m in moves if v is front), default=0.))
    for v, m in moves:
        if reserve > 0 and v.type in ("front", "left", "right"):
            m -= reserve
        v.origin_on_sheet = (v.origin_on_sheet[0], v.origin_on_sheet[1] - m)


def center_views(views, size, col_top: float, frame_left: float) -> None:
    """视图组整体左右居中，投影对齐关系不变；在上下居中之前做。右侧栏（标题栏、技术要求）只挡住
    高度不够的视图。投影视图左右各留 30 mm 尺寸带，轴测图不标尺寸只留 4 mm。"""
    W, H = size
    if W < H or not views:
        return  # 竖放图幅标题栏占满宽度，左右没有富余
    col_x = W - 5 - 180
    boxes = [(_view_box(v), 4 if v.type == "iso" else 30) for v in views]
    spare = min(box[0] for box, _ in boxes) - 30 - max(frame_left, 5)
    # 已经伸进右侧栏上方的视图，选图幅时就验过高度
    room = min((W - 5 if box[1] - pad >= col_top or box[2] + 16 > col_x else col_x) - box[2] - pad for box, pad in boxes)
    dx = round((room - spare) / 2, 1)
    if dx > 2:
        for v in views:
            v.origin_on_sheet = (round(v.origin_on_sheet[0] + dx, 2), v.origin_on_sheet[1])


def _balance_moves(plan: "DrawingPlan") -> list:
    """视图组整体下移，使图纸上下留白均匀（工程师不会把视图全挤在左上角）。
    视图外扩：下/左各 30 mm（总体尺寸、坐标尺寸带），上 12 mm（剖视名称），右 16 mm；
    与右侧标题栏/技术要求栏横向重叠的视图，下沿不得低于该栏顶部。"""
    W, H = plan.sheet_size
    if not plan.views:
        return []
    col_x = W - 5 - 180
    col_top = 5 + _tbh(plan) + 14 + notes_col_h(plan) + 6 + 16 \
        + bom_above_h(plan)  # 同 right_column_bottom（含"其余"粗糙度、明细表）
    proj = [v for v in plan.views if v.type != "iso"]  # 轴测图不标尺寸、不与投影对齐：原位不动
    if not proj:
        return []
    def box(v, dy, pad):
        cx, cy = v.origin_on_sheet
        vw, vh = v.size_mm
        return (cx - vw / 2 - pad, cy - dy - vh / 2 - pad, cx + vw / 2 + pad, cy - dy + vh / 2 + pad)
    isos = [v for v in plan.views if v.type == "iso"]
    top_gap, bot_gap = float("inf"), float("inf")
    for v in proj:
        cx, cy = v.origin_on_sheet
        vw, vh = v.size_mm
        x1, y0, y1 = cx + vw / 2 + 16, cy - vh / 2 - 30, cy + vh / 2 + 12
        top_gap = min(top_gap, H - MARGIN - 2 - y1)
        bot_gap = min(bot_gap, y0 - ((col_top + 4) if x1 > col_x else MARGIN + 2))
    m = (bot_gap - top_gap) / 2
    if bot_gap < 0 < top_gap:  # 压到右侧技术要求栏：视图组整体上移（轴测图同移，上方须有余量）
        up = min(-bot_gap, top_gap, min((H - MARGIN - 2 - box(v, 0, 0)[3] for v in isos), default=1e9))
        return [(v, -round(up, 1)) for v in proj + isos] if up > 0.5 else []
    if m <= 2:
        return []
    m = min(m, bot_gap)


    def iso_room(v):  # 轴测图自身下方可让出的距离（无尺寸，留 4 mm）
        x0_, y0_, x1_, _ = box(v, 0, 0)
        return y0_ - 4 - ((col_top + 4) if x1_ > col_x else MARGIN + 2)

    def moves(m):  # 轴测图：能跟着下移就一起移，否则原位
        return {id(v): (m if iso_room(v) >= m else 0.0) for v in isos}
    while m > 2:
        mv = moves(m)
        if not any(_box_hit(box(v, m, 16), box(w, mv[id(w)], 2)) > 0 for v in proj for w in isos):
            break
        m -= 2  # 下移后压到轴测图：少移一点
    if m <= 2:
        return []
    mv = moves(m)  # 先按未舍入的 m 定轴测图跟不跟着移（舍入后可能刚好超出它下方的余量，被判成不移而相撞）
    m = round(m, 1)
    if any(mv[id(w)] for w in isos):
        m = min(m, math.floor(min(iso_room(w) for w in isos if mv[id(w)]) * 10) / 10)
    return [(v, m if (id(v) not in mv or mv[id(v)]) else 0.0) for v in proj + isos]


def notes_x(plan: "DrawingPlan") -> float:
    """技术要求文字块左边 x（图纸 mm），见 _notes_place。SVG 与 CAD 共用。"""
    return _notes_place(plan)[0]


def notes_low(plan: "DrawingPlan") -> bool:
    """技术要求放在标题栏左方（贴图框底边）而不是标题栏上方。"""
    return _notes_place(plan)[1]


def notes_col_h(plan: "DrawingPlan") -> float:
    """技术要求在标题栏上方占的高度（各行 5 mm）；放到标题栏左方时为 0（上方各栏直接叠在标题栏上）。"""
    return 0.0 if notes_low(plan) else 5.0 * len(plan.notes)


def notes_box(plan: "DrawingPlan") -> tuple[float, float, float, float] | None:
    """技术要求文字块占位（图纸 mm）。"""
    if not plan.notes:
        return None
    x, y = notes_origin(plan)
    return (x - 1, y - 2, x + max(text_width(n, 3.5) for n in plan.notes) + 1, y + 5 * len(plan.notes) + 1)


def _notes_place(plan: "DrawingPlan") -> tuple[float, bool]:
    """缺省与标题栏左边对齐、写在标题栏上方；与视图（含 8 mm 尺寸带）重叠时右移到视图右侧，或放到这些视图左侧；
    都不行时放到标题栏左方、贴图框底边（GB/T 10609.1：技术要求写在标题栏上方或左方；铸件等技术要求行多时常见）。"""
    W, _ = plan.sheet_size
    x0 = W - 5 - 180
    if not plan.notes or plan.cut_list or plan.bom:
        return x0, False
    tw = max(text_width(n, 3.5) for n in plan.notes)
    y_lo, y_hi = 5 + _tbh(plan) + 6 - 1, 5 + _tbh(plan) + 6 + 5 * len(plan.notes) + 4
    boxes = []
    for v in plan.views:
        cx, cy = v.origin_on_sheet
        vw, vh = v.size_mm
        bx = [cx - vw / 2 - 8, cy - vh / 2 - 8, cx + vw / 2 + 8, cy + vh / 2 + 8]
        for d in plan.dims:  # 坐标尺寸数字常伸出 8 mm 尺寸带（右侧"— 60"）：视图占位算到数字外缘
            e_ = d.extra or {}
            if d.view != v.type or d.kind != "ordinate" or "sheet_pos" not in e_:
                continue
            sx, sy = e_["sheet_pos"]
            t_ = text_width(d.text or "", 3.5) + 5
            q = (sx - t_, sy - 2.5, sx + t_, sy + 2.5) if e_.get("orient") == "v" else (sx - 2.5, sy - t_, sx + 2.5, sy + t_)
            bx = [min(bx[0], q[0]), min(bx[1], q[1]), max(bx[2], q[2]), max(bx[3], q[3])]
        boxes.append(tuple(bx))
    left = max(MARGIN + 3, plan.frame_left_mm + 2)
    xb = x0 - 4 - tw
    yb_lo, yb_hi = 5 + 6 - 1, 5 + 6 + 5 * len(plan.notes) + 4
    fits_left = (plan.model_kind == "part" and plan.layout == "standard" and not plan.hole_table
                 and xb >= left and not any(b[0] < xb + tw and xb < b[2] and b[1] < yb_hi and yb_lo < b[3]
                                            for b in boxes))
    if plan.prefer_notes_left and fits_left:
        return xb, True
    hit = [b for b in boxes if b[0] < x0 + tw and x0 < b[2] and b[1] < y_hi and y_lo < b[3]]
    if not hit:
        return x0, False
    x = max(b[2] for b in hit) + 2
    if x + tw <= W - 8:
        return x, False
    xl = min(b[0] for b in hit) - 2 - tw  # 右侧放不下：放到这些视图左侧（标题栏左方），不碰别的视图
    if xl >= left and not any(b[0] < xl + tw and xl < b[2] and b[1] < y_hi and y_lo < b[3] for b in boxes):
        return xl, False
    if fits_left:
        return xb, True
    return x0, False


def notes_origin(plan: "DrawingPlan") -> tuple[float, float]:
    """技术要求文字块左下角（图纸 mm，同 render_svg：标题栏上方，最后一行基线）。"""
    x, low = _notes_place(plan)
    return (x, 5 + 11 if low else 5 + _tbh(plan) + 11)


def gtol_frame_pos(ex: dict | None):
    """几何公差框格的放置点（图纸 mm）：sheet_pos 是引线竖段所在 x 与框格行；框格右端出图框时规划层记 frame_dx，
    框格整体左移（引线不动，仍从框格底边引出）。CAD 端框格位置用它，与预览一致。"""
    ex = ex or {}
    sp = ex.get("sheet_pos")
    if isinstance(sp, (tuple, list)) and len(sp) == 2 and ex.get("frame_dx"):
        return (round(sp[0] - ex["frame_dx"], 2), sp[1])
    return sp


def dim_text_pos(ex: dict | None):
    """尺寸文字的放置点（图纸 mm）：规划层挪过数字（extra["text_x"]，避让/写到界线外）时 x 用 text_x，
    y 仍是尺寸线所在行（竖直尺寸同理用 text_y）；否则就是 sheet_pos。CAD 端 AddDimension2 / Creo 尺寸放置点用它，与预览一致。"""
    ex = ex or {}
    sp = ex.get("sheet_pos")
    if isinstance(sp, (tuple, list)) and len(sp) == 2 and (ex.get("text_x") is not None or ex.get("text_y") is not None):
        return (ex.get("text_x", sp[0]), ex.get("text_y", sp[1]))  # 竖直尺寸：text_y 为数字沿尺寸线的位置
    return sp


def general_roughness_at(plan: "DrawingPlan", ranked: bool = False, free_only: bool = False):
    """"其余"表面结构符号的位置（图纸 mm，左端/基线），SVG 与 CAD 共用。
    默认在技术要求（或右侧栏孔表）上方；与视图（含尺寸带）或孔表重叠时依次改放：同高度靠图框右边 → 默认 x 向上逐格 →
    图纸右上角。ranked=True：返回按估计重叠排序的候选列表（出图检查改放用）。"""
    if plan.general_ra_at is not None and not ranked:
        return plan.general_ra_at
    W, H = plan.sheet_size
    x0 = W - 5 - 180
    hb = plan.hole_table_box
    # SW 打印时孔表表头会高于规划边框，给粗糙度符号和“其余”留出间隙。
    y0 = hb[3] + 10 if hb and hb[0] > W / 2 else (5 + _tbh(plan) + 14 + notes_col_h(plan) + 6
                                                  + (7 * (len(plan.cut_list) + 1) + 16 if plan.cut_list else 0))
    obstacles = []
    for v in plan.views:
        cx, cy = v.origin_on_sheet
        vw, vh = v.size_mm
        # 上方留 12 mm：断面图/剖视图名称（A-A）写在视图上方
        # （断面图名顶在 r + 16.5、放大图名在框顶 + 12.5，同 render_shaft；再留 1.5 mm 不与图名上下贴着）
        top_ = 18 if v.type == "section" else 14 if v.type == "detail" else 12 if v.label else 6
        obstacles.append((cx - vw / 2 - 6, cy - vh / 2 - 6, cx + vw / 2 + 14, cy + vh / 2 + top_))
    if hb:
        obstacles.append(tuple(hb))
    for d in plan.dims:  # 已定图纸坐标的尺寸线/数字（轴类主视图下方的长度尺寸带比视图框外 6 mm 更远）
        ex = d.extra or {}
        lb = ex.get("label") or {}
        if "elbow" in lb and "end" in lb:  # 引出标注（中心孔、环槽、横孔…）：水平线与文字
            xs_ = [lb["elbow"][0], lb["end"][0]] + ([lb["text_at"][0], lb["text_at"][0] + text_width(d.text, 3.5)]
                                                    if "text_at" in lb else [])
            ye_ = lb["elbow"][1]
            obstacles.append((min(xs_) - 1, ye_ - 1, max(xs_) + 1, ye_ + 5))
        pts = [q for q in ex.get("sheet_pts") or [] if isinstance(q, (tuple, list)) and len(q) == 2]
        if len(pts) >= 2:
            xs_, ys_ = [q[0] for q in pts], [q[1] for q in pts]
            obstacles.append((min(xs_) - 1, min(ys_) - 1, max(xs_) + 1, max(ys_) + 1))
        sp = ex.get("sheet_pos")
        if d.view == "section" and ex.get("orient") == "v" and len(pts) >= 2 and d.text \
                and isinstance(sp, (tuple, list)) and len(sp) == 2:
            # 断面图键槽深度等竖向尺寸：数字放不下时向下伸出界线外（render_shaft 的 overflow="down"）
            tw_, ys_ = text_width(d.text, 3.5), [q[1] for q in pts]
            if tw_ > max(ys_) - min(ys_) - 1:
                obstacles.append((sp[0] - 5, min(ys_) - tw_ - 3, sp[0] + 5, min(ys_)))
        if ex.get("orient") == "v" and ex.get("over_at") is not None and len(pts) >= 2 and d.text:
            # 伸出轮廓的竖写直径文字（轴类）：文字从 over_at 起竖向占 tw，直径线延长到文字处
            tw_ = text_width(d.text, 3.5)
            xl_, oa_ = pts[0][0], ex["over_at"]
            ys_ = [q[1] for q in pts] + [oa_, oa_ + tw_]
            obstacles.append((xl_ - 5.5, min(ys_) - 1, xl_ + 5.5, max(ys_) + 1))
        if isinstance(sp, (tuple, list)) and len(sp) == 2 and d.text:
            tw_ = text_width(d.text, 3.5)
            obstacles.append((sp[0] - tw_ / 2 - 1, sp[1] - 1.5, sp[0] + tw_ / 2 + 1, sp[1] + 4.5))
            if d.kind == "linear" and len(pts) >= 2 and ex.get("orient") in ("h", "v"):  # 尺寸线本身（视图外的尺寸带）
                if ex["orient"] == "h":
                    obstacles.append((min(q[0] for q in pts) - 1, sp[1] - 1, max(q[0] for q in pts) + 1, sp[1] + 1))
                else:
                    obstacles.append((sp[0] - 1, min(q[1] for q in pts) - 1, sp[0] + 1, max(q[1] for q in pts) + 1))
            if d.kind == "linear" and d.axis == "z" and d.at is not None:  # 轴向尺寸线：横贯其所在视图
                v_ = next((v for v in plan.views if v.type == d.view), None)
                if v_ is not None:
                    cx_, w_ = v_.origin_on_sheet[0], v_.size_mm[0]
                    obstacles.append((cx_ - w_ / 2 - 2, sp[1] - 3, cx_ + w_ / 2 + 2, sp[1] + 4.5))

    def free(x, y):
        box = (x, y - 2, x + GR_W, y + GR_H)
        return box[3] <= H - 6 and not any(_box_hit(box, o) > 0 for o in obstacles)

    cands = [(x0, y0), (W - 6 - GR_W, y0)] + [(x0, y0 + 4 * k) for k in range(1, 60)] + [(W - 6 - GR_W, H - 6 - GR_H)]
    if plan.sheet == "A4" and W > H:
        cands.insert(0, (W - MARGIN - GR_W, H - MARGIN - GR_H))
    hit = next(((round(x, 2), round(y, 2)) for x, y in cands if free(x, y)), None)
    if free_only:
        return hit
    if hit and not ranked:
        return hit
    # 都不空：再试图纸左侧下部一列，仍不行取与视图/尺寸重叠面积最小的位置
    cands2 = cands + ([(15.0, y0 + 4 * k) for k in range(0, 60)] if plan.ra_left_ok else [])

    def cost(x, y):
        box = (x, y - 2, x + GR_W, y + GR_H)
        return (box[3] > H - 6) * 1e6 + sum(_box_hit(box, o) for o in obstacles)
    if ranked:
        return [(round(x, 2), round(y, 2)) for x, y in sorted(cands2, key=lambda c: cost(*c))]
    x, y = min(cands2, key=lambda c: cost(*c))
    return (round(x, 2), round(y, 2))


def _general_ra_free(plan: "DrawingPlan") -> bool:
    """"其余"粗糙度在右侧栏（标题栏附近）有不碰视图、尺寸带的位置，或本图不注。出图检查改放（_general_ra_retry）
    塞进视图与尺寸线之间的缝里不算：那样离标题栏远、挤在图形里。"""
    if not (plan.title_block or {}).get("surface_finish"):
        return True
    return general_roughness_at(dataclasses.replace(plan, general_ra_at=None), free_only=True) is not None


def _general_ra_room(plan: "DrawingPlan") -> float:
    """标题栏之上要让出的高度：技术要求 + "其余"粗糙度（同 general_roughness_at 的缺省位置）。"""
    return 14 + notes_col_h(plan) + 6 + GR_H + 4


def _general_ra_retry(plan: "DrawingPlan", p: ResolvedPart) -> "DrawingPlan":
    """"其余"粗糙度（其余 √Ra x (√)）压到视图上的标注时：按估计重叠从小到大取候选位置，用预览出图检查，
    取冲突最少的（不比原位置好则不动）。结果写入 plan.general_ra_at，SVG 与 CAD 共用。"""
    if not (plan.title_block or {}).get("surface_finish"):
        return plan
    from ..render_svg import render

    def bad() -> tuple[int, int]:
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return (10 ** 6, 10 ** 6)
        txt = list(out["crossings"]) + [t for pair in out["collisions"] for t in pair]
        return (sum(t in ("(√)", "其余") or t.startswith("其余") for t in txt), len(out["crossings"]) + len(out["collisions"]))
    b0 = bad()
    if b0[0] == 0:
        return plan
    best = (b0, None)
    for c in general_roughness_at(plan, ranked=True)[:16]:
        plan.general_ra_at = c
        b = bad()
        if b < best[0]:
            best = (b, c)
            if b[0] == 0:
                break
    plan.general_ra_at = best[1]
    return plan


def _place_table(plan: "DrawingPlan", w: float, h: float, *, preserve_views: bool = False) -> tuple[float, float, float, float]:
    """表格放置：右侧栏技术要求上方 → 左下空白区；都放不下仍放右侧栏并标记（D018）。"""
    W, H = plan.sheet_size
    def rects(views):
        out = []
        for v in views:
            cx, cy = v.origin_on_sheet
            vw, vh = v.size_mm
            out.append((cx - vw / 2 - 28, cy - vh / 2 - 28, cx + vw / 2 + 16, cy + vh / 2 + 10))  # 含尺寸带
        return out

    yb = right_column_bottom(plan)
    left = max(15.0, plan.frame_left_mm + 3)
    # The A2 template has a 10 mm inner frame. Leave the same 2 mm
    # clearance at the right as at the bottom of the alternate position.
    right = W - MARGIN - 2
    cands = [(right - w, yb, right, yb + h), (left, 12.0, left + w, 12.0 + h)]

    def fits(c, rs):
        return c[3] <= H - 10 and not any(_box_hit(c, r) > 0 for r in rs) and \
            not (c is cands[1] and c[2] > W - 5 - 180 - 4)

    for c in cands:
        if fits(c, rects(plan.views)):
            return c
    main = [v for v in plan.views if v.type != "iso"]
    if not preserve_views and len(main) < len(plan.views):  # 轴测图是辅助视图：让位给孔表
        for c in cands:
            if fits(c, rects(main)):
                plan.views[:] = main
                plan.dims[:] = [d for d in plan.dims if d.view != "iso"]
                return c
    plan.extra_findings.append({"rule": "D018", "severity": "warning",
                                "message": f"孔表（{len(plan.hole_table)} 行）放不下，与视图重叠",
                                "fix": "指定更大图幅（sheet），或减少视图"})
    return cands[0]


def _annot_boxes(plan: "DrawingPlan") -> list[tuple[float, float, float, float]]:
    """主视图等的标注与视图本体占位（图纸坐标，近似）：视图包围框、尺寸线与数字、符号、引出标注的引线/水平线/文字。"""
    out = [b for b in (_view_box(v) for v in plan.views) if b]
    for v in plan.views:  # 局部放大图图名（罗马数字 + 比例）在视图本体上方
        if v.type == "detail" and v.detail is not None and v.size_mm:
            xt = v.origin_on_sheet[0] + v.detail.get("title_dx", 0.0)
            top = v.origin_on_sheet[1] + v.size_mm[1] / 2
            out.append((xt - 7, top, xt + 7, top + 12))
        dt = getattr(v, "detail", None) or {}
        if v.type == "detail" and "label_at" in dt:  # 主视图上的放大图标号：圆、引线、罗马数字
            lx_, ly_ = dt["label_at"]
            out.append((lx_ - 1, ly_ - 1, lx_ + text_width(v.label, 3.5) + 1, ly_ + 4.5))
            if "leader" in dt:
                (a_, b_), (c_, e_) = dt["leader"]
                out.append((min(a_, c_), min(b_, e_), max(a_, c_), max(b_, e_)))
            if "circle" in dt:
                cx_, cy_, r_ = dt["circle"]
                out.append((cx_ - r_, cy_ - r_, cx_ + r_, cy_ + r_))
    for d in plan.dims:
        ex = d.extra or {}
        pts = [tuple(q) for q in ex.get("sheet_pts") or []]
        for k in ("sheet_pos", "sheet_at"):
            if isinstance(ex.get(k), (tuple, list)) and len(ex[k]) == 2:
                pts.append(tuple(ex[k]))
        if pts:
            xs, ys = [q[0] for q in pts], [q[1] for q in pts]
            out.append((min(xs) - 2, min(ys) - 2, max(xs) + 2, max(ys) + 4))
        if d.kind == "gtol" and "sheet_pos" in ex and "cells" in ex:  # 框格
            from ..render_gdt import _widths
            x0 = gtol_frame_pos(ex)[0] - 3.5
            out.append((x0, ex["sheet_pos"][1], x0 + sum(_widths(ex["cells"])), ex["sheet_pos"][1] + 6))
        if d.kind == "roughness" and "sheet_at" in ex:  # Ra 符号（尖端起向右上）
            rx, ry = ex["sheet_at"]
            out.append((rx - 3, ry, rx + 8 + len(d.text) * 2.0, ry + 9))
        lb = ex.get("label") or {}
        if "elbow" in lb and "end" in lb:
            (ex_, ey_), (nx_, _) = lb["elbow"], lb["end"]
            out.append((min(ex_, nx_), ey_ - 0.5, max(ex_, nx_), ey_ + 4.5))
            if "anchor" in lb:
                ax_, ay_ = lb["anchor"]
                out.append((min(ax_, ex_), min(ay_, ey_), max(ax_, ex_), max(ay_, ey_)))
    return out


def _gear_table_place(plan: "DrawingPlan") -> bool:
    """齿轮参数表默认在图框右上角；该处压到视图或标注时，依次改放右侧技术要求栏之上、图框左上角，取第一个不压的。
    斜引线用其包围框近似（宁可多让）。"""
    t = plan.gear_table
    W, H = plan.sheet_size
    w, h = t["size"]
    col_top = right_column_bottom(plan) + 2  # 右侧栏（标题栏、技术要求、"其余"粗糙度）顶部
    cands = [(W - MARGIN - w, H - MARGIN), (W - MARGIN - w, col_top + h + 2), (MARGIN + 3, H - MARGIN)]
    boxes = _annot_boxes(plan)
    for ox, oy in cands:
        if oy > H - MARGIN + 1e-6 or oy - h < col_top - 1e-6 and ox > W / 2:
            continue
        tb = (ox - 1, oy - h - 1, ox + w + 1, oy + 1)
        if not any(_box_hit(tb, b) > 0 for b in boxes):
            t["origin"] = (round(ox, 2), round(oy, 2))
            return True
    plan._xh_bad = True  # 无处可放：A4 时由 plan_shaft_drawing 换 A3 重排
    return False


def _fit_iso_beside_column(plan: "DrawingPlan") -> None:
    """装配图轴测图伸进右侧栏（标题栏 + 技术要求 + 明细表）：轴测图是辅助视图，保持左上角单独缩小比例
    （不为它把整张图缩小），最小到原来的 0.4。"""
    W, _ = plan.sheet_size
    top = 5 + _tbh(plan) + 12 + notes_col_h(plan) + bom_above_h(plan) + 3
    col = (W - 5 - 180 - 3, 0.0, float(W), top)
    for v in list(plan.views):
        if v.type != "iso":
            continue
        cx, cy = v.origin_on_sheet
        w, h = v.size_mm
        x0, y1 = cx - w / 2, cy + h / 2
        for f in (1.0, 0.9, 0.8, 0.7, 0.6, 0.5, 0.4):
            if _box_hit((x0, y1 - h * f, x0 + w * f, y1), col) <= 0:
                if f < 1.0:
                    v.scale = round(v.scale * f, 4)
                    v.size_mm = (round(w * f, 2), round(h * f, 2))
                    v.origin_on_sheet = (round(x0 + w * f / 2, 2), round(y1 - h * f / 2, 2))
                break
        else:  # 缩到 0.4 仍压右侧栏（大装配明细表几乎占满整列）：辅助视图不画
            plan.views.remove(v)
