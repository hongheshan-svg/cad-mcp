"""轴类直径引出线与齿面引出线。"""
from __future__ import annotations

from ..ir.resolve import ResolvedPart
from .base import Dim
from .geometry import _box_hit, leader_segments, _seg_box, text_width
from .shaft_common import _cross_pen, _flank_ra_w, _leader_outside_shaft, RA_ON_DIM_GAP, ra_on_dim_len, shaft_sx
from .shaft_placement import bore_dia_leader, bore_dia_place, shaft_dia_overflow, shaft_dia_z
from .sheet_space import gtol_frame_pos


def dia_leader_cands(plan: "DrawingPlan", p: ResolvedPart, d: Dim, fv, must: bool, is_bore: bool, steep: bool = False):
    """直径尺寸改引出标注的候选折线（_shaft_dia_leader 与全局求解共用）：[(折线高度档, {anchor, elbow, end, text_at})]，
    以及文字宽、立在折线上的 Ra（没有为 None）。must：孔径必须引出（只向上引）；is_bore：孔径（起点在孔内）；
    steep：外圆直径也试 70°/75°（直径线贴近轴端/轴肩时 60°/45° 穿出轮廓处已越过段端，只能朝里引；全局求解用）。"""
    ex = d.extra or {}
    W_, H_ = plan.sheet_size
    x = ex["sheet_pts"][0][0]
    ya, yb = sorted(q[1] for q in ex["sheet_pts"])
    if is_bore:  # 孔径：起点在孔内贴孔壁，引线穿出孔壁与外轮廓；按所在外圆轴段判断引线穿出位置
        z_ = bore_dia_place(p, int(d.ref[4:].split("_")[0]), fv.scale)
        i_ = next((j for j in range(len(p.shaft_steps)) if p.step_z(j)[0] - 1e-9 <= z_ <= p.step_z(j)[1] + 1e-9), 0)
    else:
        i_ = int(d.ref[4:].split("_")[0])
    xa_, xb_ = sorted((shaft_sx(fv, None, p.step_z(i_)[0]), shaft_sx(fv, None, p.step_z(i_)[1])))
    if is_bore:  # 折线高度从外轮廓算起
        R_ = p.shaft_steps[i_][1] / 2 * fv.scale
        cy_ = fv.origin_on_sheet[1]
        ya_o, yb_o = cy_ - R_, cy_ + R_
    else:
        ya_o, yb_o = ya, yb
    tw_t = text_width(d.text, 3.5)
    ra_ = next((r for r in plan.dims if r.kind == "roughness" and (r.extra or {}).get("on_leader") == d.ref), None)
    tw = tw_t + (RA_ON_DIM_GAP + ra_on_dim_len(ra_.text) if ra_ is not None else 0.0)  # 折线上孔径文字后接 Ra
    cands = []
    top_h = 5.0 if ra_ is None else 9.0  # 折线以上占的高度：文字约 5 mm；折线上还立着 Ra（√ 高约 8.4 mm）
    for dy in (6, 10, 14, 18, 22, 26, 30, 34, 38, 42, 46, 50):
        for up in ((1,) if must else (1, -1)):  # 孔径：基准符号在下方，只向上引
            ay = yb - 2.0 if up > 0 else ya + 2.0  # 尺寸线上贴近轮廓（孔径：孔壁）处引出
            ey = yb_o + dy if up > 0 else ya_o - dy - 4
            h = abs(ey - ay)
            slopes_ = ((1, 0.577), (-1, 0.577), (1, 1.0), (-1, 1.0))  # 60° / 45°
            if steep and not is_bore:
                slopes_ += ((1, 0.364), (-1, 0.364), (1, 0.268), (-1, 0.268))
            if is_bore:  # 孔径引出：短轴段里 60°/45° 都从端面/轴肩穿出时再试 70°/75°；再加密斜度，
                # 让必须穿过框格行的引线有机会从框格之间的空隙穿过
                slopes_ += ((1, 0.364), (-1, 0.364), (1, 0.268), (-1, 0.268))
                slopes_ += tuple((sd_, t_) for t_ in (0.18, 0.31, 0.42, 0.47, 0.5, 0.65, 0.7, 0.8, 0.9)
                                 for sd_ in (1, -1))
            for side, slope in slopes_:
                ex_ = x + side * h * slope
                end = ex_ + side * (tw + 1.0)
                lo_, hi_ = min(ex_, end), max(ex_, end)
                if lo_ < 7 or hi_ > W_ - 7 or ey < 7 or ey + top_h > H_ - 7:
                    continue
                if not _leader_outside_shaft(p, fv, x, ay, ex_, ey, xa_, xb_):
                    continue
                cands.append((dy, {"anchor": (round(x, 2), round(ay, 2)), "elbow": (round(ex_, 2), round(ey, 2)),
                                   "end": (round(end, 2), round(ey, 2)),
                                   "text_at": (round(lo_ + 0.5, 2), round(ey + 0.8, 2))}))
    return cands, tw_t, ra_


def _shaft_dia_leader(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """主视图直径尺寸的文字伸出轮廓、出图检查仍压线压字（短轴承位：带偏差的直径文字、圆柱度与轴肩跳动引线挤在一段里）：
    改为引出标注（GB/T 4458.4，用户确认）——直径线仍在本段（两端箭头），从尺寸线上部斜引线（60°）引到空处的水平折线，
    文字横写在折线上。候选折线高度/朝向逐个出图检查，严格变好才改。结果 extra["dia_leader"] =
    {anchor, elbow, end, text_at}（图纸 mm；text_at 为文字左下角），预览与 SW/Creo 共用。"""
    fv = next((v for v in plan.views if v.type == "front"), None)
    if fv is None:
        return
    from ..render_svg import _seg_hits_box, render

    boxes = []

    def score():
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6, []
        allc = out["crossings"] + out["collisions"]
        boxes[:] = out.get("crossing_boxes") or []
        return 10 * len(allc) + len(out.get("dash_crossings") or []), allc

    def mentions(text, cs):
        return any(text in (c if isinstance(c, str) else " ".join(map(str, c))) for c in cs)

    def line_hits(d):  # 伸出轮廓的直径线（抬高的文字之下那段）穿过了别人的文字
        ex = d.extra
        oa = ex.get("over_at")
        if oa is None:
            return False
        x = ex["sheet_pts"][0][0]
        ya_, yb = sorted(q[1] for q in ex["sheet_pts"])
        if oa < ya_:  # 向下伸出（文字在下方尺寸行之下）：下轮廓 → 文字上端那段
            lo_, hi_ = oa + text_width(d.text, 3.5), ya_
        else:
            lo_, hi_ = yb, oa
        return any(t != d.text and b[0] + 0.4 < x < b[2] - 0.4 and b[1] < hi_ and lo_ < b[3] for t, b in boxes)

    def outside(d):  # 文字伸出轮廓的直径尺寸
        ex = d.extra or {}
        return (d.view == "front" and d.kind == "diameter" and d.ref.startswith("step") and "sheet_pts" in ex
                and "shaft_diameter_deviations" not in ex
                and (ex.get("over_at") is not None or shaft_dia_overflow(p, int(d.ref[4:].split("_")[0]), fv.scale, d.text)))

    def forced(d):  # 内孔作基准、孔径文字孔里写不下：总是引出标注
        return (d.view == "front" and d.kind == "diameter" and d.ref.startswith("bore") and "sheet_pts" in (d.extra or {})
                and bore_dia_leader(p, int(d.ref[4:].split("_")[0]), fv.scale, d.text))

    def bore_dim(d):  # 内孔直径尺寸（孔里写得下但被横孔等压住时也可改引出）
        return (d.view == "front" and d.kind == "diameter" and d.ref.startswith("bore") and "sheet_pts" in (d.extra or {})
                and not (d.extra or {}).get("over_at"))

    best, cs = score()
    if best == 0 and not any(forced(d) for d in plan.dims):
        return
    if not any(outside(d) or forced(d) or bore_dim(d) and mentions(d.text, cs) for d in plan.dims):
        return
    W_, H_ = plan.sheet_size
    for d in sorted(plan.dims, key=lambda d_: not forced(d_)):
        ex = d.extra or {}
        must = forced(d)
        is_bore = must or bore_dim(d)
        if not must and not (is_bore and mentions(d.text, cs)) and (
                not outside(d) or not (mentions(d.text, cs) or line_hits(d))):  # 文字写在轮廓内的不动
            continue
        cands, tw_t, ra_ = dia_leader_cands(plan, p, d, fv, must, is_bore)
        orig = dict(ex)
        ra_orig = dict(ra_.extra) if ra_ is not None else None

        def put_ra(c):  # Ra 尖端立在折线上、孔径文字之后
            if ra_ is not None:
                tip = (round(c["text_at"][0] + tw_t + RA_ON_DIM_GAP, 2), c["elbow"][1])
                ra_.extra = {**ra_orig, "sheet_at": tip, "sheet_pos": tip}
        x = ex["sheet_pts"][0][0]
        tw = tw_t + (RA_ON_DIM_GAP + ra_on_dim_len(ra_.text) if ra_ is not None else 0.0)
        base = {k: v for k, v in orig.items() if k != "over_at"}
        from ..render_gdt import _widths
        frame_boxes = []
        for o in plan.dims:
            eo = o.extra or {}
            if o.kind == "gtol" and o.view == "front" and "sheet_pos" in eo and "cells" in eo:
                fx0 = gtol_frame_pos(eo)[0] - 3.5
                frame_boxes.append((fx0 - 0.5, eo["sheet_pos"][1] - 0.5, fx0 + sum(_widths(eo["cells"])) + 0.5,
                                    eo["sheet_pos"][1] + 6.5))

        def line_pen(c, sv=None):  # 引线/折线与别的图线相交数 + 文字框压到的别的文字数（出图检查不计线压线）
            tx0, ty0 = c["text_at"][0] - 0.3, c["text_at"][1] - 1.0
            sv = sv or getattr(render, "_last", None)
            segs = [(*c["anchor"], *c["elbow"]), (*c["elbow"], *c["end"])]
            n_ = _cross_pen(sv, segs, (tx0, ty0, tx0 + tw + 0.6, ty0 + 4.2),
                            skip=lambda q: abs(q[0] - x) < 1e-3 and abs(q[2] - x) < 1e-3, own_text=d.text)
            for fb in frame_boxes:  # 几何公差框格整体（含格线）：引线穿过重罚，宁可从框格之间的空隙过
                n_ += 5 * sum(_seg_box((q[0], q[1]), (q[2], q[3]), fb) for q in segs)
            if sv is not None:  # 别的 Ra 符号整体（√ 在文字左下约 6 mm）：引线/折线穿过重罚
                own_ra = ra_.text if ra_ is not None else None
                for t, b in sv.texts:
                    if t.startswith("Ra ") and t != own_ra:
                        rb_ = (b[0] - 6.0, b[1] - 5.0, b[2], b[3] + 0.5)
                        n_ += 5 * sum(_seg_box((q[0], q[1]), (q[2], q[3]), rb_) for q in segs)
            return n_

        # 先用当前出图的图元几何预筛（文字框压字/压线、引线压线），只对最好的几个出图检查
        sv0 = getattr(render, "_last", None)

        def pre(c):
            tx0, ty0 = c["text_at"][0] - 0.3, c["text_at"][1] - 1.0
            tx1, ty1 = tx0 + tw + 0.6, ty0 + 4.2
            hit = 0
            if sv0 is not None:
                hit += sum(t != d.text and b[0] < tx1 and tx0 < b[2] and b[1] < ty1 and ty0 < b[3] for t, b in sv0.texts)
                hit += sum(_seg_hits_box(*q, tx0, ty0, tx1, ty1) for q in sv0.leaders + sv0.outlines + sv0.thins
                           if not (abs(q[0] - x) < 1e-3 and abs(q[2] - x) < 1e-3))
            return 10 * hit + line_pen(c, sv0)

        cands = sorted(cands, key=lambda t: pre(t[1]))[:40]  # 前 6 个都不干净时往后再试（预筛只看当前图元，排序不一定准）
        found = None
        best_pen = None
        clean6 = None
        for k_, (_, c) in enumerate(cands):
            if k_ == 6:
                clean6 = best == 0 and found is not None
            if clean6:  # 前 6 个里已有无冲突的：不再往后试
                break
            d.extra = {**base, "dia_leader": c}
            put_ra(c)
            n, cs_n = score()
            pen = line_pen(c)
            if (must and found is None) or n < best or (found is not None and n == best and pen < best_pen):
                best, found, cs, best_pen = n, dict(d.extra), cs_n, pen
                if n == 0 and pen == 0:
                    break
        d.extra = found or orig
        if ra_ is not None:
            if "dia_leader" in d.extra:
                put_ra(d.extra["dia_leader"])
            else:
                ra_.extra = ra_orig
        if best == 0 and not any(forced(o) and "dia_leader" not in (o.extra or {}) for o in plan.dims):
            return


def _gear_flank_leader(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """齿面 Ra 两侧分度线延长线都被更粗的轴段挡住、段内又放不下（只能硬放在右侧相邻段上），或延长线位置压了别的标注时，改为带箭头的引线
    指向齿段内的分度线（GB/T 131：符号立在引线的水平折线上；GB/T 4459.2：注在分度线上）。
    候选：箭头在齿段 1/4、1/2、3/4 处的上/下分度线，引线 60° 向右/左引到轮廓外的折线高度；逐个用预览出图检查
    文字压线/压字的数目，取最少的（不比原位置好则不改）。结果 extra["leader_pts"] = [箭头, 折点, 折线端]、
    sheet_at = 符号尖端（立在折线上），预览/SW/Creo 共用。"""
    ds = [d for d in plan.dims if d.kind == "roughness" and d.ref.startswith("ra:flank:")]
    fv = next((v for v in plan.views if v.type == "front"), None)
    if not ds or fv is None:
        return
    from ..render_svg import render

    def bad(text=None) -> int:
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6
        allc = out["crossings"] + out["collisions"]
        dash = out.get("dash_crossings") or []  # 压中心线/点画线：次一等的冲突
        if text is not None and not any(text in (c if isinstance(c, str) else " ".join(map(str, c))) for c in allc + dash):
            return 0  # 冲突与这个 Ra 无关：不动它
        return 10 * len(allc) + len(dash)
    sc, cy = fv.scale, fv.origin_on_sheet[1]
    R = max(dd for _, dd in p.shaft_steps) / 2 * sc
    y_top, y_bot = cy + R, cy - R
    for d in ds:
        f = next(g for g in p.shaft_features if g["kind"] == "gear" and d.ref == f"ra:flank:{g['name']}")
        w = _flank_ra_w(d.text)
        orig = dict(d.extra)
        if not orig.get("forced") and bad(d.text) == 0:  # 延长线位置可用且没压到东西：照常
            n_all = bad()
            k_ = plan.dims.index(d)
            plan.dims.pop(k_)
            n_wo = bad()
            plan.dims.insert(k_, d)
            if n_all <= n_wo:  # 去掉它冲突也不少：与它无关（它的延长线压了别人的字时才算它的）
                continue
        best, at0_ = (bad(), orig), d.at
        if best[0] == 0:
            continue
        cands = []
        xdia = shaft_sx(fv, None, shaft_dia_z(p, f["step"], sc))
        # ext>0：水平折线加长、符号放在远端（齿段两侧挤满尺寸界线时让文字离开），排在常规候选之后
        for ext, t in ((e_, t_) for e_ in (0.0, 8.0, 14.0) for t_ in (0.5, 0.25, 0.75, 0.35, 0.65)):
            ax = shaft_sx(fv, None, f["z0"] + t * (f["z1"] - f["z0"]))
            if abs(ax - xdia) < 3.0:  # 箭头别贴着齿顶圆直径尺寸线的箭头
                continue
            for side, ys in ((1, (y_top + 2.0, y_top + 4.0, y_top + 6.0)), (-1, (y_bot - 9.5, y_bot - 12.0))):
                ay = cy + side * f["pd"] / 2 * sc
                for ye in ys:
                    h = abs(ye - ay)
                    if h < 5.0:  # 引线太短：箭头（3 mm）占满
                        continue
                    for g in (1, -1):
                        bx = ax + g * h * 0.577
                        cx_ = bx + g * (6.5 + ext)  # 水平折线只托住符号（不伸到文字下）
                        vx = (bx + 2.5 + ext) if g > 0 else (bx - 4.0 - ext)
                        cands.append({"leader_pts": [(round(ax, 2), round(ay, 2)), (round(bx, 2), round(ye, 2)),
                                                     (round(cx_, 2), round(ye, 2))],
                                      "sheet_at": (round(vx, 2), round(ye, 2)), "sheet_pos": (round(vx, 2), round(ye, 2))})
        if "ext_z" in orig and "sheet_at" in orig:  # 先试沿延长线滑动符号（仍注在延长线上，比改引线更常规）
            xe = shaft_sx(fv, None, orig["ext_z"])
            tx, ty = orig["sheet_at"]
            sg_ = 1.0 if tx > xe else -1.0
            at0 = d.at
            gt_ = getattr(plan, "gear_table", None) or {}
            tb_ = None
            if "origin" in gt_ and "size" in gt_:
                (ox_, oy_), (tw_, th_) = gt_["origin"], gt_["size"]
                tb_ = (ox_ - 1.0, oy_ - th_ - 1.0, ox_ + tw_ + 1.0, oy_ + 1.0)
            kz = shaft_sx(fv, None, at0[0] + 1.0) - shaft_sx(fv, None, at0[0])  # 图纸 mm / 模型 mm（含方向）
            slide = []
            for k in range(1, 13):
                for dx in (-k, k):
                    nx = tx + dx
                    rb_ = (nx - 3.0, ty, nx + w, ty + 9.0)  # 符号 + 文字占位：不进齿轮参数表（表内文字出图检查不查）
                    if sg_ * (nx - xe) >= 3.0 and not (tb_ and _box_hit(rb_, tb_) > 0):
                        slide.append(((round(at0[0] + dx / kz, 4), at0[1]),
                                      {**orig, "sheet_at": (round(nx, 2), ty), "sheet_pos": (round(nx, 2), ty),
                                       "ext_pts": [(round(xe, 2), ty), (round(nx + sg_, 2), ty)]}))
            best_at = at0
            for at_, c in slide:
                d.at, d.extra = at_, c
                n = bad()
                if n < best[0]:
                    best, best_at = (n, dict(c)), at_
                    if n == 0:
                        break
            d.at, d.extra = best_at, best[1]
            if best[0] == 0:
                continue
        base = {k: v for k, v in orig.items() if k not in ("ext_z", "ext_pts", "sheet_at", "sheet_pos")}
        for c in cands:
            d.extra = {**base, **c}
            n = bad()
            if n < best[0]:
                best = (n, dict(d.extra))
                if n == 0:
                    break
        d.extra = best[1]
        if "leader_pts" in d.extra:
            d.at = at0_
            d.extra = {**d.extra, "leader_segs": leader_segments(d.extra["leader_pts"])}
