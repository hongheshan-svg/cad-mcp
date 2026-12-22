"""轴类直径线、内孔线与形位公差框格的相互排布（互相递归，含排布缓存与开关）。"""
from __future__ import annotations

import math
from datetime import date

from ..ir.drawing import DrawingSpec
from ..ir.resolve import ResolvedPart
from .base import Dim, DrawingPlan, MARGIN
from .geometry import text_width
from .shaft_common import (
    bore_radius_at, bore_steps, circlip_crowded, cross_hole_zone, detail_geom, DIA_AXIS_GAP, _dia_text,
    dia_text_center, _flank_ra_w, GTOL_ROW, GTOL_ROW_GAP, _lay_x0, _part_memo, shaft_breaks, _shaft_dia_label,
    shaft_step_up_z, shaft_sx, shaft_text_room, unbreak_z,)
from .sheet_space import dim_text_pos, notes_origin


_TAB_RESERVE = True


def _shaft_has_table(p: ResolvedPart) -> bool:
    """右上角有参数表（齿轮轴、外花键、内花键）。"""
    return bool(p.gear or any(f["kind"] == "spline" for f in p.shaft_features) or any(b.get("spl") for b in p.shaft_bores))


def plan_shaft_drawing(spec: DrawingSpec, p: ResolvedPart, today: date | None = None) -> DrawingPlan:
    """见 _plan_shaft_drawing。框格排布用了"框格朝左伸"（shaft_gtol_layout 只在硬冲突时启用，看不到图纸上伸出的直径线等）
    而出图检查不干净：关掉朝左伸重排一次，取问题少的（严格变好才换）。"""
    global _GTOL_FLIP, _TAB_RESERVE
    from .shaft_plan import _plan_shaft_drawing
    plan = _plan_shaft_drawing(spec, p, today)
    if _shaft_has_table(p):
        # 参数表按 1:1 在主视图右侧预留 92 mm 列宽（保守）：表其实在右上角，视图不伸到那里就不必让。
        # 不预留重排一次：比例更大、参数表放得下且出图检查不变差才换
        _TAB_RESERVE = False
        try:
            p_ = _plan_shaft_drawing(spec, p, today)
        finally:
            _TAB_RESERVE = True
        if p_.scale > plan.scale and not getattr(p_, "_xh_bad", False):
            from ..render_svg import render as _r

            def bad0(pl):
                try:
                    _, o = _r(pl, p)
                except Exception:  # noqa: BLE001
                    return 10 ** 6
                return len(o["crossings"]) + len(o["collisions"]) + len(o.get("frame_clashes") or []) \
                    + len(o.get("outside") or [])
            if bad0(p_) <= bad0(plan):
                plan = p_
    if not any((d.extra or {}).get("lay_dx") for d in plan.dims if d.kind == "gtol"):
        return plan
    from ..render_svg import render

    def bad(pl):
        try:
            _, o = render(pl, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6
        return len(o["crossings"]) + len(o["collisions"]) + len(o.get("frame_clashes") or []) + len(o.get("outside") or [])
    b0 = bad(plan)
    if b0 == 0:
        return plan
    _GTOL_FLIP = False
    try:
        p2 = _plan_shaft_drawing(spec, p, today)
    finally:
        _GTOL_FLIP = True
    return p2 if bad(p2) < b0 else plan


def _bore_anchor(p: ResolvedPart, k: int, kind: str, sc: float):
    """套类内孔的精度符号锚点（主视图全剖）：
    基准 —— 三角形贴在下孔壁、与孔径尺寸线对齐（表示以孔轴线为基准），引线穿出剖面，方框在零件下方；
    框格 —— 引线指向上孔壁（render_shaft 统一放到框格行）；
    粗糙度 —— 孔够大时立在下孔壁上（孔内空白），避开竖直尺寸线；否则从下孔壁向下引出。"""
    b = p.shaft_bores[k]
    rb = b["d"] / 2
    zd = bore_dia_place(p, k, sc)
    z0, z1 = b["z0"], b["z1"]

    def r_out(z):
        return next((d / 2 for i, (L, d) in enumerate(p.shaft_steps) if p.step_z(i)[0] - 1e-9 <= z <= p.step_z(i)[1] + 1e-9), rb)
    if kind == "datum":
        return "front", (zd, -rb), (0, -1), {"reach": (r_out(zd) - rb) * sc + 7}
    if kind == "gtol":
        # 框格引线避开孔径尺寸线及其左侧竖写文字（孔小、文字伸出时还接着转 90° 的 Ra 符号，再向左约 9 mm）；
        # 框格从引线左 3.5 mm 向右展开：引线在孔径线右侧 ≥ 5 mm，或在左侧让出整个框格宽 + 10 mm
        def ok_(zg):
            return (zg - zd) * sc >= 5 or (zd - zg) * sc >= 40
        fr_ = next((t for t in (0.3, 0.7, 0.15, 0.85, 0.5) if ok_(z0 + t * (z1 - z0))), None)
        if fr_ is None:
            zg = z0 + 0.3 * (z1 - z0)
            if abs(zg - zd) * sc < 3:
                zg = z0 + 0.7 * (z1 - z0)
        else:
            zg = z0 + fr_ * (z1 - z0)
        return "front", (zg, rb), (0, 1)
    vlines = [shaft_dia_z(p, j, sc) for j in range(len(p.shaft_steps))] + \
             [bore_dia_place(p, i, sc) for i in range(len(p.shaft_bores))] + bore_steps(p)
    if b["d"] * sc >= 14:
        cands = [z0 + (z1 - z0) * t / 20 for t in range(1, 20)]
        best = min(cands, key=lambda z: (sum(z - 3.5 / sc <= x <= z + 22 / sc for x in vlines), abs(z - (z0 + z1) / 2)))
        if not any(best - 3.5 / sc <= x <= best + 22 / sc for x in vlines):  # √ 左笔画伸出约 2.4 mm
            return "front", (best, -rb), (0, 1)
    if bore_dia_leader(p, k, sc, _dia_text(b["d"], b["tol"], True)):
        # 孔是基准、孔径改引出标注：Ra 接在引出折线上、孔径文字之后（用户确认），由 _shaft_dia_leader 定位
        return "front", (zd, rb), (0, 1), {"on_leader": f"bore{k}_dia"}
    if bore_dia_overflow(p, k, sc, _dia_text(b["d"], b["tol"], True)) == "up":
        # 孔小、孔径文字伸出到外轮廓上方：Ra 标在孔径尺寸线上（GB/T 131），符号转 90° 接在尺寸文字之后，
        # 图纸位置由 _shaft_ra_on_dim 在孔径文字定位后确定
        return "front", (zd, rb), (0, 1), {"on_dim": f"bore{k}_dia"}
    # 向下引出（零件下方、链式尺寸行之前）：避开孔径尺寸线上的基准符号、外圆直径线、轴肩线（链式尺寸界线）
    shoulders = [p.step_z(j)[1] for j in range(len(p.shaft_steps) - 1)] + [0.0, p.bbox.zmax - p.bbox.zmin]  # 含两端面
    obs = vlines + shoulders + [zd - 4 / sc, zd + 4 / sc]
    nums = []  # 下方链式长度数字（各段中点）
    for j in range(len(p.shaft_steps)):
        a_, b_ = p.step_z(j)
        hw = (text_width(f"({b_ - a_:g})", 3.5) / 2 + 1) / sc
        nums.append(((a_ + b_) / 2 - hw, (a_ + b_) / 2 + hw))
    cands = [z0 + (z1 - z0) * t / 20 for t in range(1, 20)]
    zr = min(cands, key=lambda z: (sum(z - 3.5 / sc <= x <= z + 22 / sc for x in obs)
                                   + sum(a_ < z + 22 / sc and z - 3.5 / sc < b_ for a_, b_ in nums),
                                   abs(z - (z0 + z1) / 2)))
    return "front", (zr, -rb), (0, -1), {"reach": (r_out(zr) - rb) * sc + 6}


def shaft_dia_axis_break(p: ResolvedPart, j: int, sc: float, text: str | None = None) -> bool:
    text = text if text is not None else _shaft_dia_label(p, j)
    return _part_memo(p, "axis_break", (j, sc, text), lambda: _shaft_dia_axis_break(p, j, sc, text))


def _shaft_dia_axis_break(p: ResolvedPart, j: int, sc: float, text: str) -> bool:
    """第 j 段直径文字在轴线一侧写不下、但居中放得进整段直径，且原本要向上伸出轮廓（上方是框格/Ra 行）：
    文字居中写在轮廓内，轴线（点画线）在文字处断开（用户确认的写法）。只用于实心段（无孔、非螺纹/齿轮段）。"""
    text = text if text is not None else _shaft_dia_label(p, j)
    z0, z1 = p.step_z(j)
    d = p.shaft_steps[j][1]
    rbs = {round(bore_radius_at(p, z0 + (z1 - z0) * t / 20), 6) for t in range(1, 20)}
    if len(rbs) > 1:  # 孔只占该段一部分：不断开
        return False
    half = rbs.pop() or d / 2  # 空心段：文字在孔的空白里，以孔为界
    if any(f["step"] == j and f["kind"] in ("thread", "gear", "spline") for f in p.shaft_features):
        return False
    tw = text_width(text, 3.5)
    if tw > 2 * half * sc - 3 or _shaft_dia_choice(p, j, sc, centered=True)[2] < 0.2:
        return False
    if tw <= half * sc - 2:  # 轴线上方写得下：只有上方位置都被挡（如局部放大图圆）时才居中
        return shaft_dia_blocked(p, j, sc)
    R = max(dd for _, dd in p.shaft_steps) / 2
    has_datum = any(x["target"] == f"step:{j}" for x in p.datums)
    return not (tw + 3 <= (R - d / 2) * sc + 15 - 1.5 and not has_datum)  # 往下伸得开（shaft_dia_overflow 的 down）则不断开


def shaft_dia_text_ym(p: ResolvedPart, j: int, sc: float, cy: float, text: str) -> float:
    """第 j 段直径文字在轮廓内时的中心 y（图纸）：一般在轴线上方；轴线断开的段居中。"""
    tw = text_width(text, 3.5)
    return cy if shaft_dia_axis_break(p, j, sc, text) else dia_text_center(cy, tw)


def shaft_axis_gaps(p: ResolvedPart, front: "ViewPlan") -> list[tuple[float, float]]:
    """轴类主视图轴线（点画线）的断开区间（图纸 x）：居中写的直径文字处。"""
    out = [(shaft_sx(front, None, start), shaft_sx(front, None, end)) for start, end in front.breaks]
    for j in range(len(p.shaft_steps)):
        if shaft_dia_axis_break(p, j, front.scale):
            x0, _, x1, _ = shaft_dia_text_box(p, j, front, _shaft_dia_label(p, j))
            out.append((round(x0 - 0.8, 2), round(x1 + 0.8, 2)))
    return sorted(out)


def shaft_axis_segments(p: ResolvedPart, front: "ViewPlan") -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """轴线按文字间隙断开。放大视图的伸出量限为纸面 3 mm，避免越过图框。"""
    Ltot = p.bbox.zmax - p.bbox.zmin
    y = front.origin_on_sheet[1]
    extension = 3.0/max(1.0, front.scale)
    xa, xe = shaft_sx(front, Ltot, -extension), shaft_sx(front, Ltot, Ltot + extension)
    segs = []
    for g0, g1 in shaft_axis_gaps(p, front) + [(xe, None)]:
        if g0 > xa:
            segs.append(((round(xa, 2), round(y, 2)), (round(g0, 2), round(y, 2))))
        xa = max(xa, g1) if g1 is not None else xa
    return segs


def continuous_shaft_axis_layout(plan: DrawingPlan, part: ResolvedPart) -> tuple[dict[str, float], float] | None:
    """Fit labels that would mask a continuous axis can instead sit above the outline."""
    view = plan.views[0]
    top = view.origin_on_sheet[1] + view.size_mm[1] / 2
    ceiling = plan.sheet_size[1] - MARGIN
    label_y = {}
    shift = 0.0
    for dim in plan.dims:
        if dim.kind != "diameter" or not dim.ref.startswith("step"):
            continue
        index = int(dim.ref[4:].split("_")[0])
        if not shaft_dia_axis_break(part, index, view.scale, dim.text):
            continue
        if not (dim.extra or {}).get("fit"):
            return None
        half_text = text_width(dim.text, 3.5) / 2
        label_y[dim.ref] = top + 3 + half_text
        shift = max(shift, label_y[dim.ref] + half_text - ceiling)
    if not label_y:
        return {}, 0.0
    bottom = min(view.origin_on_sheet[1] - view.size_mm[1] / 2,
                 *(position[1] for dim in plan.dims if (position := dim_text_pos(dim.extra)) is not None))
    notes_top = notes_origin(plan)[1] + 5 * len(plan.notes)
    if shift and bottom - shift < notes_top + 5:
        return None
    return label_y, shift


def bore_dia_place(p: ResolvedPart, k: int, sc: float, with_outer: bool = True) -> float:
    """第 k 个内孔直径尺寸线的轴向位置：文字不压内台阶线、离外径尺寸线 ≥ 5 mm（图纸）、离孔口/孔底 ≥ 3 mm，尽量居中。
    with_outer=False：不看外圆直径线（几何公差框格排布用的粗位置，外圆直径线位置又依赖框格排布）。"""
    b = p.shaft_bores[k]
    outer = [shaft_dia_z(p, j, sc) for j in range(len(p.shaft_steps))] if with_outer else []
    # 外圆直径文字写在线右侧时占 [线, 线 + 4.7]（文字在左侧的由下面"线左侧"检查覆盖）
    outer_r = [shaft_dia_place(p, j, sc) for j in range(len(p.shaft_steps))] if with_outer else []
    outer_r = [z_ for z_, sd_ in outer_r if sd_ == "right"]
    others = [bore_dia_place(p, i, sc, with_outer) for i in range(k)]
    z0, z1 = b["z0"], b["z1"]
    cands = [z0 + (z1 - z0) * t / 40 for t in range(2, 39)]

    steps_ = bore_steps(p)
    intervals = [z0, *(z for z in steps_ if z0 < z < z1), z1]
    exposed = [(start, end) for start, end in zip(intervals, intervals[1:])
               if math.isclose(bore_radius_at(p, (start + end) / 2), b["d"] / 2, abs_tol=1e-8)]
    if exposed != [(z0, z1)] and exposed:
        cands = [start + (end - start) * t / 40 for start, end in exposed for t in range(2, 39)]

    shoulders = [p.step_z(j)[1] for j in range(len(p.shaft_steps) - 1)]  # 外圆轴肩线（链式尺寸界线从这里引出）
    fspans = []  # 孔里写不下、文字伸出外轮廓时：尺寸线尽量不从几何公差框格（及其上方 Ra）的横向范围穿过
    if with_outer and p.geotols and text_width(_dia_text(b["d"], b["tol"], True), 3.5) > b["d"] / 2 * sc - 2:
        from ..render_gdt import _widths
        lay = shaft_gtol_layout(p, sc)
        for g in p.geotols:
            zl = lay.get(f"{g['type']}@{g['target']}")
            if zl is not None:
                w_ = sum(_widths([g["symbol"], g["zone"], *g["datums"]])) / sc
                fspans.append((_lay_x0(zl[0], sc) - 0.5 / sc, _lay_x0(zl[0], sc) + w_ + 4.5 / sc))

    # 外轴肩线只画到孔壁、不进孔内：孔上无基准符号时尺寸线离它 1 mm 即可（有基准符号时 3 mm）
    has_datum_ = any(x["target"] == f"bore:{k}" for x in p.datums)
    sh_gap = 3.0 if has_datum_ else 1.0
    tw_b = text_width(_dia_text(b["d"], b["tol"], True), 3.5)
    # 孔上有基准符号（方框挂在轴下方、对齐孔径线）：避开键槽剖切位置（轴下方的剖切粗短线 + 字母，约 5 mm 宽）
    cuts_ = [(f["z0"] + f["z1"]) / 2 for f in p.shaft_features if f["kind"] == "keyway"] if has_datum_ else []
    # 孔里写不下、文字伸出外轮廓：延长的孔径线与左侧竖写文字不穿键槽剖切符号（轮廓外短粗线 + 右侧字母，约 [m-0.6, m+4]）
    cut_out = [shaft_cut_z(p, f, sc) for f in p.shaft_features if f["kind"] == "keyway"] \
        if with_outer and tw_b > b["d"] / 2 * sc - 2 else []

    sh_out = shoulders if tw_b > b["d"] / 2 * sc - 2 else []
    # 孔是基准、孔径写不下（改引出标注，_shaft_dia_leader）：从孔径线向右上 45°/60° 的斜引线要从所在外圆轴段顶面穿出，
    # 并在框格行的高度从框格（连其上 Ra）旁边过去；短轴段正上方就是本段框格时引线躲不开，孔径线挪到别的轴段下
    lead_fr = []
    if with_outer and p.geotols and any(x["target"] == f"bore:{k}" for x in p.datums) and tw_b > b["d"] / 2 * sc - 2:
        from ..render_gdt import _widths
        lay_ = shaft_gtol_layout(p, sc)
        R_ = max(dd for _, dd in p.shaft_steps) / 2
        for g in p.geotols:
            zl = lay_.get(f"{g['type']}@{g['target']}")
            if zl is not None:
                w_ = sum(_widths([g["symbol"], g["zone"], *g["datums"]])) / sc
                y0_ = R_ + (GTOL_ROW + GTOL_ROW_GAP * zl[1]) / sc
                lead_fr.append((_lay_x0(zl[0], sc) - 1.0 / sc, _lay_x0(zl[0], sc) + w_ + 1.0 / sc, y0_, y0_ + 14.0 / sc))

    def lead_ok(z):
        if not lead_fr:
            return True
        j_ = next((j for j in range(len(p.shaft_steps)) if p.step_z(j)[0] - 1e-9 <= z <= p.step_z(j)[1] + 1e-9), 0)
        r_o, e_ = p.shaft_steps[j_][1] / 2, p.step_z(j_)[1]
        ya_ = b["d"] / 2 - 2.0 / sc
        for k_ in (1.0, 0.577):
            if z + (r_o - ya_) * k_ > e_:  # 斜引线在本段顶面之前就撞上右侧轴肩
                continue
            if all(not (a_ < z + (y1 - ya_) * k_ and z + (y0 - ya_) * k_ < b_) for a_, b_, y0, y1 in lead_fr):
                return True
        return False

    lead_ = bool(lead_fr)  # 引出标注：文字在折线上，线左侧不竖写文字

    def key(z):
        clear = min([abs(z - c) * sc for c in outer + others] or [1e9])
        if lead_:  # 只要线本身离别的直径线、内台阶线 ≥ 2 mm
            text_ok = all(abs(z - x) * sc >= 2.0 for x in steps_ + outer + others + outer_r)
        else:
            text_ok = all(not (z - 4.7 / sc <= x <= z + 0.3 / sc) for x in steps_ + outer + others)  # 文字竖写在线左侧
            text_ok = text_ok and all(not (zo - 0.3 / sc < z and z - 4.7 / sc < zo + 4.9 / sc) for zo in outer_r)
        text_ok = text_ok and all(abs(z - x) * sc >= sh_gap for x in shoulders)  # 线（及内孔基准符号）不与轴肩线重合
        want = 7.0 if (z1 - z0) * sc >= 16 else 4.0  # 短孔（沉孔）只求不压线
        free_ = not any(a_ < z < b_ for a_, b_ in fspans)
        # 横孔（孔圆；引线由引出标注排布另避）：线与左侧竖写文字都不压孔圆
        xh_ok = all(not (h["z"] - h["hole"] / 2 - 1.0 / sc < z + 0.3 / sc and z - 4.7 / sc < h["z"] + h["hole"] / 2 + 0.8 / sc)
                    for h in p.cross_holes)
        # 正对视向的横孔：标注引线从孔圆向右上 45° 引出，穿过轴线上方 [1, 1 + 文字长] 的高度带
        xh_ok = xh_ok and all(not (h["z"] + (DIA_AXIS_GAP - 0.5) / sc < z + 0.3 / sc and z - 4.7 / sc < h["z"] + (DIA_AXIS_GAP + tw_b + 0.5) / sc)
                              for h in p.cross_holes if h["dir"] == "view")
        cut_ok = all(not (m - (5.0 if lead_ else 9.0) / sc < z < m + 9.0 / sc)  # 方框半宽 3.3 + 剖切符号（左 0.6、右 4）+ 间隙
                     for m in cuts_)  # （引出标注时只按字母在右算左边距；原样保留其余情形）
        cut_ok = cut_ok and all(not (m - 1.0 / sc < z < m + 9.0 / sc) for m in cut_out)
        # 文字伸出外轮廓：轴下方链式尺寸的界线从轴肩引出，竖写文字（线左侧）尽量不压它（次于避开剖切符号）
        sh_ok = all(not (z - 4.7 / sc <= x <= z + 0.3 / sc) for x in sh_out)
        return (text_ok, cut_ok, lead_ok(z), sh_ok, clear >= min(4.0, want), xh_ok, min(clear, want), free_, min(z - z0, z1 - z) * sc >= 3,
                -abs(z - (z0 + z1) / 2))  # 离外径线 ≥ 4 mm 即可时先避横孔
    return max(cands, key=key)


def bore_dia_leader(p: ResolvedPart, k: int, sc: float, text: str) -> bool:
    """内孔是基准要素（基准方框挂在孔径线延长线上、轴下方）且孔径文字孔里写不下：孔径改引出标注（用户确认）——
    孔径线只画在孔内（两端箭头），文字经斜引线横写在空处折线上，由 _shaft_dia_leader 排布。"""
    return text_width(text, 3.5) > p.shaft_bores[k]["d"] / 2 * sc - 2 \
        and any(x["target"] == f"bore:{k}" for x in p.datums)


def bore_dia_overflow(p: ResolvedPart, k: int, sc: float, text: str) -> str | None:
    """内孔直径文字放不进孔时伸出到外轮廓之外（down 优先，下方是链式尺寸行之前的空白）。
    孔是基准要素时不伸出（基准方框挂在孔径线延长线上），改引出标注，见 bore_dia_leader。"""
    b = p.shaft_bores[k]
    tw = text_width(text, 3.5)
    if tw <= b["d"] / 2 * sc - 2:  # 孔里轴线上方写得下
        return None
    if bore_dia_leader(p, k, sc, text):  # 孔是基准要素：孔径改引出标注（_shaft_dia_leader），不伸出轮廓
        return None
    z = bore_dia_place(p, k, sc)
    R = max(dd for _, dd in p.shaft_steps) / 2
    d_out = next(d for (L, d), (z0, z1) in zip(p.shaft_steps, (p.step_z(i) for i in range(len(p.shaft_steps))))
                 if z0 - 1e-9 <= z <= z1 + 1e-9)
    return "down" if tw + 3 <= (R - d_out / 2) * sc + 15 - 1.5 else "up"


def _flank_ext_cands(p: ResolvedPart, f: dict, text: str, sc: float) -> list:
    """齿面 Ra 在分度线延长线上（齿段两端外）的可用位置：[(尖端 z, 延长线起点 z, 侧 0=右/1=左, 外移档)]。"""
    w = _flank_ra_w(text)

    def clear(za, zb):
        for j, (_, dj) in enumerate(p.shaft_steps):
            a_, b_ = p.step_z(j)
            if a_ < zb and za < b_ and dj / 2 * sc > f["pd"] / 2 * sc - 1.5:
                return False
        return True
    start_busy = p.shaft_chamfer or any(h["end"] == "start" for h in p.center_holes) \
        or any(h["side"] == "start" for h in p.end_holes)
    zr = f["z1"] + 3 / sc
    zl = f["z0"] - (w + 2) / sc
    Ltot = p.bbox.zmax - p.bbox.zmin
    cands = []
    for k in range(8):  # 沿延长线再往外挪（每次 2 mm 图纸）
        zr_, zl_ = zr + 2 * k / sc, zl - 2 * k / sc
        if clear(f["z1"] + 1e-6, zr_ + w / sc) and zr_ + w / sc <= Ltot + 30 / sc:
            cands.append((zr_, f["z1"], 0, k))
        if clear(zl_ - 2.6 / sc, f["z0"] - 1e-6) and zl_ - 2.6 / sc >= -30 / sc and not (zl_ - 2.6 / sc < 0 and start_busy):
            cands.append((zl_, f["z0"], 1, k))
    return cands


def flank_inside_reserve(p: ResolvedPart, i: int, sc: float) -> tuple[float, float] | None:
    """第 i 段是齿轮段且两端外的延长线都不通时，齿面 Ra 要标在齿段内分度线上（靠左）：返回给它留出的轴向范围，
    本段直径尺寸线不放进来（见 _shaft_dia_choice）；段太短留不出时 None。"""
    f = next((g for g in p.shaft_features if g["kind"] == "gear" and g["step"] == i), None)
    if f is None or p.gear is None:
        return None
    text = f"Ra {p.gear['flank_ra']:g}"
    if _flank_ext_cands(p, f, text, sc):
        return None
    a = f["z0"]
    b = f["z0"] + 0.15 * (f["z1"] - f["z0"]) + (_flank_ra_w(text) + 2.5) / sc
    return (a, b) if f["z1"] - b >= 6 / sc else None


def gear_flank_ra_z(p: ResolvedPart, f: dict, text: str, sc: float) -> tuple[float, float]:
    """齿面粗糙度（GB/T 4459.2：注在分度线延长线上）的符号尖端 z 与延长线起点（齿段端面 z）。
    符号立在分度线之上（高约 8.4 mm、文字向右约 len·2 + 7 mm）。候选：齿段右端外（尖端离端面 3 mm）、
    左端外（整个符号在齿段左侧）；符号覆盖范围内的轴段须比分度圆细 1.5 mm 以上（延长线与轮廓分得清），
    伸到轴左端外时左端不能有引出标注；可用的取上方竖线（尺寸界线、伸出的直径线、框格引线）穿得少的，平局取右。都不行仍放右端。"""
    w = _flank_ra_w(text)
    zr = f["z1"] + 3 / sc
    Ltot = p.bbox.zmax - p.bbox.zmin
    cands = _flank_ext_cands(p, f, text, sc)
    cands = [(*c, 0.0) for c in cands]
    if not cands:  # 两侧都被更粗的轴段挡住：右侧（含沿延长线外移）延长线贴着轮廓，分不清，加罚分
        cands = [(zr + 2 * k / sc, f["z1"], 0, k, 1.5) for k in range(16) if zr + (2 * k + w) / sc <= Ltot + 30 / sc] \
            or [(zr, f["z1"], 0, 0, 1.5)]
    # 齿段内：符号尖端直接落在分度线上（不画延长线），两腿穿过齿顶线。符号覆盖到的相邻轴段不能高出分度线（轴肩线会穿过文字）；
    # 不压本段直径尺寸线（及其竖写文字）。延长线位置压到东西或两侧都不通时才用（罚 0.5）
    i = f["step"]
    zdia = shaft_dia_z(p, i, sc)
    for t in (0.15, 0.3, 0.45, 0.6, 0.7, 0.8):
        zt = f["z0"] + t * (f["z1"] - f["z0"])
        if zt - 3 / sc < f["z0"] or not all(
                dj / 2 * sc <= f["pd"] / 2 * sc + 0.5 for j, (_, dj) in enumerate(p.shaft_steps)
                if j != i and p.step_z(j)[0] < zt + w / sc and zt - 3 / sc < p.step_z(j)[1]):
            continue
        if zt - 6 / sc <= zdia <= zt + w / sc:
            continue
        cands.append((zt, zt, 2, int(t * 10), 0.5))
    obs = shaft_top_obstacles(p, sc)
    kws = [g for g in p.shaft_features if g["kind"] == "keyway"]  # 剖切符号（短粗线 + 右侧字母）：可在键槽平直段内让开

    def cost(c):
        zone = _flank_zone(c[0], c[1], w, sc)
        n_ = sum(c[0] - 3 / sc <= o <= c[0] + (w + (1.5 if c[2] == 2 else 0.0)) / sc for o in obs)
        if c[2] == 2 and n_:  # 齿段内的符号紧贴轮廓，竖线必穿文字：只在完全不压时用
            n_ += 5
        szone = _flank_zone(c[0], c[0], w, sc)
        return (n_ + sum(_cut_z_clear(g, None, sc, [zone]) is None for g in kws)  # 粗短线碰延长线
                + 3 * sum(_cut_z_clear(g, None, sc, [szone]) is None for g in kws) + c[4])  # 字母压符号
    best = min(cands, key=lambda c: (cost(c), c[3], c[2]))
    return best[0], best[1]


def _flank_zone(zt: float, zend: float, w: float, sc: float) -> tuple[float, float]:
    """齿面 Ra（延长线 + 符号）占的轴向范围：剖切符号（线 + 右侧字母）不进这里。"""
    return min(zend, zt - 3 / sc) - 4 / sc, max(zend, zt + w / sc) + 1 / sc


def gear_flank_ra_zone(p: ResolvedPart, f: dict, sc: float, symbol_only: bool = False) -> tuple[float, float]:
    """齿面 Ra 占的轴向范围（剖切符号要让开）；symbol_only：只算符号本身（不含延长线）。"""
    text = f"Ra {p.gear['flank_ra']:g}"
    zt, zend = gear_flank_ra_z(p, f, text, sc)
    return _flank_zone(zt, zt if symbol_only else zend, _flank_ra_w(text), sc)


def _gear_flank_ext_sheet(plan: "DrawingPlan") -> None:
    """齿面 Ra 的分度线延长线（图纸坐标，细点画线）：从齿段端面到符号尖端，写入 extra["ext_pts"]，预览/SW/Creo 共用。"""
    fv = next((v for v in plan.views if v.type == "front"), None)
    if fv is None:
        return
    for d in plan.dims:
        ex = d.extra or {}
        if d.kind == "roughness" and d.ref.startswith("ra:flank:") and "ext_z" in ex and "sheet_at" in ex:
            xe = shaft_sx(fv, None, ex["ext_z"])
            tx, ty = ex["sheet_at"]
            d.extra = {**ex, "ext_pts": [(round(xe, 2), ty), (round(tx + (1.0 if tx > xe else -1.0), 2), ty)]}


def shaft_cut_z(p: ResolvedPart, f: dict, sc: float) -> float:
    """轴键槽移出断面的剖切位置（模型 z）：一般在键槽中点；剖切符号（短粗线 + 右侧字母）会碰到该段基准方框
    （三角形与直径尺寸线对齐挂在轮廓下方）或齿面 Ra 符号（分度线延长线上）时，在键槽平直段内挪到最近的不碰处（断面形状不变）。"""
    zc = (f["z0"] + f["z1"]) / 2
    zd = shaft_dia_z(p, f["step"], sc) if any(x["target"] == f"step:{f['step']}" for x in p.datums) else None
    zones = [gear_flank_ra_zone(p, g, sc) for g in p.shaft_features if g["kind"] == "gear"]
    # 主视图上会有竖直尺寸界线的位置（轴肩、键槽两端、内孔口/孔底）：粗短线与右侧字母不压
    vl = [p.step_z(j)[k] for j in range(len(p.shaft_steps)) for k in (0, 1)] \
        + [g[k] for g in p.shaft_features if g["kind"] == "keyway" for k in ("z0", "z1")] \
        + [b[k] for b in p.shaft_bores for k in ("z0", "z1")]
    zones = zones + [(x - 4.1 / sc, x + 0.8 / sc) for x in vl]
    if not any(a < zc < b for a, b in zones) and zd is None:
        return zc
    z = _cut_z_clear(f, zd, sc, zones)
    if z is None and zones:  # 整段（符号 + 延长线）让不开：至少让开符号本身
        z = _cut_z_clear(f, zd, sc, [gear_flank_ra_zone(p, g, sc, True) for g in p.shaft_features if g["kind"] == "gear"])
    if z is None and zd is not None:  # 两样都让不开：先让基准
        z = _cut_z_clear(f, zd, sc)
    return zc if z is None else z


def _cut_z_clear(f: dict, zd: float | None, sc: float, zones=()) -> float | None:
    """键槽平直段内离中点最近、剖切符号不碰 zd 处基准方框、不进 zones（齿面 Ra 符号范围）的剖切位置；没有则 None。"""
    zc = (f["z0"] + f["z1"]) / 2

    def ok(z):  # 方框 ±3.3，字母在线右 1.5–3.6；字母不压键槽右端的尺寸界线（槽长尺寸）
        return (zd is None or z <= zd - 7.6 / sc or z >= zd + 4.2 / sc) and not any(a < z < b for a, b in zones) \
            and (z + 4.1 / sc <= f["z1"] or z - 0.8 / sc >= f["z1"])
    if ok(zc):
        return zc
    a, b = f["z0"] + f["width"] / 2 + 1.0, f["z1"] - f["width"] / 2 - 1.0
    cands = [a + k * (b - a) / 40 for k in range(41)] if b > a else []
    good = [z for z in cands if ok(z)]
    return min(good, key=lambda z: abs(z - zc)) if good else None


def shaft_datum_frac(p: ResolvedPart, i: int, sc: float) -> float:
    """轴段 i 下方基准符号在段内的位置比例：基准是轴线（轴承位公共轴线 A-B），三角形与该段直径尺寸线对齐
    （GB/T 1182 中心要素：基准符号在尺寸线的延长线上），即直径尺寸线所在位置。"""
    z0, z1 = p.step_z(i)
    return (shaft_dia_z(p, i, sc) - z0) / (z1 - z0)


def _bore_spline_callout(p: ResolvedPart, b: dict, ex: float, ey: float, sc: float, D: float) -> "Dim":
    """内花键标记（⊓N×dH7×DH10×BH9）：端视图右下 45° 方向找最近的键顶（小径圆弧中点）作箭头，折线向右写。"""
    sp = b["spl"]
    N, rb = sp["N"], sp["d"] / 2
    want = -math.pi / 4  # 图纸坐标 y 向上：右下
    ang = min((math.pi / N + 2 * math.pi * k / N for k in range(N)),
              key=lambda a: abs(math.atan2(math.sin(a - want), math.cos(a - want))))
    anchor = (ex + rb * sc * math.cos(ang), ey + rb * sc * math.sin(ang))
    rr = D / 2 * sc + 6
    elbow = (ex + rr * 0.7071, ey - rr * 0.7071)
    text = "⊓" + sp["code"]
    tw = text_width(text, 3.5)
    return Dim("left", "callout", None, sp["d"], text, f"{sp['name']}_mark", None, {"label": {
        "anchor": (round(anchor[0], 2), round(anchor[1], 2)), "elbow": (round(elbow[0], 2), round(elbow[1], 2)),
        "end": (round(elbow[0] + tw + 1, 2), round(elbow[1], 2)),
        "text_at": (round(elbow[0] + 0.5, 2), round(elbow[1] + 0.8, 2)), "on_edge": True, "dir": 1}})


def shaft_dia_overflow(p: ResolvedPart, j: int, sc: float, text: str) -> str | None:
    return _part_memo(p, "dia_overflow", (j, sc, text), lambda: _shaft_dia_overflow(p, j, sc, text))


def _shaft_dia_overflow(p: ResolvedPart, j: int, sc: float, text: str) -> str | None:
    """轴段直径文字长于尺寸线时伸出轮廓的方向：下方（到链式长度尺寸行之间）放得下、且该段下方没有基准符号 → down，
    否则 up（上方是粗糙度、几何公差的位置，尽量留给它们）。不溢出返回 None。与 render_shaft._vdim 一致。"""
    d = p.shaft_steps[j][1]
    tw = text_width(text, 3.5)
    if tw <= shaft_text_room(p, shaft_dia_z(p, j, sc), d) * sc - 2 and not shaft_dia_blocked(p, j, sc):
        return None
    if shaft_dia_axis_break(p, j, sc, text):
        return None
    R = max(dd for _, dd in p.shaft_steps) / 2
    room = (R - d / 2) * sc + 15 - 1.5  # 轮廓下沿到链式尺寸线（y_bot − 15）；该行文字在段中点，不在直径尺寸线处
    # 该段有基准：三角形与直径尺寸线对齐挂在下端，文字不能往下伸
    has_datum = any(x["target"] == f"step:{j}" for x in p.datums)
    if tw + 3 <= room and not has_datum:
        return "down"
    z = shaft_dia_z(p, j, sc)
    under_sec = any(f["kind"] == "keyway" and abs(z - (f["z0"] + f["z1"]) / 2) < f["d"] / 2 + 8 / sc
                    for f in p.shaft_features)  # 下方是键槽移出断面图：移到尺寸行之下会压断面
    if p.geotols and not has_datum and not under_sec:  # 上方是几何公差框格行（轮廓上约 22 mm）：长文字放不进，往下伸（_shaft_dia_lift 移到尺寸行之下）
        from ..render_gdt import _widths
        for g in p.geotols:
            key = f"{g['type']}@{g['target']}"
            zl = shaft_gtol_layout(p, sc).get(key)
            if zl is None:
                continue
            w = sum(_widths([g["symbol"], g["zone"], *g["datums"]])) / sc
            if _lay_x0(zl[0], sc) - 5 / sc <= z <= _lay_x0(zl[0], sc) + w + 1 / sc:
                return "down"
    return "up"


def shaft_top_obstacles(p: ResolvedPart, sc: float) -> list[float]:
    """轴类主视图轮廓上方的竖线位置（模型 z）：向上伸出的直径文字、键槽/环槽/螺纹尺寸界线、几何公差框格引线。
    上方的粗糙度符号（文字向右约 21 mm）要避开它们。"""
    Ltot = p.bbox.zmax - p.bbox.zmin
    zs = []
    for j in range(len(p.shaft_steps)):
        if shaft_dia_overflow(p, j, sc, _shaft_dia_label(p, j)) == "up":
            z_, side_ = shaft_dia_place(p, j, sc)[:2]
            zs.append(z_)
            # 竖写文字在线左/右约 4.8 mm：文字另一侧的边缘也是障碍（Ra 的 √ 短脚向左约 2.5 mm）
            zs.append(z_ + (4.8 if side_ == "right" else -4.8) / sc)
    for f in p.shaft_features:
        if f["kind"] == "gear":
            continue
        zs += [f["z0"], f["z1"], p.step_z(f["step"])[0]]
        if f["kind"] == "keyway" and f["step"] == len(p.shaft_steps) - 1:
            zs.append(Ltot)
    for b in p.shaft_bores:  # 盲孔深度尺寸（孔口端面 → 孔底）的尺寸界线
        if not b["through"]:
            zs += [b["z0"], b["z1"]]
    for k, b in enumerate(p.shaft_bores):  # 孔里写不下、向上伸出轮廓的内孔直径文字（竖写在线左侧约 4.8 mm）
        if not (b.get("kw") or b.get("spl")) and bore_dia_overflow(p, k, sc, _dia_text(b["d"], b["tol"], True)) == "up":
            zb_ = bore_dia_place(p, k, sc)
            zs += [zb_, zb_ - 4.8 / sc]
    for h in p.cross_holes:  # 横孔定位尺寸的两条尺寸界线（轴端段从轴端面量，其余从轴段起点）；标注引线 45° 斜出轮廓
        last = h["step"] == len(p.shaft_steps) - 1 and len(p.shaft_steps) > 1
        zs += [h["z"], Ltot if last else p.step_z(h["step"])[0]]
        r_ = p.shaft_steps[h["step"]][1] / 2
        zs += [h["z"] + r_ + k / sc for k in (0.0, 3.0, 6.0, 9.0)]  # 引线在轮廓上方 0–9 mm（Ra 符号高度）内的位置
    fr = shaft_gtol_fracs(p, sc)
    for g in p.geotols:
        if g["target"].startswith("step:"):
            z0, z1 = p.step_z(int(g["target"][5:]))
            zs.append(z0 + fr.get(f"{g['type']}@{g['target']}", 0.3) * (z1 - z0))
        elif g["target"].startswith("shoulder:"):
            sg = shoulder_gtol_geom(p, int(g["target"][9:]), sc)
            zs += [sg["z_leader"]]
    zs += shaft_step_up_z(p, sc)
    return zs


def shaft_gtol_frac(p: ResolvedPart, i: int, sc: float) -> float:
    """轴段 i 上第一个几何公差框格引线的位置（比例）。"""
    fr = shaft_gtol_fracs(p, sc)
    return next((fr[k] for k in fr if k.endswith(f"@step:{i}")), 0.3)


def shoulder_gtol_geom(p: ResolvedPart, i: int, sc: float) -> dict[str, float]:
    """轴肩 i（第 i、i+1 段之间）端面的几何公差引线：在小端一侧、端面中部高度（零件外的空白处）水平引向端面，
    箭头沿轴向；竖段（z_leader，由 shaft_gtol_layout 选）上到框格行。from = +1 箭头自左向右（小端在左）。"""
    z = p.step_z(i)[1]
    da, db = p.shaft_steps[i][1], p.shaft_steps[i + 1][1]
    sgn = 1 if da < db else -1
    lay = shaft_gtol_layout(p, sc)
    key = next((k for k in lay if k.endswith(f"@shoulder:{i}")), None)
    zl = lay[key][0] if key else z - sgn * 6 / sc
    rs, rl = min(da, db) / 2, max(da, db) / 2
    big = i + 1 if da < db else i
    gaps = [(rs, rl)]  # 端面上被法兰孔（剖视中上半剖到孔）断开的部分不可作箭头落点
    for fh in getattr(p, "flange_holes", None) or []:
        if fh["step"] == big:
            ha, hb = fh["pcd"] / 2 - fh["d"] / 2, fh["pcd"] / 2 + fh["d"] / 2
            gaps = [seg for a, b in gaps for seg in ((a, min(b, ha)), (max(a, hb), b)) if seg[1] - seg[0] > 1e-6]
    a, b = max(gaps, key=lambda t: t[1] - t[0]) if gaps else (rs, rl)
    return {"z": z, "r_small": rs, "r_large": rl, "from": sgn, "z_leader": zl,
            "small": i if da < db else i + 1, "r_at": (a + b) / 2}


_LAYOUT_CACHE: dict = {}
_GTOL_FLIP = True  # shaft_gtol_layout 是否允许框格朝左伸（plan_shaft_drawing 出图检查不干净时关掉重排）


class _Z(float):
    """shaft_gtol_layout 的引线 z（模型 mm）；sh > 0：框格朝左伸，相对引线在框格左端的常规位置左移 sh（模型 mm）。"""
    def __new__(cls, v: float, sh: float = 0.0):
        o = super().__new__(cls, v)
        o.sh = sh
        return o


def shaft_gtol_layout(p: ResolvedPart, sc: float) -> dict[str, tuple[float, int]]:
    """见 _shaft_gtol_layout。框格默认朝右伸（引线在框格左端）；最优排布仍有引线穿框格/框格重叠（代价 ≥ 100）时，
    再允许轴段框格朝左伸（引线接在框格右端），消掉这类硬冲突（代价降 100 以上）才用——朝左伸的框格在图纸上
    还要让开伸出的直径线（_shaft_gtol_frame_dx 检查，排布这里看不到），不为一点小代价就换方向。"""
    key = (id(p), round(sc, 6), len(p.geotols), _GTOL_FLIP)
    if key in _LAYOUT_CACHE and _LAYOUT_CACHE[key][0] is p:
        return _LAYOUT_CACHE[key][1]
    res, cost = _shaft_gtol_layout(p, sc, False)
    cost0 = cost  # 不朝左伸时的代价：shaft_gtol_crowded 按它判断要不要放大画（朝左伸只消冲突，不改比例选择）
    if cost >= 100 and _GTOL_FLIP:
        res2, cost2 = _shaft_gtol_layout(p, sc, True)
        if cost2 < cost - 100:
            res, cost = res2, cost2
    _LAYOUT_CACHE[key] = (p, res, cost0)
    return res


def _shaft_gtol_layout(p: ResolvedPart, sc: float, flip: bool) -> tuple[dict[str, tuple[float, int]], float]:
    """轴类主视图上方几何公差框格的联合排布：每个框格 → (引线 z, 行号 0–2)。
    轴段框格引线在段内取位；轴肩端面框格的引线在小端一侧离端面 5–30 mm 内取位（水平引到端面）。
    代价：同一行框格重叠、竖引线穿过下面行的框格或齿面 Ra 文字（重罚），竖引线相贴、穿过轴肩水平引线、
    靠近尺寸界线/上方尺寸文字（轻罚），行越高越差；带 Ra 的轴段在框格上方一行预留 Ra 的位置。
    贪心按两种顺序（轴肩先 / 从左到右）各排一次，取总代价小的。"""
    from ..render_gdt import _widths
    flank = [(f["z1"] - 3 / sc, f["z1"] + 19 / sc) for f in p.shaft_features if f["kind"] == "gear"]
    lines = []
    texts = []  # 上方尺寸文字（键槽/环槽长度、定位）的中点与半宽（模型 mm）
    Ltot = p.bbox.zmax - p.bbox.zmin
    for f in p.shaft_features:
        if f["kind"] != "gear":
            lines += [f["z0"], f["z1"]]
            texts.append(((f["z0"] + f["z1"]) / 2, (text_width(f"{f['z1'] - f['z0']:g}", 3.5) / 2 + 1.5) / sc))
            sz0 = p.step_z(f["step"])[0]
            a_, b_ = (f["z1"], Ltot) if f["kind"] == "keyway" and f["step"] == len(p.shaft_steps) - 1 else (sz0, f["z0"])
            if b_ - a_ > 1e-6:
                texts.append(((a_ + b_) / 2, (text_width(f"{b_ - a_:g}", 3.5) / 2 + 1.5) / sc))
    for h in p.cross_holes:  # 横孔定位尺寸的界线与文字
        lines.append(h["z"])
        sz0 = p.step_z(h["step"])[0]
        texts.append(((sz0 + h["z"]) / 2, (text_width(f"{h['z'] - sz0:g}", 3.5) / 2 + 1.5) / sc))
    shoulder_faces = [p.step_z(int(g["target"][9:]))[1] for g in p.geotols if g["target"].startswith("shoulder:")]
    ra_steps = {r["target"] for r in p.roughness}  # 这些段的框格上方可能还要标 Ra（占上一行）

    def cands(g):
        k, _, ref = g["target"].partition(":")
        i = int(ref)
        if k == "step":
            z0, z1 = p.step_z(i)
            return [(z0 + t * (z1 - z0), abs(t - 0.3)) for t in (0.3, 0.5, 0.7, 0.15, 0.85)]
        z = p.step_z(i)[1]
        da, db = p.shaft_steps[i][1], p.shaft_steps[i + 1][1]
        sgn = 1 if da < db else -1
        Ls = p.shaft_steps[i if da < db else i + 1][0]
        # 水平折线在端面中部高度（(da+db)/4）：小端一侧更远的轴段只要都在它下方（直径更小），引线可继续向外取位
        r_el, j_ = (da + db) / 4, (i - 1 if da < db else i + 2)
        while 0 <= j_ < len(p.shaft_steps) and p.shaft_steps[j_][1] / 2 < r_el - 1.0:
            Ls += p.shaft_steps[j_][0]
            j_ += -1 if da < db else 1
        out_ = [(z - sgn * k / sc, k / 30) for k in (5, 8, 12, 16, 20, 25, 30) if k / sc <= Ls - 2 / sc]
        return out_ or [(z - sgn * min(5 / sc, Ls / 2), 0.0)]

    gs_all = [g for g in p.geotols if g["target"].startswith(("step:", "shoulder:"))]
    ROWS_ = (0, 1, 2, 3) if len(gs_all) > 6 else (0, 1, 2)  # 框格多（两处轴承位 + 多个配合段）时放开第四行
    info = []
    for g in gs_all:
        w = sum(_widths([g["symbol"], g["zone"], *g["datums"]]))
        sh = g["target"].startswith("shoulder:")
        cs_ = cands(g)
        if flip and not sh:  # 轴段框格也可朝左伸（引线接在框格右端，GB/T 1182 引线可从框格任一端引出）：轻罚，排得开时仍朝右
            cs_ = cs_ + [(_Z(z, (w - 7.0) / sc), pref + 1.5) for z, pref in cs_]
        info.append({"key": f"{g['type']}@{g['target']}", "w": w / sc, "ra": g["target"] in ra_steps,
                     "zf": p.step_z(int(g["target"][9:]))[1] if sh else None, "cands": cs_})

    bore_up = []  # 伸出外轮廓上方的孔径尺寸线（左侧竖写文字，可能还接着转 90° 的 Ra）：引线与框格都让开
    for k_, b_ in enumerate(p.shaft_bores):
        tw_ = text_width(_dia_text(b_["d"], b_["tol"], True), 3.5)
        if not (b_.get("kw") or b_.get("spl")) and tw_ > b_["d"] / 2 * sc - 2:  # 孔里写不下（伸出方向按上方处理，宁可多让）
            bore_up.append(bore_dia_place(p, k_, sc, with_outer=False))

    short_mid = []  # 短轴段（带公差、直径文字长于段内可放位置）中部：直径线与竖写文字多半在这里
    for j_, (L_, d_) in enumerate(p.shaft_steps):
        if p.shaft_tolerances and p.shaft_tolerances[j_] and L_ * sc < 25:
            a_, b_ = p.step_z(j_)
            short_mid.append(((a_ + b_) / 2 - 6 / sc, (a_ + b_) / 2 + 2 / sc))

    def solo(it, z, row, pref):  # 与其它框格无关的代价
        c = 4 * row + pref
        c += sum(30 for zb in bore_up if zb - 10 / sc < z < zb + 5 / sc)
        c += sum(6 for a_, b_ in short_mid if a_ < z < b_)
        c += sum(20 for fa, fb in flank if fa <= z <= fb)
        c += sum(3 for x in lines + shoulder_faces if abs(x - z) < 2.5 / sc)
        c += sum(3 for m, hw in texts if abs(m - z) < hw)
        return c

    def pair(i1, s1, i2, s2):  # 两个框格之间的代价（对称）
        (z1, r1), (z2, r2) = s1, s2
        c = 0.0
        h1, h2 = getattr(z1, "sh", 0.0), getattr(z2, "sh", 0.0)  # 朝左伸的框格整体左移 sh（框格上方的 Ra 随之左移）
        a1, b1 = z1 - h1 - 3.5 / sc, z1 - h1 + i1["w"] - 3.5 / sc
        a2, b2 = z2 - h2 - 3.5 / sc, z2 - h2 + i2["w"] - 3.5 / sc
        if r1 == r2 and a1 < b2 + 1 / sc and a2 < b1 + 1 / sc:
            c += 300  # 框格互相重叠：比占 Ra 预留位（Ra 不一定标到框格上方）更不可接受
        for (ia, za, ra_, aa, ba), (ib, zb, rb_, ab, bb) in (((i1, z1, r1, a1, b1), (i2, z2, r2, a2, b2)),
                                                             ((i2, z2, r2, a2, b2), (i1, z1, r1, a1, b1))):
            zr = za - getattr(za, "sh", 0.0)
            if ia["ra"] and rb_ == ra_ + 1 and zr - 1.5 / sc < bb and ab < zr + 25 / sc:
                c += 100  # 框格压在别人的 Ra 预留位
            if rb_ < ra_ and ab - 0.5 / sc <= za <= bb + 0.5 / sc:
                c += 150  # a 的竖引线穿过下面行 b 的框格（压字，出图检查判错）：比占 Ra 预留位（Ra 可另找位置）更不可接受
            if ib["zf"] is not None and min(zb, ib["zf"]) - 1 / sc <= za <= max(zb, ib["zf"]) + 1 / sc:
                c += 8    # a 的竖引线穿过 b 的轴肩水平引线
        if abs(z1 - z2) < 4 / sc:
            c += 8
        return c

    def total(st):
        t = sum(solo(info[k], *st[k][:2], st[k][2]) for k in range(len(info)))
        return t + sum(pair(info[i], st[i][:2], info[j], st[j][:2]) for i in range(len(info)) for j in range(i))

    def improve(st):
        for _ in range(4):
            changed = False
            for k, it in enumerate(info):
                best = None
                for z, pref in it["cands"]:
                    for row in ROWS_:
                        c = solo(it, z, row, pref) + sum(pair(it, (z, row), info[j], st[j][:2])
                                                         for j in range(len(info)) if j != k)
                        if best is None or c < best[0] - 1e-9:
                            best = (c, (z, row, pref))
                if best[1] != st[k]:
                    cur = solo(it, *st[k][:2], st[k][2]) + sum(pair(it, st[k][:2], info[j], st[j][:2])
                                                               for j in range(len(info)) if j != k)
                    if best[0] < cur - 1e-9:
                        st[k] = best[1]
                        changed = True
            n = len(info)  # 成对联合移动（两个框格交换行/位置，单个移动跳不出来）
            for i in range(n):
                for j in range(i):
                    # 增量：只有 i、j 两项（各自的 solo + 与其余框格的 pair）和 i–j 之间的 pair 随之变化
                    def part(k, s_, other):
                        return solo(info[k], s_[0], s_[1], s_[2]) + sum(
                            pair(info[k], s_[:2], info[m], st[m][:2]) for m in range(n) if m != k and m != other)
                    ci = [((zi, ri, pi), part(i, (zi, ri, pi), j)) for zi, pi in info[i]["cands"] for ri in ROWS_]
                    cj = [((zj, rj, pj), part(j, (zj, rj, pj), i)) for zj, pj in info[j]["cands"] for rj in ROWS_]
                    base_c = part(i, st[i], j) + part(j, st[j], i) + pair(info[i], st[i][:2], info[j], st[j][:2])
                    best = None
                    for si, vi in ci:
                        for sj, vj in cj:
                            c = vi + vj + pair(info[i], si[:2], info[j], sj[:2])
                            if best is None or c < best[0] - 1e-9:
                                best = (c, si, sj)
                    if best[0] < base_c - 1e-9:
                        st[i], st[j] = best[1], best[2]
                        changed = True
            if not changed:
                break
        return st

    def run(order):
        st: dict[int, tuple] = {}
        for k in order:
            it = info[k]
            best = None
            for z, pref in it["cands"]:
                for row in ROWS_:
                    c = solo(it, z, row, pref) + sum(pair(it, (z, row), info[j], st[j][:2]) for j in st)
                    if best is None or c < best[0]:
                        best = (c, (z, row, pref))
            st[k] = best[1]
        st = improve(st)
        return total(st), st

    def zkey(k):
        g = gs_all[k]
        kind, _, ref = g["target"].partition(":")
        return p.step_z(int(ref))[0] if kind == "step" else p.step_z(int(ref))[1]
    idx = list(range(len(info)))
    orders = [sorted(idx, key=lambda k: (info[k]["zf"] is None, zkey(k))), sorted(idx, key=zkey),
              sorted(idx, key=lambda k: (info[k]["zf"] is not None, zkey(k)))]
    cost, st = min((run(o) for o in orders), key=lambda t: t[0]) if info else (0, {})
    if 1 < len(info) <= 7 and cost >= 20:  # 框格不多而贪心仍有穿框/压 Ra 预留位：分支定界求最优（可用第四行）
        opts = [sorted(((solo(it, z, r, pf), (z, r, pf)) for z, pf in it["cands"] for r in (0, 1, 2, 3)),
                       key=lambda t: t[0]) for it in info]
        best_ = [cost, dict(st)]
        cur: dict[int, tuple] = {}
        rem = [0.0] * (len(info) + 1)  # 后面各项 solo 的最小值之和（pair 代价非负：可采纳的下界，只多剪枝、不改最优）
        for k_ in range(len(info) - 1, -1, -1):
            rem[k_] = rem[k_ + 1] + opts[k_][0][0]
        budget = [200000]  # 节点数上限（防极端情况变慢）

        def dfs(k, acc):
            if budget[0] <= 0:
                return
            if k == len(info):
                if acc < best_[0] - 1e-9:
                    best_[0], best_[1] = acc, dict(cur)
                return
            for c0, o in opts[k]:
                budget[0] -= 1
                if acc + c0 + rem[k + 1] >= best_[0] - 1e-9:
                    break  # 按 solo 升序：后面的只会更大
                c = acc + c0 + sum(pair(info[k], o[:2], info[j], cur[j][:2]) for j in cur)
                if c + rem[k + 1] < best_[0] - 1e-9:
                    cur[k] = o
                    dfs(k + 1, c)
                    del cur[k]
        dfs(0, 0.0)
        cost, st = best_
    return {info[k]["key"]: (st[k][0], st[k][1]) for k in st}, cost


def shaft_gtol_crowded(p: ResolvedPart, sc: float) -> bool:
    """框格排不开（最优排布仍有重叠、竖引线穿框格或占 Ra 预留位）：短轴上应放大画。"""
    if not p.geotols:
        return False
    shaft_gtol_layout(p, sc)
    key = (id(p), round(sc, 6), len(p.geotols), _GTOL_FLIP)
    return _LAYOUT_CACHE.get(key, (None, None, 0.0))[2] >= 20


def shaft_short_seat_crowded(p: ResolvedPart, sc: float) -> bool:
    """带几何公差的轴段在图上短于 15 mm、且直径文字（极限偏差写全）伸出轮廓：直径线、左侧竖写文字（约 4.8 mm）、
    框格竖引线（再要 2 mm 间距）与相邻轴肩框格引线挤在一段里分不清 → 短轴上应放大画。"""
    for g in p.geotols:
        if not g["target"].startswith("step:"):
            continue
        i = int(g["target"][5:])
        if p.shaft_steps[i][0] * sc < 15 and shaft_dia_overflow(p, i, sc, _shaft_dia_label(p, i)):
            return True
    return False


def shaft_gtol_fracs(p: ResolvedPart, sc: float) -> dict[str, float]:
    """轴段框格引线在段内的比例（由 shaft_gtol_layout 换算；轴肩框格不在其中）。"""
    out = {}
    for k, (z, _) in shaft_gtol_layout(p, sc).items():
        if "@step:" in k:
            z0, z1 = p.step_z(int(k.split("@step:")[1]))
            out[k] = (z - z0) / (z1 - z0)
    return out


def shaft_bottom_obstacles(p: ResolvedPart, sc: float) -> list[float]:
    """轴类主视图轮廓下方的占位（模型 z）：基准符号、键槽剖切符号、向下伸出的直径文字。"""
    zs = [shaft_dia_z(p, j, sc) for j in range(len(p.shaft_steps))
          if shaft_dia_overflow(p, j, sc, _shaft_dia_label(p, j)) == "down"]
    zs += [shaft_cut_z(p, f, sc) for f in p.shaft_features if f["kind"] == "keyway"]
    for k, b in enumerate(p.shaft_bores):  # 向下伸出外轮廓的内孔直径文字（竖写在线左侧约 4.8 mm）
        if not (b.get("kw") or b.get("spl")) and bore_dia_overflow(p, k, sc, _dia_text(b["d"], b["tol"], True)) == "down":
            zb_ = bore_dia_place(p, k, sc)
            zs += [zb_, zb_ - 4.8 / sc]
    z = 0.0
    zs.append(z)
    for L, _ in p.shaft_steps:  # 各段分界：链式长度尺寸的尺寸界线向下引出
        z += L
        zs.append(z)
    for x in p.datums:
        if x["target"].startswith("step:"):
            z0, z1 = p.step_z(int(x["target"][5:]))
            zs.append(shaft_dia_z(p, int(x["target"][5:]), sc))  # 基准与直径尺寸线对齐
    return zs


def shaft_dia_text_box(p: ResolvedPart, i: int, front: "ViewPlan", text: str,
                       over_at: float | None = None) -> tuple[float, float, float, float]:
    """第 i 段直径竖写文字在图纸上的占位框（与 render_shaft._vdim 一致：文字在尺寸线左/右侧，放不下时伸出轮廓）。"""
    sc = front.scale
    z, side = shaft_dia_place(p, i, sc)
    x = shaft_sx(front, None, z)
    d = p.shaft_steps[i][1]
    cy = front.origin_on_sheet[1]
    ya, yb = cy - d / 2 * sc, cy + d / 2 * sc
    tw = text_width(text, 3.5)
    room = 0.0 if shaft_dia_blocked(p, i, sc) else shaft_text_room(p, z, d) * sc
    ym = dia_text_center((ya + yb) / 2, tw)
    if shaft_dia_axis_break(p, i, sc, text):
        ym = (ya + yb) / 2
    elif tw > room - 2:
        ym = ya - 1 - tw / 2 if (shaft_dia_overflow(p, i, sc, text) or "up") == "down" else yb + 1 + tw / 2
        if over_at is not None:
            ym = over_at + tw / 2
    x0 = x - 4.5 if side == "left" else x + 1
    return (x0, ym - tw / 2, x0 + 3.5, ym + tw / 2)


def shaft_dia_z(p: ResolvedPart, i: int, sc: float = 1.0) -> float:
    """第 i 段直径尺寸线的轴向位置（SVG 与原生标注共用），见 shaft_dia_place。"""
    return shaft_dia_place(p, i, sc)[0]


def shaft_dia_place(p: ResolvedPart, i: int, sc: float = 1.0) -> tuple[float, str]:
    """见 _shaft_dia_choice（轴线断开、文字居中的段按居中文字选位置）。"""
    z, side, _ = _shaft_dia_choice(p, i, sc, centered=shaft_dia_axis_break(p, i, sc))
    return z, side


def shaft_dia_blocked(p: ResolvedPart, i: int, sc: float = 1.0) -> bool:
    """第 i 段轮廓内找不到不压线的直径文字位置（如键槽占满轴段）→ 文字须伸到轮廓外。
    花键段：轮廓内有小径细实线，标记又长，一律写到轮廓外（注在大径尺寸线的延长线上）。"""
    if any(f["kind"] == "spline" and f["step"] == i for f in p.shaft_features):
        return True
    return _shaft_dia_choice(p, i, sc)[2] < 0.2


def _shaft_dia_choice(p: ResolvedPart, i: int, sc: float = 1.0, force_long: bool = False,
                      centered: bool = False) -> tuple[float, str, float]:
    return _part_memo(p, "dia_choice", (i, sc, force_long, centered),
                      lambda: _shaft_dia_choice_(p, i, sc, force_long, centered))


def _shaft_dia_choice_(p: ResolvedPart, i: int, sc: float = 1.0, force_long: bool = False,
                       centered: bool = False) -> tuple[float, str, float]:
    """第 i 段直径尺寸线的轴向位置与文字侧（left | right，文字竖写在尺寸线左/右）：
    尺寸线离键槽/环槽越远越好；文字不压轴肩线、倒角线、键槽轮廓（文字厚约 4.5 mm 图纸）；优先文字在左、居中；
    避开断开处。"""
    Ltot = p.bbox.zmax - p.bbox.zmin
    c = p.shaft_chamfer
    z0, z1 = p.step_z(i)
    busy = [(f["z0"], f["z1"]) for f in p.shaft_features if f["step"] == i and f["kind"] not in ("gear", "spline")]
    lines = [z0, z1] + ([c] if c and z0 == 0 else []) + ([Ltot - c] if c and abs(z1 - Ltot) < 1e-6 else [])
    # 文字的障碍：键槽/环槽轮廓、各竖线、轴端螺孔虚线；螺纹只有终止线（小径细线是水平的）
    obst = [(f["z0"], f["z1"]) for f in p.shaft_features if f["step"] == i and f["kind"] not in ("gear", "thread", "spline")]
    # 118° 钻尖（轴向长 r·tan31° ≈ 0.3·tap）在孔底一侧：右端孔的孔底在 z0，左端孔在 z1
    obst += [(h["z0"] - 0.3 * h["tap"], h["z1"]) if h["side"] == "end" else (h["z0"], h["z1"] + 0.3 * h["tap"])
             for h in p.end_holes]
    for ch in getattr(p, "center_holes", None) or []:  # 轴端中心孔（主视图画出锥孔轮廓，深约 D）
        obst.append((0.0, ch["D"] + 0.5) if ch["end"] == "start" else (Ltot - ch["D"] - 0.5, Ltot))
    obst += [(h["z"] - h["d"] / 2 - 0.5, h["z"] + h["d"] / 2 + 0.5) if h["dir"] == "view"
             else cross_hole_zone(p, h, sc)[:2] for h in p.cross_holes]
    busy += [(h["z"] - h["d"] / 2, h["z"] + h["d"] / 2) for h in p.cross_holes if h["step"] == i]
    # 正对视向的横孔：标注引线从孔圆右上 45° 斜出轮廓，轮廓内经过 z ∈ [z, z + D/2]，竖写文字别放在这里
    obst += [(h["z"], h["z"] + h["D"] / 2) for h in p.cross_holes if h["step"] == i and h["dir"] == "view"]
    for f in p.shaft_features:
        if f["step"] == i and f["kind"] == "thread":
            zt = f["z0"] if f["side"] == "end" else f["z1"]
            obst.append((zt, zt))
        if f["step"] == i and f["kind"] == "spline":  # 花键：直径线落在花键工作长度内（标记指向花键大径），终止线是障碍
            obst += [(zt, zt) for zt in (f["z0"], f["z1"])]
            cut_ = [(z0, f["z0"]), (f["z1"], z1)]
            busy += [(a_, b_) for a_, b_ in cut_ if b_ - a_ > 1e-6]
    # 剖视（空心）：外轴肩/端面线只在孔壁之外，轴线附近的竖写文字碰不到；内孔台阶线贯穿孔径，是障碍
    lines = [x for x in lines if max(bore_radius_at(p, x - 1e-6), bore_radius_at(p, x + 1e-6)) < 6]
    obst += [(x, x) for x in lines + bore_steps(p)]
    brk = shaft_breaks(p)
    start = z0 + (p.shaft_end_tapers.get("start", (0., 0.))[0] if i == 0 else 0.)
    end = z1 - (p.shaft_end_tapers.get("end", (0., 0.))[0] if i == len(p.shaft_steps) - 1 else 0.)
    cands = [start + (end - start) * k / 40 for k in range(2, 39)]
    cands = [z for z in cands if not any(a - 2 <= z <= b + 2 for a, b in brk)] or [unbreak_z(p, (start + end) / 2)]
    if i > 0 and not force_long:  # 左邻段的竖写文字越过轴肩写进本段（剖视轴肩线不到轴线）：本段的线和文字都让开
        zp_, sp_ = shaft_dia_place(p, i - 1, sc)
        if sp_ == "right" and zp_ + (4.5 + 0.5) / sc > z0:
            lo_p, hi_p = zp_, zp_ + (4.5 + 0.5) / sc
            obst += [(lo_p, hi_p)]
            cands = [z for z in cands if z > hi_p + 0.5 / sc] or cands
        elif zp_ > z0 - (4.5 + 1.0) / sc:  # 左邻段的直径线贴着轴肩：本段文字写在线左侧会越过轴肩压上它
            obst.append((zp_, zp_))
    if any(x["target"] == f"step:{i}" for x in p.datums):  # 基准与直径尺寸线对齐：剖切符号在键槽平直段内挪不开方框时，尺寸线让开
        kws_ = [f for f in p.shaft_features if f["kind"] == "keyway" and f["step"] == i]
        cands = [z for z in cands if all(_cut_z_clear(f, z, sc) is not None for f in kws_)] or cands
        # 基准方框挂在三角下方：轴肩处向下引到链式尺寸行的尺寸界线别穿过方框里的字母（短段放不开整个方框）
        cands = [z for z in cands if min(z - z0, z1 - z) >= 2.0 / sc] or cands
    tw = 4.5 / sc  # 文字厚度（模型 mm）

    def gap(lo, hi):  # 区间 [lo, hi] 到障碍的最小净距（模型 mm；重叠为负）
        return min((max(a - hi, lo - b) for a, b in obst), default=1e9)

    # 文字长于该段直径（公差文字）→ 会伸到轮廓外；此时尺寸线避开轴段中点（下方链式长度数字、上方键槽尺寸都在中点附近）
    d_i = p.shaft_steps[i][1]
    long_txt = force_long or text_width(_shaft_dia_label(p, i), 3.5) > shaft_text_room(p, (z0 + z1) / 2, d_i) * sc - 2
    long_txt = long_txt and not centered  # 居中写（轴线断开）：整段直径内放得下
    # 要避开的数字区：链式长度数字（段中点）、键槽长度数字（键槽中点，在轮廓上方）
    zones = [((z0 + z1) / 2, (text_width(f"{z1 - z0:g}", 3.5) / 2 + 2.0) / sc)]
    zones += [((f["z0"] + f["z1"]) / 2, (text_width(f"{f['z1'] - f['z0']:g}", 3.5) / 2 + 2.0) / sc)
              for f in p.shaft_features if f["step"] == i and f["kind"] == "keyway"]
    zones.append((Ltot / 2, (text_width(f"{Ltot:g}", 3.5) / 2 + 2.0) / sc))  # 总长数字（向下伸出移到尺寸行之下时会穿过）
    for f in p.shaft_features:  # 键槽定位尺寸（轴段起点 → 键槽）：数字短时写在界线外两侧之一，两侧都算
        if f["step"] == i and f["kind"] == "keyway" and f["z0"] - z0 > 1e-6:
            tw_k = (text_width(f"{f['z0'] - z0:g}", 3.5) + 2.0) / sc
            zones.append(((z0 + f["z0"]) / 2, (f["z0"] - z0) / 2 + tw_k))
    # 键槽剖切符号（轮廓上下 3–8 mm 的短粗线 + 右侧字母，在键槽中点）：伸出轮廓的竖写文字不压它（有基准的段剖切位置另挪，不计）
    if not any(x["target"] == f"step:{i}" for x in p.datums):
        zones += [((f["z0"] + f["z1"]) / 2 + 1.5 / sc, 3.0 / sc) for f in p.shaft_features
                  if f["kind"] == "keyway" and f["step"] == i]
    lt = text_width(_shaft_dia_label(p, i), 3.5) / sc / 2  # 竖写直径文字半长（以轴线为中，模型 mm）
    for f in p.shaft_features:  # 局部放大图的细实线圆（主视图上，圈住环槽/挤的挡圈槽）：竖写文字不压圆周
        if f["kind"] == "groove" and (f["type"] == "grinding" or circlip_crowded(f, sc)):
            _, rm_ = detail_geom(f, sc)
            # 文字竖带在轴线上方 [g, g + 2·lt]（dia_text_center）：取竖带内离圆心（槽口，y = d/2）最近的高度
            ytop = lt if centered else DIA_AXIS_GAP / sc + 2 * lt  # 居中写：[−lt, lt]
            dy_ = f["d"] / 2 - min(f["d"] / 2, ytop)
            if dy_ < rm_ + 0.5 / sc:
                zc_ = (f["z0"] + f["z1"]) / 2
                zones.append((zc_, rm_ + tw))
                w_ = max(0.0, rm_ ** 2 - dy_ ** 2) ** 0.5  # 圆周与文字竖带相交的轴向范围
                obst.append((zc_ - w_ - 0.3 / sc, zc_ + w_ + 0.3 / sc))
    fspans = []  # 框格横向范围（模型 z）：伸出的直径线尽量不从框格里穿过（框格平移有限，见 _shaft_gtol_frame_dx）
    if p.geotols:  # 几何公差框格的竖引线（从框格行下到轮廓 / 轴肩水平引线）：伸出轮廓的竖写文字别压上去
        zones += [(zl, 1.0 / sc) for zl, _ in shaft_gtol_layout(p, sc).values() if z0 - 5 / sc <= zl <= z1 + 5 / sc]
        from ..render_gdt import _widths
        lay = shaft_gtol_layout(p, sc)
        for g in p.geotols:
            zl = lay.get(f"{g['type']}@{g['target']}")
            if zl is not None:
                w = sum(_widths([g["symbol"], g["zone"], *g["datums"]])) / sc
                fspans.append((_lay_x0(zl[0], sc), _lay_x0(zl[0], sc) + w))

    fres = flank_inside_reserve(p, i, sc)  # 齿面 Ra 要标在齿段内（靠左）：直径线让开
    if fres:
        zones.append(((fres[0] + fres[1]) / 2, (fres[1] - fres[0]) / 2))
    # 环槽定位尺寸（轴肩 → 槽）：伸出的直径线会竖穿其数字；线落在两界线之间时，一侧要留得下数字
    gpos = []
    for f in p.shaft_features:
        if f["step"] == i and f["kind"] == "groove" and f.get("offset", 0) > 0:
            lo_g = f["z0"] - f["offset"] if abs(f["z0"] - f["offset"] - z0) < 1e-6 else f["z1"]
            gpos.append((lo_g, lo_g + f["offset"], (text_width(f"{f['offset']:g}", 3.5) + 2.0) / sc))

    def num_blocked(z, lo_=None, hi_=None):  # 伸出的文字在尺寸行之上：穿过定位尺寸行的只有直径线本身
        return any(a < z < b and b - z < need and z - a < need for a, b, need in gpos)

    def key(zs):
        z, side = zs
        span = (z - tw, z - 0.2 / sc) if side == "left" else (z + 0.2 / sc, z + tw + 0.5 / sc)
        if long_txt:
            lo_, hi_ = span
            edge_ = min(max(a - hi_, lo_ - b) for a, b in [(z0, z0), (z1, z1)] + busy) * sc
            in_frame = any(a - 0.5 / sc < z < b + 4.5 / sc for a, b in fspans)
            return (num_blocked(z, lo_, hi_) or any(not (hi_ < zc - zr or lo_ > zc + zr) for zc, zr in zones),
                    edge_ < 2.5, in_frame, abs(z - (z0 + z1) / 2), side == "right")
        line_clear = min([max(a - z, z - b) for a, b in busy] or [1e9])
        # 空心段：优先放在孔径较小（实壁较厚）处，把孔口/沉孔段留给内孔尺寸
        return (min(gap(*span) * sc, 1.0), not (fres and fres[0] - 0.5 / sc < span[1] and span[0] < fres[1]),
                min(line_clear * sc, 3.0), -round(bore_radius_at(p, z), 3), side == "left", -abs(z - (z0 + z1) / 2))
    if long_txt and not force_long:  # 段中点放不下（键槽处文字不能跨键槽轮廓）：先找轮廓内放得下的位置（键槽两端到轴肩的整直径区）
        tw_lab = text_width(_shaft_dia_label(p, i), 3.5)
        inside = []
        for z in cands:
            if tw_lab > shaft_text_room(p, z, d_i) * sc - 2:
                continue
            for sd in ("left", "right"):
                span = (z - tw, z - 0.2 / sc) if sd == "left" else (z + 0.2 / sc, z + tw + 0.5 / sc)
                g_ = gap(*span) * sc
                if g_ >= 0.3:
                    inside.append((min(g_, 1.0), sd == "left", -abs(z - (z0 + z1) / 2), z, sd, g_))
        if inside:
            best_in = max(inside)
            return best_in[3], best_in[4], best_in[5]
    if long_txt:  # 文字在轮廓外：尺寸线离开中点数字区（离不开的短段照常取中）
        z, sd = min(((z, sd) for z in cands for sd in ("left", "right")), key=key)
        if not key((z, sd))[0] and not key((z, sd))[1]:
            span = (z - tw, z - 0.2 / sc) if sd == "left" else (z + 0.2 / sc, z + tw + 0.5 / sc)
            return z, sd, gap(*span) * sc
        if gpos:  # 避不开中点数字区（短段）：至少给环槽定位数字留出一侧，再离中点最近
            ok_ = []
            for z_ in cands:
                for sd_ in ("left", "right"):
                    lo_, hi_ = (z_ - tw, z_ - 0.2 / sc) if sd_ == "left" else (z_ + 0.2 / sc, z_ + tw + 0.5 / sc)
                    edge_ = min(max(a - z_, z_ - b) for a, b in [(z0, z0), (z1, z1)] + busy) * sc  # 线离轴肩/槽
                    if not num_blocked(z_) and edge_ >= 1.0:
                        ok_.append((abs(z_ - (z0 + z1) / 2), sd_ == "right", z_, sd_, gap(lo_, hi_) * sc))
            if ok_:
                _, _, z_, sd_, g_ = min(ok_)
                return z_, sd_, g_
        if force_long:  # 轮廓内放不下、必须伸出：按排序取最好的（先不压数字区/剖切符号，再离轴肩远），不退回段中点
            span = (z - tw, z - 0.2 / sc) if sd == "left" else (z + 0.2 / sc, z + tw + 0.5 / sc)
            return z, sd, min(gap(*span) * sc, 0.0)
        long_txt = False
    z, sd = max(((z, sd) for z in cands for sd in ("left", "right")), key=key)
    span = (z - tw, z - 0.2 / sc) if sd == "left" else (z + 0.2 / sc, z + tw + 0.5 / sc)
    g = gap(*span) * sc
    if g < 0.2:  # 轮廓内放不下（轴端螺孔虚线、键槽占满等）：文字伸到轮廓外，按伸出文字的规则选位置（避开数字区）
        if not force_long:
            z_, sd_, _ = _shaft_dia_choice(p, i, sc, force_long=True)
            return z_, sd_, min(g, 0.0)
        z = min(cands, key=lambda z_: abs(z_ - (z0 + z1) / 2))
        sd = "left"
    return z, sd, g
