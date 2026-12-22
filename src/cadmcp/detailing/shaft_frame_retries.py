"""轴类框格、局部放大图与其引线的重排。"""
from __future__ import annotations

from ..ir.resolve import ResolvedPart
from .base import Dim, MARGIN, scale_label, _view_box
from .geometry import _box_hit, _seg_box, _seg_cross, text_width
from .shaft_common import detail_sheet, _dia_text, _shaft_dia_label, shaft_sx, TRACK_DY
from .shaft_placement import (
    bore_dia_overflow, bore_dia_place, shaft_dia_overflow, shaft_dia_place, shaft_dia_z, shaft_gtol_layout,)
from .sheet_space import gtol_frame_pos


def _frame_leader_move(plan, p, d, fv, up_x, frames, span, clash_other, hits_dia, leader_through, lim, tot) -> bool:
    """_shaft_gtol_frame_dx 的兜底：框格只平移（引线不动、须留在框格内）让不开伸出的直径线时，引线在本轴段内
    挪到直径线（及其左侧竖写文字）另一侧，框格与框格上方的 Ra 随引线整体平移。成功改写返回 True。"""
    ex = d.extra
    if p is None or fv is None or ex.get("elbow") or "@step:" not in d.ref:
        return False
    i = int(d.ref.split("@step:")[1])
    if i >= len(p.shaft_steps):
        return False
    xa, xb = sorted((shaft_sx(fv, None, p.step_z(i)[0]), shaft_sx(fv, None, p.step_z(i)[1])))
    lx = ex["sheet_at"][0]
    others = [(o.extra.get("elbow") or {}).get("x_leader", o.extra["sheet_at"][0]) for o in plan.dims
              if o is not d and o.view == "front" and o.kind == "gtol" and "sheet_at" in (o.extra or {})]
    cands = sorted((xa + 1.5 + 0.5 * k for k in range(int(max(0.0, xb - xa - 3.0) / 0.5) + 1)), key=lambda x_: abs(x_ - lx))
    y_ = ex["sheet_pos"][1]
    below = [span(o, o.extra.get("frame_dx", 0.0)) for o in frames  # 下面行的框格：挪过去的引线不能从中穿过
             if o is not d and o.extra["sheet_pos"][1] < y_ - 1]
    for nl in cands:
        if any(lo - 0.8 <= nl <= hi + 1.3 for lo, hi in up_x) or any(abs(nl - o) < 2.0 for o in others):
            continue
        if any(a_ - 0.8 <= nl <= b_ + 0.8 for a_, b_ in below):
            continue
        L = nl - lx
        old = dict(ex)
        ras = [r for r in plan.dims if r.kind == "roughness" and (r.extra or {}).get("on_frame") == d.ref[5:]
               and "sheet_at" in r.extra]
        old_r = [dict(r.extra) for r in ras]
        d.extra = {**ex, "sheet_at": (round(nl, 2), ex["sheet_at"][1]), "sheet_pos": (round(nl, 2), ex["sheet_pos"][1])}
        for r, er in zip(ras, old_r):  # 框格上方的 Ra 随引线平移 L（hits_dia 按 Ra − dx 算框格平移）
            at = (round(er["sheet_at"][0] + L, 2), er["sheet_at"][1])
            r.extra = {**er, "sheet_at": at, "sheet_pos": at}
        for c in (0.0, -1.0, 1.0, -2.0, 2.0, -4.0, 4.0, -6.0, 6.0):
            if -2.5 <= c <= tot - 4.0 and span(d, c)[1] <= lim and span(d, c)[0] >= 12 \
                    and not clash_other(d, c) and not hits_dia(d, c) and not leader_through(d, c):
                if abs(c) > 1e-6:
                    d.extra = {**d.extra, "frame_dx": c}
                    for r in ras:
                        at = (round(r.extra["sheet_at"][0] - c, 2), r.extra["sheet_at"][1])
                        r.extra = {**r.extra, "sheet_at": at, "sheet_pos": at}
                return True
        d.extra = old
        for r, er in zip(ras, old_r):
            r.extra = er
    return False


def _shaft_gtol_frame_dx(plan: "DrawingPlan", p: ResolvedPart | None = None) -> None:
    """轴类主视图上方框格（shaft_gtol_layout 在模型坐标里排，不知道图幅）：右端超出图框、或压在向上伸出的直径线
    （及其左侧竖写文字）上时，框格沿行平移（引线仍落在框格内），框格上方的 Ra 随之平移。平移量记 extra["frame_dx"]（左移为正）。"""
    from ..render_gdt import _widths
    lim = plan.sheet_size[0] - 7
    # 向上伸出轮廓的直径线占的 x 区间 (lo, hi)。两级：up_txt 连竖写文字（在线左 [x−4.5, x]；在线右 [x, x+4.7]，叠写偏差再宽 2 mm），
    # 找不到位置再按 up_line 只让开线本身（文字随后由 _shaft_dia_lift 抬到框格/Ra 之上，框格是它的障碍）
    up_txt, up_line = [], []
    fv = next((v for v in plan.views if v.type == "front"), None)
    if p is not None and fv is not None and p.shaft_steps:
        sc = fv.scale
        for j in range(len(p.shaft_steps)):
            lab_ = _shaft_dia_label(p, j)
            if shaft_dia_overflow(p, j, sc, lab_) == "up":
                x_ = shaft_sx(fv, None, shaft_dia_z(p, j, sc))
                up_line.append((x_ - 0.5, x_ + 0.5))
                up_txt.append((x_ - 4.5, x_ + 0.2) if shaft_dia_place(p, j, sc)[1] == "left"
                              else (x_ - 0.2, x_ + (6.7 if "(" in lab_ else 4.7)))
        for k, b in enumerate(p.shaft_bores):
            if not (b.get("kw") or b.get("spl")) and bore_dia_overflow(p, k, sc, _dia_text(b["d"], b["tol"], True)) == "up":
                x_ = shaft_sx(fv, None, bore_dia_place(p, k, sc))
                up_line.append((x_ - 0.5, x_ + 0.5))
                up_txt.append((x_ - 4.5, x_ + 0.2))
    up_x = list(up_txt)  # 当前一级（hits_dia、候选、_frame_leader_move 共用，就地替换内容）
    frames = [d for d in plan.dims if d.view == "front" and d.kind == "gtol" and "sheet_pos" in (d.extra or {})
              and "cells" in (d.extra or {}) and not d.extra.get("attach")]

    def span(d, dx):
        ex = d.extra
        lx = ex["elbow"]["x_leader"] if ex.get("elbow") else ex["sheet_pos"][0]
        return lx - 3.5 - dx, lx - 3.5 - dx + sum(_widths(ex["cells"]))

    from ..render_gdt import CELL_H

    def clash_other(d, dx):  # 平移后压到（或贴着，间距 < 1 mm）别的框格：同一行，或上下相邻行（轴肩框格行可只差 3–6 mm）
        a_, b_ = span(d, dx)
        y_ = d.extra["sheet_pos"][1]
        for o in frames:
            if o is not d and abs(o.extra["sheet_pos"][1] - y_) < CELL_H + 1:
                oa, ob = span(o, o.extra.get("frame_dx", 0.0))
                if oa < b_ + 1 and a_ < ob + 1:
                    return True
        return False

    def ra_box(o, dx):  # 框格 o 上方的 Ra 占的区域（√ 尖端在框格顶边，斜线向左上、横线向右，高约 8）
        for r in plan.dims:
            er = r.extra or {}
            if r.kind == "roughness" and er.get("on_frame") == o.ref[5:] and "sheet_at" in er:
                rx = er["sheet_at"][0] - (dx - o.extra.get("frame_dx", 0.0))
                ry = er["sheet_at"][1]
                yield rx - 3.0, ry, rx + 5.7 + len(r.text) * 1.8, ry + 8.0

    def ra_clash(d, dx):  # 平移后压到下一行框格上方的 Ra，或带着的 Ra 撞上一行的框格
        a_, b_ = span(d, dx)
        y_ = d.extra["sheet_pos"][1]
        for o in frames:
            if o is d:
                continue
            oa, ob = span(o, o.extra.get("frame_dx", 0.0))
            oy = o.extra["sheet_pos"][1]
            for x0, y0, x1, y1 in ra_box(o, o.extra.get("frame_dx", 0.0)):
                if x0 < b_ + 0.5 and a_ - 0.5 < x1 and y0 < y_ + 6.0 and y_ < y1:
                    return True
            for x0, y0, x1, y1 in ra_box(d, dx):
                if x0 < ob + 0.5 and oa - 0.5 < x1 and y0 < oy + 6.0 and oy < y1:
                    return True
        return False

    def leader_through(d, dx):  # 平移后，上面行框格的竖引线（落到轮廓）穿过本框格
        a_, b_ = span(d, dx)
        y_ = d.extra["sheet_pos"][1]
        for o in frames:
            if o is not d and o.extra["sheet_pos"][1] > y_ + 1:
                lx = o.extra["elbow"]["x_leader"] if o.extra.get("elbow") else o.extra["sheet_pos"][0]
                if a_ - 0.5 <= lx <= b_ + 0.5:
                    return True
        return False

    def hits_dia(d, dx):
        a_, b_ = span(d, dx)
        for r in plan.dims:  # 框格上方的 Ra（随框格平移）：√ 起点在框格左端附近，横线向右约 21 mm
            er = r.extra or {}
            if r.kind == "roughness" and er.get("on_frame") == d.ref[5:] and "sheet_at" in er:
                rx = er["sheet_at"][0] - dx
                a_, b_ = min(a_, rx - 2.5), max(b_, rx + 5.7 + len(r.text) * 1.8)  # Ra 文字右端（横线在直径文字下方）
        # 直径线穿过 [a_, b_]，或线左侧的竖写文字 [x − 4.5, x − 1] 与之重叠
        return any(a_ < hi and lo < b_ for lo, hi in up_x)

    def attempt(d, last):
        """当前一级 up_x 下给框格 d 找平移量：'clear' 不用动；('dx', c)；'moved' 引线已挪；'xh' 换 A3；'fail' 换下一级。"""
        ex = d.extra
        tot = sum(_widths(ex["cells"]))
        a0, b0 = span(d, 0.0)
        need_r = b0 > lim
        thru = leader_through(d, 0.0)  # 上面行框格的竖引线穿过本框格
        rac = ra_clash(d, 0.0)  # 框格上的 Ra 符号（√ 左臂）伸进相邻行框格，或别的 Ra 压到本框格
        abut = clash_other(d, 0.0)  # 原位就贴着别的框格
        ld = ex.get("lay_dx", 0.0)  # 排布选了框格朝左伸
        if ld and span(d, ld)[1] <= lim and span(d, ld)[0] >= 12 and not clash_other(d, ld) and not ra_clash(d, ld) \
                and not hits_dia(d, ld) and not leader_through(d, ld):
            return ("dx", ld)
        if not need_r and not hits_dia(d, 0.0) and not thru and not rac and not abut:
            return "clear"
        cands = [round(min(b0 - lim, tot - 7.0), 2)] if need_r else [0.0]  # 引线至少留在框格内 3.5 mm
        if ld:
            cands.append(ld)
        if abut:  # 平移到别的框格左侧 / 右侧（留 1.2 mm）
            for o in frames:
                if o is not d and abs(o.extra["sheet_pos"][1] - ex["sheet_pos"][1]) < CELL_H + 1:
                    oa, ob = span(o, o.extra.get("frame_dx", 0.0))
                    cands += [round(b0 - oa + 1.2, 2), round(a0 - ob - 1.2, 2)]
        if rac:  # 平移到让开 Ra 区域：正数左移
            for o in frames:
                if o is d:
                    continue
                oa, ob = span(o, o.extra.get("frame_dx", 0.0))
                for x0, _, x1, _ in ra_box(d, 0.0):
                    cands += [round(x1 - oa + 0.6, 2), round(x0 - ob - 0.6, 2)]
                for x0, _, x1, _ in ra_box(o, o.extra.get("frame_dx", 0.0)):
                    cands += [round(b0 - x0 + 0.6, 2), round(a0 - x1 - 0.6, 2)]
        if thru:  # 移到穿过的引线左侧 / 右侧
            y_ = ex["sheet_pos"][1]
            for o in frames:
                if o is not d and o.extra["sheet_pos"][1] > y_ + 1:
                    lx_ = o.extra["elbow"]["x_leader"] if o.extra.get("elbow") else o.extra["sheet_pos"][0]
                    if a0 - 0.5 <= lx_ <= b0 + 0.5:
                        cands += [round(b0 - (lx_ - 0.8), 2), round(a0 - (lx_ + 0.8), 2)]
        ra_ = next((r for r in plan.dims if r.kind == "roughness" and (r.extra or {}).get("on_frame") == d.ref[5:]
                    and "sheet_at" in (r.extra or {})), None)
        ra_r = (ra_.extra["sheet_at"][0] + 5.7 + len(ra_.text) * 1.8) if ra_ is not None else b0
        ra_l = (ra_.extra["sheet_at"][0] - 2.6) if ra_ is not None else a0
        for lo, hi in up_x:
            if min(a0, ra_l) - 0.3 < hi and lo < max(b0, ra_r) + 0.1:
                cands += [round(max(b0, ra_r) - (lo - 0.2), 2), round(min(a0, ra_l) - (hi + 0.3), 2)]  # 移到直径线（连文字）左侧 / 右侧
        ok = [c for c in cands if -2.5 <= c <= tot - 4.0 and span(d, c)[1] <= lim and span(d, c)[0] >= 12
              and not clash_other(d, c) and not ra_clash(d, c) and not hits_dia(d, c) and not leader_through(d, c)]
        if not ok and need_r:  # 右端出框：在可平移范围内找不穿引线的位置
            ok = [c for c in (cands[0] + 0.5 * k for k in range(1, 30))
                  if c <= tot - 4.0 and span(d, c)[0] >= 12 and not clash_other(d, c) and not ra_clash(d, c) and not hits_dia(d, c)
                  and not leader_through(d, c)][:1]
        if not ok and not need_r and _frame_leader_move(plan, p, d, fv, up_x, frames, span,
                                                          lambda d_, c_: clash_other(d_, c_) or ra_clash(d_, c_), hits_dia,
                                                         leader_through, lim, tot):
            return "moved"  # 引线连同框格在本轴段内挪到直径线另一侧（已改写）
        if ok:
            return ("dx", min(ok, key=abs))
        if not last:
            return "fail"
        if need_r:
            c = cands[0]
            if clash_other(d, c) or leader_through(d, c):
                return "xh"
            return ("dx", c)
        return "clear"

    for d in frames:
        ex = d.extra
        res = "fail"
        # 折线引线的框格（轴肩跳动）引线随后还会被 _shaft_gtol_leader_dodge 重排：只按连文字一级
        for k_, lvl in enumerate((up_txt,) if ex.get("elbow") else (up_txt, up_line)):
            up_x[:] = lvl
            res = attempt(d, k_ == 1 or ex.get("elbow"))
            if res != "fail":
                break
        up_x[:] = up_txt
        if res == "xh":
            plan._xh_bad = True  # A4 时由 plan_shaft_drawing 换 A3 重排
            continue
        if not isinstance(res, tuple):
            continue
        dx = res[1]
        if abs(dx) < 1e-6:
            continue
        d.extra = {**ex, "frame_dx": dx}
        for r in plan.dims:  # 框格上方的 Ra（on_frame = 该框格的 key）
            er = r.extra or {}
            if r.kind == "roughness" and er.get("on_frame") == d.ref[5:] and "sheet_at" in er:
                at = (round(er["sheet_at"][0] - dx, 2), er["sheet_at"][1])
                r.extra = {**er, "sheet_at": at, "sheet_pos": at}
    for d in frames:  # 平移后 Ra（√ 左臂）仍伸进相邻行框格：√ 尖端沿本框格顶边右移（仍立在框格上）
        a_, b_ = span(d, d.extra.get("frame_dx", 0.0))
        for r in plan.dims:
            er = r.extra or {}
            if not (r.kind == "roughness" and er.get("on_frame") == d.ref[5:] and "sheet_at" in er):
                continue
            rx, ry = er["sheet_at"]

            def bad_(sh):
                x0, x1 = rx + sh - 3.0, rx + sh + 5.7 + len(r.text) * 1.8
                return any(x0 < ob + 0.5 and oa - 0.5 < x1 and ry < o.extra["sheet_pos"][1] + 6.0 and o.extra["sheet_pos"][1] < ry + 8.0
                           for o in frames if o is not d for oa, ob in [span(o, o.extra.get("frame_dx", 0.0))])
            if not bad_(0.0):
                continue
            sh = next((k * 0.5 for k in range(1, 40) if rx + k * 0.5 <= b_ - 2.5 and not bad_(k * 0.5)), None)
            if sh is not None:
                at = (round(rx + sh, 2), ry)
                r.extra = {**er, "sheet_at": at, "sheet_pos": at}


def _detail_plan(p: ResolvedPart, front: "ViewPlan", v: "ViewPlan", Ltot: float, with_dims: bool,
                 others: list[Dim] | None = None) -> list[Dim]:
    """局部放大图：主视图上细实线圆 + 引线罗马数字（引向未被轴肩占据的一侧上方）；放大图内注槽宽 b（槽底下方）
    与槽深 h（自由侧，箭头在外，数字在尺寸线延长线上）。"""
    f = next(x for x in p.shaft_features if x["name"] == v.target)
    dt = v.detail
    zc, yc, rm = dt["zc"], dt["yc"], dt["rm"]
    sc = front.scale
    cx, cy, r = shaft_sx(front, Ltot, zc), front.origin_on_sheet[1] + yc * sc, rm * sc
    sz0, sz1 = p.step_z(f["step"])
    i = f["step"]
    d_next = p.shaft_steps[i + 1][1] if i + 1 < len(p.shaft_steps) else 0.0
    gap_r = 3.0 if f.get("type") == "circlip" else 1e-6  # 挡圈槽离轴肩留 1 mm 承载边：仍算贴着轴肩
    shoulder_right = sz1 - f["z1"] < gap_r and d_next > f["d"]
    sx = -1 if shoulder_right else 1  # 自由侧方向（−1 = 左）
    k = 0.7071
    # 标号避开主视图上方的竖线（键槽/环槽等定位尺寸的界线、轴肩线）：引线长 5/9/13 mm，自由侧优先
    vlines = [shaft_sx(front, Ltot, z) for d in (others or []) if d.view == "front" and d.kind == "linear"
              and d.axis == "z" and d.at is not None for z in d.at]
    for d in others or []:  # 向上伸出轮廓的直径线（偏差写全的长文字）会穿过上方标号
        if d.view == "front" and d.kind == "diameter" and d.ref.startswith("step"):
            j = int(d.ref[4:].split("_")[0])
            if shaft_dia_overflow(p, j, sc, d.text) == "up":
                vlines.append(shaft_sx(front, Ltot, shaft_dia_z(p, j, sc)))
    if p.geotols:  # 几何公差框格的竖引线（框格行 → 轮廓）
        vlines += [shaft_sx(front, Ltot, z) for z, _ in shaft_gtol_layout(p, sc).values()]
    tw_l = text_width(v.label, 3.5)
    y_top_ = front.origin_on_sheet[1] + max(dd for _, dd in p.shaft_steps) / 2 * sc
    hrows = []  # 上方键槽/环槽/孔深定位尺寸的尺寸线（与 shaft_dim_sheet 同一行高）：引线与标号不压
    for d in others or []:
        if d.view == "front" and d.kind == "linear" and d.axis == "z" and d.at is not None \
                and not d.ref.startswith(("step", "overall")):
            xa_, xb_ = sorted(shaft_sx(front, Ltot, z) for z in d.at)
            y_ = y_top_ + 14 - TRACK_DY * (d.extra or {}).get("track", 0)
            hrows.append((xa_, y_ - 0.4, xb_, y_ + 0.4))
    prev = []  # 已放好的别的局部放大图标号：(引线, 字框)
    for v2 in getattr(front, "_detail_peers", []):
        dt2 = getattr(v2, "detail", None) or {}
        if v2 is not v and "label_at" in dt2:
            lx2, ly2 = dt2["label_at"]
            prev.append((tuple(map(tuple, dt2["leader"])), (lx2 - 0.5, ly2 - 1, lx2 + text_width(v2.label, 3.5) + 0.5, ly2 + 4.5)))
    best = None
    for n_, (sg, L_) in enumerate([(sx, 5), (sx, 9), (sx, 13), (-sx, 5), (-sx, 9), (sx, 17), (-sx, 13)]):
        b_ = (cx + sg * (r + L_) * k, cy + (r + L_) * k)
        lx = b_[0] + sg * 1.2 + (0 if sg > 0 else -tw_l)
        hit = sum(1 for x in vlines if lx - 0.6 <= x <= lx + tw_l + 0.6)
        if p.shaft_chamfer:  # 轴端倒角引出（"2×C"，自左端面向左上方斜引）：标号不进左端外侧
            xe0 = shaft_sx(front, Ltot, 0.0)
            hit += 2 * (lx < xe0 + 2 and lx + tw_l > xe0 - 30)
        a0_ = (cx + sg * r * k, cy + r * k)
        mybox = (lx - 0.5, b_[1] - 2.2, lx + tw_l + 0.5, b_[1] + 3.3)
        wh_ = getattr(front, "_sheet_wh", None)
        if wh_ and (mybox[0] < 7 or mybox[2] > wh_[0] - 7 or mybox[3] > wh_[1] - 7):  # 标号伸出图框（框线 5 mm、留 2 mm）
            hit += 100
        hit += sum(_seg_box(a0_, b_, hb) + (_box_hit(mybox, hb) > 0) for hb in hrows)
        for (la, lb_), bx2 in prev:  # 与别的标号：引线穿字、字压字、引线相交
            hit += 3 * (_seg_box(a0_, b_, bx2) + _seg_box(la, lb_, mybox) + (_box_hit(mybox, bx2) > 0) + _seg_cross(a0_, b_, la, lb_))
        if best is None or (hit, n_) < best[0]:
            best = ((hit, n_), sg, b_, lx)
    _, sg, b, lx = best
    a = (cx + sg * r * k, cy + r * k)
    dt.update({"circle": (round(cx, 2), round(cy, 2), round(r, 2)), "leader": [(round(a[0], 2), round(a[1], 2)), (round(b[0], 2), round(b[1], 2))],
               "label_at": (round(lx, 2), round(b[1] - 1.2, 2)),
               "free_side": sx})
    if not with_dims:
        return []
    S = detail_sheet(v)
    h = (f["d"] - f["d2"]) / 2
    y2 = f["d2"] / 2
    (xa, ya), (xb, _) = S(f["z0"], y2), S(f["z1"], y2)
    ys = S(zc, yc)[1]
    tw_w = text_width(f"{f['width']:g}", 3.5)
    w_fits = xb - xa >= tw_w + 2
    # 放不下：箭头在外，数字移到槽深尺寸（自由侧）的另一侧
    wx = (xa + xb) / 2 if w_fits else ((xa - 4 - tw_w / 2) if sx > 0 else (xb + 4 + tw_w / 2))
    # 尺寸线在槽底下 7 mm；放大图小（区域圆半径小）、数字压到材料侧波浪线（区域圆周 ±0.5）时移到波浪线之下
    yw_ = ya - 7
    xd_, yd_ = v.origin_on_sheet
    rs_ = v.size_mm[1] / 2
    bx_ = (wx - tw_w / 2, yw_ - 0.7, wx + tw_w / 2, yw_ + 2.8)
    near_ = (max(bx_[0] - xd_, 0.0, xd_ - bx_[2]) ** 2 + max(bx_[1] - yd_, 0.0, yd_ - bx_[3]) ** 2) ** 0.5
    far_ = (max(abs(bx_[0] - xd_), abs(bx_[2] - xd_)) ** 2 + max(abs(bx_[1] - yd_), abs(bx_[3] - yd_)) ** 2) ** 0.5
    if near_ - 0.6 < rs_ < far_ + 0.6:
        yw_ = yd_ - rs_ - 4.5
    out = [Dim("detail", "linear", "z", f["width"], f"{f['width']:g}", f"{f['name']}_w", None, {
        "detail": v.label, "sheet_pts": [(round(xa, 2), round(ya, 2)), (round(xb, 2), round(ya, 2))],
        "sheet_pos": (round(wx, 2), round(yw_, 2)),
        "orient": "h", "below": True, "arrows_out": not w_fits,
        "pick_pts": [(round(xa, 2), round((ya + ys) / 2, 2)), (round(xb, 2), round((ya + ys) / 2, 2))]})]
    zf = f["z0"] if sx < 0 else f["z1"]  # 自由侧槽壁
    xf = S(zf, y2)[0]
    xl = xf + sx * 6
    twh = text_width(f"{h:g}", 3.5)
    yh = (ya - 4 - twh / 2) if f.get("type") == "circlip" and sx < 0 else (ys + 4 + twh / 2)
    if f.get("type") == "circlip" and sx < 0:  # 向下写碰到放大图的波浪边界（放大比例小、槽浅）：数字贴近箭头
        xd_, yd_ = v.origin_on_sheet
        rw_ = v.size_mm[0] / 2
        dxw = abs(xl - 1 - xd_)
        if dxw < rw_ and yh - twh / 2 < yd_ - (rw_ * rw_ - dxw * dxw) ** 0.5 + 1.0:
            yh = ya - 1.5 - twh / 2
    out.append(Dim("detail", "linear", "y", h, f"{h:g}", f"{f['name']}_h", None, {
        "detail": v.label, "sheet_pts": [(round(xf, 2), round(ya, 2)), (round(xf, 2), round(ys, 2))],
        # 挡圈槽自由侧在左（定位尺寸行在其上方）：槽深数字写在尺寸线向下的延长线上（本段材料内）
        "sheet_pos": (round(xl, 2), round(yh, 2)), "orient": "v", "small": True,
        "pick_pts": [(round((xa + xb) / 2, 2), round(ya, 2)), (round(xf + sx * 3, 2), round(ys, 2))]}))
    if f["type"] == "circlip":  # 定位尺寸：轴段起点端面 → 槽左壁，注在外圆上方
        d_prev = p.shaft_steps[i - 1][1] if i > 0 else 0.0
        xs0 = S(sz0, yc)[0]
        xg = S(f["z0"], yc)[0]
        yp = ys + 7
        tw = text_width(f"{f['offset']:g}", 3.5)
        fits = xg - xs0 >= tw + 2
        tx = (xs0 + xg) / 2 if fits else xs0 - 4 - tw / 2
        lo, hi = sorted((d_prev / 2, f["d"] / 2))
        y_face = (hi + lo) / 2 if d_prev > f["d"] else max(lo + (p.shaft_chamfer if i == 0 else 0) + 0.3, yc - 0.6 * rm, (hi + lo) / 2)
        y_face = min(y_face, yc + 0.6 * rm)
        out.append(Dim("detail", "linear", "z", f["offset"], f"{f['offset']:g}", f"{f['name']}_pos", None, {
            "detail": v.label, "sheet_pts": [(round(xs0, 2), round(ys, 2)), (round(xg, 2), round(ys, 2))],
            "sheet_pos": (round(tx, 2), round(yp, 2)), "orient": "h", "above": True, "arrows_out": not fits,
            "pick_pts": [(round(xs0, 2), round(S(sz0, y_face)[1], 2)), (round(xg, 2), round((ya + ys) / 2, 2))]}))
    return out


def _detail_title_retry(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """局部放大图上方图名（罗马数字 + 比例，预览画、CAD 用原生标注）出图检查被线压（如向下伸出的直径尺寸线正好经过）：
    图名在 ±8 mm 内左右平移（由近及远），严格变好才改 v.detail["title_dx"]。"""
    from ..render_svg import render
    dets = [v for v in plan.views if v.type == "detail" and v.detail is not None]
    if not dets:
        return

    def score():
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6, []
        allc = out["crossings"] + [c for pair in out["collisions"] for c in pair]
        return 10 * (len(out["crossings"]) + len(out["collisions"])) + len(out.get("dash_crossings") or []), allc
    for v in dets:
        n0, allc = score()
        if not any(c in (v.label, scale_label(v.scale)) for c in allc):
            continue
        best = (n0, 0.0)
        for dx in (1.5, -1.5, 3.0, -3.0, 5.0, -5.0, 8.0, -8.0):
            v.detail = {**v.detail, "title_dx": dx}
            n, _ = score()
            if n < best[0]:
                best = (n, dx)
                if n == 0:
                    break
        v.detail = {**v.detail, "title_dx": best[1]}


def _detail_shift_retry(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """局部放大图内的尺寸（槽宽、槽深，界线外的数字向外伸）或图名出图检查被压：断面行里视图间距按视图本体排，
    没算左右伸出的尺寸带。放大图横向平移（±6…±30 mm，不碰别的视图、不出图框），重算放大图内尺寸，
    主视图上的圆/标号不变；逐个出图检查，严格变好才改。"""
    fv = next((v for v in plan.views if v.type == "front"), None)
    if fv is None:
        return
    from ..render_svg import render

    def score():
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6, []
        allc = out["crossings"] + [c for pair in out["collisions"] for c in pair]
        return 10 * (len(out["crossings"]) + len(out["collisions"])) + len(out.get("dash_crossings") or []), allc
    Ltot = p.bbox.zmax - p.bbox.zmin
    W = plan.sheet_size[0]
    for v in [v for v in plan.views if v.type == "detail" and v.detail is not None]:
        own = [d for d in plan.dims if d.view == "detail" and (d.extra or {}).get("detail") == v.label]
        n0, allc = score()
        if n0 == 0:
            return
        if not any(c in [d.text for d in own] + [v.label, scale_label(v.scale)] for c in allc):
            continue
        w, h = v.size_mm
        x0, y0 = v.origin_on_sheet
        keep_dt, keep_dims = dict(v.detail), list(plan.dims)
        others = [d for d in plan.dims if d not in own]
        best = (n0, None)
        for dx in (6, -6, 12, -12, 18, -18, 24, -24, 30, -30):
            nx = x0 + dx
            if nx - w / 2 < MARGIN + 12 or nx + w / 2 > W - MARGIN - 12:
                continue
            nb = (nx - w / 2 - 4, y0 - h / 2 - 4, nx + w / 2 + 4, y0 + h / 2 + 14)
            if any(_box_hit(nb, _view_box(o)) > 0 for o in plan.views if o is not v and o is not fv and _view_box(o)):
                continue
            v.origin_on_sheet = (round(nx, 2), y0)
            new = _detail_plan(p, fv, v, Ltot, True, others)
            v.detail = dict(keep_dt)  # 主视图上的圆/标号（可能已被重排）保持
            plan.dims[:] = others + new
            n, _ = score()
            if n < best[0]:
                best = (n, (v.origin_on_sheet, list(plan.dims)))
                if n == 0:
                    break
        if best[1] is not None:
            v.origin_on_sheet, plan.dims[:] = best[1][0], best[1][1]
        else:
            v.origin_on_sheet, plan.dims[:] = (x0, y0), keep_dims
        v.detail = keep_dt
        if best[0] == 0:
            continue
        for d in plan.dims:  # 槽深数字写在向下延长线上碰到放大图波浪边界（放大比例小）：改写在向上的延长线上
            ex = d.extra or {}
            if d.view == "detail" and ex.get("detail") == v.label and ex.get("small") and d.ref.endswith("_h"):
                (_, ya_), (_, yb_) = ex["sheet_pts"]
                tw_ = text_width(d.text, 3.5)
                px_, py_ = ex["sheet_pos"]
                alt = round(max(ya_, yb_) + 4 + tw_ / 2, 2) if py_ < min(ya_, yb_) else round(min(ya_, yb_) - 4 - tw_ / 2, 2)
                d.extra = {**ex, "sheet_pos": (px_, alt)}
                n, _ = score()
                if n < best[0]:
                    best = (n, None)
                else:
                    d.extra = ex


def _shaft_frame_retry(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """主视图框格（引线落到轮廓/轴肩）出图检查仍被线压、或压了别人：沿框格行平移（引线留在框格内，frame_dx），
    框格上方的 Ra 随之平移。先用当前出图图元几何预筛（框格与 Ra 占位被别的线穿过、压字），只对最好的几个出图检查，严格变好才改。"""
    fv = next((v for v in plan.views if v.type == "front"), None)
    if fv is None:
        return
    from ..render_gdt import CELL_H, _widths
    from ..render_svg import _seg_hits_box, render

    def score():
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6, []
        allc = out["crossings"] + out["collisions"]
        return 10 * len(allc) + len(out.get("dash_crossings") or []), allc

    best, cs = score()
    if best == 0:
        return
    W_ = plan.sheet_size[0]
    flat = " ".join(c if isinstance(c, str) else " ".join(map(str, c)) for c in cs)
    for d in plan.dims:
        ex = d.extra or {}
        if d.view != "front" or d.kind != "gtol" or "cells" not in ex or "sheet_pos" not in ex or ex.get("attach") \
                or ex.get("section") or (tuple(ex.get("normal", (0, 1))) != (0, 1) and not ex.get("elbow")):
            continue
        ras = [r for r in plan.dims if r.kind == "roughness" and (r.extra or {}).get("on_frame") == d.ref[5:]
               and "sheet_at" in r.extra]
        if not any(str(c) in flat for c in ex["cells"][1:2]) and not any(r.text in flat for r in ras):
            continue  # 公差值或框格上的 Ra 被压/压别人
        tot = sum(_widths(ex["cells"]))
        lx = ex["elbow"]["x_leader"] if ex.get("elbow") else ex["sheet_pos"][0]
        y0 = ex["sheet_pos"][1]
        dx0 = ex.get("frame_dx", 0.0) or 0.0
        sv0 = getattr(render, "_last", None)
        old_box = (lx - 3.5 - dx0 - 0.3, y0 - 0.3, lx - 3.5 - dx0 + tot + 0.3, y0 + CELL_H + 0.3)
        ra_box = [(r.extra["sheet_at"][0] - 3.0, y0 + CELL_H, r.extra["sheet_at"][0] + 22.0, y0 + CELL_H + 9.0) for r in ras]

        def own(q):  # 本框格（及其 Ra）自己的线、本引线
            if abs(q[0] - lx) < 1e-3 and abs(q[2] - lx) < 1e-3:
                return True
            for b in [old_box, *ra_box]:
                if b[0] <= min(q[0], q[2]) and max(q[0], q[2]) <= b[2] and b[1] <= min(q[1], q[3]) and max(q[1], q[3]) <= b[3]:
                    return True
            return False

        def pre(dx):
            x0 = lx - 3.5 - dx
            if x0 < 7 or x0 + tot > W_ - 7:
                return 10 ** 6
            boxes = [(x0, y0, x0 + tot, y0 + CELL_H)] + [(b[0] - (dx - dx0), b[1], b[2] - (dx - dx0), b[3]) for b in ra_box]
            n = 0
            if sv0 is not None:
                for bx in boxes:
                    n += sum(_seg_hits_box(*q, bx[0] + 0.3, bx[1] + 0.3, bx[2] - 0.3, bx[3] - 0.3)
                             for q in sv0.leaders + sv0.outlines + sv0.thins if not own(q))
            return n

        cands = [round(-2.5 + 0.5 * k, 2) for k in range(int((tot - 4.0 + 2.5) / 0.5) + 1)]
        cands = sorted((c for c in cands if abs(c - dx0) > 0.25), key=lambda c: (pre(c), abs(c - dx0)))[:4]
        orig_d, orig_r = dict(ex), [dict(r.extra) for r in ras]
        found = None
        for c in cands:
            d.extra = {**orig_d, "frame_dx": c}
            for r, er in zip(ras, orig_r):
                at = (round(er["sheet_at"][0] - (c - dx0), 2), er["sheet_at"][1])
                r.extra = {**er, "sheet_at": at, "sheet_pos": at}
            n, cs_n = score()
            if n < best:
                best, cs, found = n, cs_n, (dict(d.extra), [dict(r.extra) for r in ras])
                if n == 0:
                    break
        if found:
            d.extra = found[0]
            for r, er in zip(ras, found[1]):
                r.extra = er
        else:
            d.extra = orig_d
            for r, er in zip(ras, orig_r):
                r.extra = er
        if best == 0:
            return
        flat = " ".join(c if isinstance(c, str) else " ".join(map(str, c)) for c in cs)


def _shaft_elbow_frame_retry(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """轴肩端面框格（小端一侧水平引线 + 竖段上到框格行）出图检查仍压字（短轴承位：竖段与框格都压着抬高的直径文字，
    往右让又穿过圆柱度框格）：竖段在小端轴段内换位置、框格沿行平移、框格行可上抬（越过抬高的文字），框格上的 Ra 随之移动。
    先用当前出图图元几何预筛（框格压线压字、竖段穿字、穿别的框格重罚），只对最好的几个出图检查，严格变好才改。"""
    fv = next((v for v in plan.views if v.type == "front"), None)
    if fv is None:
        return
    from ..render_gdt import CELL_H, _widths
    from ..render_svg import _seg_hits_box, render

    def score():
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6, []
        allc = out["crossings"] + out["collisions"]
        return 10 * len(allc) + len(out.get("dash_crossings") or []), allc

    best, cs = score()
    if best == 0:
        return
    W_, H_ = plan.sheet_size
    for d in plan.dims:
        ex = d.extra or {}
        e = ex.get("elbow")
        if d.view != "front" or d.kind != "gtol" or not e or "cells" not in ex or "sheet_pos" not in ex or "shoulder" not in ex:
            continue
        flat = " ".join(c if isinstance(c, str) else " ".join(map(str, c)) for c in cs)
        ras = [r for r in plan.dims if r.kind == "roughness" and (r.extra or {}).get("on_frame") == d.ref[5:]
               and "sheet_at" in r.extra]
        if not any(str(c) in flat for c in ex["cells"][:2]) and not any(r.text in flat for r in ras):
            k_ = plan.dims.index(d)  # 冲突里没提到它：竖段穿过别人的字时冲突里只有对方——去掉它冲突是否减少
            plan.dims.pop(k_)
            n_wo, _ = score()
            plan.dims.insert(k_, d)
            if n_wo >= best:
                continue
            best, cs = score()  # 恢复当前出图图元（预筛用 render._last）
        sv0 = getattr(render, "_last", None)
        if sv0 is None:
            continue
        lx, ey, xf = e["x_leader"], e["y"], e["x_face"]
        py = ex["sheet_pos"][1]
        sg = 1 if lx > xf else -1
        i = int(ex["shoulder"])
        da, db = p.shaft_steps[i][1], p.shaft_steps[i + 1][1]
        Ls = p.shaft_steps[i if da < db else i + 1][0] * fv.scale
        Lx, j_ = Ls / fv.scale, (i - 1 if da < db else i + 2)  # 同 shaft_gtol_layout：更远的细轴段都在折线下方时竖段可继续外移
        while 0 <= j_ < len(p.shaft_steps) and p.shaft_steps[j_][1] / 2 < (da + db) / 4 - 1.0:
            Lx += p.shaft_steps[j_][0]
            j_ += -1 if da < db else 1
        Lx = min(Lx * fv.scale, 32.0)  # 图纸 mm（布局最远取 30 mm）
        tot = sum(_widths(ex["cells"]))
        dx0 = ex.get("frame_dx", 0.0) or 0.0
        f0 = lx - 3.5 - dx0
        own_box = (f0 - 0.3, py - 0.3, f0 + tot + 0.3, py + CELL_H + 0.3)
        ra_box = [(r.extra["sheet_at"][0] - 3.0, py + CELL_H, r.extra["sheet_at"][0] + 22.0, py + CELL_H + 9.0) for r in ras]
        inside = lambda q, b: b[0] <= min(q[0], q[2]) and max(q[0], q[2]) <= b[2] and b[1] <= min(q[1], q[3]) \
            and max(q[1], q[3]) <= b[3]  # noqa: E731
        own_t = lambda t, b: any(inside((b[0], b[1], b[2], b[3]), ob) for ob in [own_box, *ra_box])  # noqa: E731
        segs = [q for q in sv0.leaders + sv0.outlines + sv0.thins
                if not (abs(q[0] - lx) < 1e-3 and abs(q[2] - lx) < 1e-3)
                and not (abs(q[1] - ey) < 1e-3 and abs(q[3] - ey) < 1e-3)
                and not any(inside(q, ob) for ob in [own_box, *ra_box])]
        texts = [b for t, b in sv0.texts if not own_t(t, b)]
        frames = []
        for o in plan.dims:
            eo = o.extra or {}
            if o is not d and o.kind == "gtol" and o.view == "front" and "sheet_pos" in eo and "cells" in eo:
                fx = gtol_frame_pos(eo)[0] - 3.5
                frames.append((fx, eo["sheet_pos"][1], fx + sum(_widths(eo["cells"])), eo["sheet_pos"][1] + CELL_H))

        def hit_box(b, pad=0.3):
            n = sum(_seg_hits_box(*q, b[0] + pad, b[1] + pad, b[2] - pad, b[3] - pad) for q in segs)
            n += sum(1 for t in texts if t[0] < b[2] and b[0] < t[2] and t[1] < b[3] and b[1] < t[3])
            return n + 5 * sum(1 for f in frames if f[0] < b[2] and b[0] < f[2] and f[1] < b[3] and b[1] < f[3])

        def pre(x_, f_, y_):
            if f_ < 7 or f_ + tot > W_ - 7 or y_ + CELL_H + (9.0 if ras else 0.0) > H_ - 7:
                return 10 ** 6
            n = hit_box((f_, y_, f_ + tot, y_ + CELL_H))
            n += sum(hit_box((b[0] + f_ - f0, b[1] + y_ - py, b[2] + f_ - f0, b[3] + y_ - py)) for b in ra_box)
            n += 2 * sum(1 for t in texts if _seg_hits_box(x_, ey, x_, y_, t[0] + 0.4, t[1] + 0.4, t[2] - 0.4, t[3] - 0.4))
            n += 5 * sum(1 for f in frames if _seg_hits_box(x_, ey, x_, y_, f[0] - 0.3, f[1] - 0.3, f[2] + 0.3, f[3] + 0.3))
            n += 2 * sum(1 for t in texts if _seg_hits_box(min(x_, xf), ey, max(x_, xf), ey, t[0] + 0.4, t[1] + 0.4,
                                                           t[2] - 0.4, t[3] - 0.4))
            return n

        xs = [round(xf + sg * (2.0 + 0.5 * k), 2) for k in range(int(max(0.0, Ls - 2.5) / 0.5) + 1)]
        if abs(lx - xf) > Ls - 2.0:  # 竖段原本就在更远的细轴段上方：那一带也试（步长 1 mm，控制预筛量）
            xs += [round(xf + sg * x_, 2) for x_ in range(int(max(2.0, Ls - 2.0)) + 1, int(Lx - 2.0) + 1)]
        ys = [round(py + 1.0 * k, 2) for k in range(0, 31)]
        cands = []
        for x_ in xs:
            for y_ in ys:
                for k in range(int((tot - 3.0) / 0.5) + 1):
                    f_ = x_ - 1.5 - 0.5 * k
                    cands.append((pre(x_, f_, y_), abs(y_ - py), abs(x_ - lx) + 0.2 * abs(f_ - f0), x_, f_, y_))
        cands.sort()
        orig_d, orig_r = dict(ex), [dict(r.extra) for r in ras]
        found = None
        for c in cands[:6]:
            if c[0] >= 10 ** 6:
                break
            _, _, _, x_, f_, y_ = c
            d.extra = {**orig_d, "elbow": {**e, "x_leader": x_}, "sheet_pos": (x_, y_), "frame_dx": round(x_ - 3.5 - f_, 2)}
            for r, er in zip(ras, orig_r):
                at = (round(er["sheet_at"][0] + f_ - f0, 2), round(er["sheet_at"][1] + y_ - py, 2))
                r.extra = {**er, "sheet_at": at, "sheet_pos": at}
            n, cs_n = score()
            if n < best:
                best, cs, found = n, cs_n, (dict(d.extra), [dict(r.extra) for r in ras])
                if n == 0:
                    break
        if found:
            d.extra = found[0]
            for r, er in zip(ras, found[1]):
                r.extra = er
        else:
            d.extra = orig_d
            for r, er in zip(ras, orig_r):
                r.extra = er
        if best == 0:
            return


def _cut_off_leaders(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """框格竖引线与键槽剖切符号的粗短画重合（检查不算相交，但叠在一起分不清）：剖切位置在键槽平直段内挪开 ≥ 2 mm，
    出图检查不变差才改（断面形状不变）。"""
    fv = next((v for v in plan.views if v.type == "front"), None)
    if fv is None:
        return
    xls = [((d.extra or {}).get("elbow") or {}).get("x_leader", (d.extra or {}).get("sheet_at", (None,))[0])
           for d in plan.dims if d.view == "front" and d.kind == "gtol" and "sheet_at" in (d.extra or {})]
    xls = [x for x in xls if x is not None]
    secs = [v for v in plan.views if v.type == "section" and v.cut_z is not None]
    if not xls or not secs:
        return
    X = lambda z: shaft_sx(fv, None, z)  # noqa: E731
    from ..render_svg import render

    def score():
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6
        return 10 * len(out["crossings"] + out["collisions"]) + len(out.get("dash_crossings") or [])
    for v in secs:
        if not any(abs(X(v.cut_z) - x) < 1.2 for x in xls):
            continue
        f = next((g for g in p.shaft_features if g["name"] == v.target and g["kind"] == "keyway"), None)
        if f is None:
            continue
        a, b = f["z0"] + f["width"] / 2 + 1.0, f["z1"] - f["width"] / 2 - 1.0
        if b <= a:
            continue
        orig, n0 = v.cut_z, score()
        cands = sorted((a + (b - a) * k / 20 for k in range(21)), key=lambda z: abs(z - orig))
        for z in cands:
            if any(abs(X(z) - x) < 2.0 for x in xls):
                continue
            v.cut_z = round(z, 4)
            if score() <= n0:
                break
        else:
            v.cut_z = orig
    plan._sec_z = [v.cut_z for v in plan.views if v.type == "section" and v.cut_z is not None]


def _shaft_frame_leader_retry(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """轴段框格（竖引线落到轮廓上）的竖引线出图检查仍穿过别的文字（上方尺寸行里两特征之间的间隔尺寸数字等，排行时没算）：
    框格不动，引线在本轴段与框格宽度内每 0.5 mm 试一次（由近及远），严格变好才改（frame_dx 同步，见 gtol_frame_pos）。"""
    fv = next((v for v in plan.views if v.type == "front"), None)
    if fv is None:
        return
    from ..render_gdt import _widths
    from ..render_svg import render

    def score():
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6
        return 10 * len(out["crossings"] + out["collisions"]) + len(out.get("dash_crossings") or [])
    n0 = score()
    if n0 == 0:
        return
    sc = fv.scale
    for d in plan.dims:
        ex = d.extra or {}
        if not (d.view == "front" and d.kind == "gtol" and "@step:" in d.ref and "sheet_at" in ex and "sheet_pos" in ex
                and not ex.get("elbow") and tuple(ex.get("normal", (0, 1))) == (0, 1)):
            continue
        (ax, ay), (_, py) = ex["sheet_at"], ex["sheet_pos"]
        sv = getattr(render, "_last", None)
        if sv is None or not any(b[0] < ax < b[2] and b[1] < py and ay < b[3] for t, b in sv.texts):
            continue  # 竖引线没穿过文字
        g = next((g for g in p.geotols if f"gtol:{g['type']}@{g['target']}" == d.ref), None)
        if g is None:
            continue
        i = int(d.ref.split("@step:")[1])
        xa, xb = sorted(shaft_sx(fv, None, z_) for z_ in p.step_z(i))
        w = sum(_widths([g["symbol"], g["zone"], *g["datums"]]))
        dx = ex.get("frame_dx", 0.0)
        f0 = ax - 3.5 - dx  # 框格左端（不动）
        others = [(o.extra.get("elbow") or {}).get("x_leader", o.extra["sheet_at"][0]) for o in plan.dims
                  if o is not d and o.view == "front" and o.kind == "gtol" and "sheet_at" in (o.extra or {})]
        cands = sorted((x_ for x_ in (xa + 1.5 + k * 0.5 for k in range(int(max(0.0, xb - xa - 3.0) / 0.5) + 1))
                        if f0 + 1.5 <= x_ <= f0 + w - 1.5 and abs(x_ - ax) > 0.25
                        and all(abs(x_ - o_) >= 2.0 for o_ in others)), key=lambda x_: abs(x_ - ax))
        orig = dict(ex)
        best = (n0, orig)
        for x_ in cands:
            d.extra = {**orig, "sheet_at": (round(x_, 2), ay), "sheet_pos": (round(x_, 2), py),
                       "frame_dx": round(dx + x_ - ax, 2)}
            n = score()
            if n < best[0]:
                best = (n, dict(d.extra))
                if n == 0:
                    break
        d.extra = best[1]
        n0 = best[0]
        if n0 == 0:
            return


def _shaft_frame_clear_leader(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """直径引出线（孔作基准时必须引出，引线要穿过框格行）仍穿过某个几何公差框格或其上方的 Ra：
    框格水平平移（frame_dx，竖引线仍须落在框格内），框格上的 Ra 随之平移，由近及远试，
    引线让开、且出图检查不变差才改。"""
    from ..render_gdt import _widths
    from ..render_svg import render
    segs = []
    for d in plan.dims:
        lb = (d.extra or {}).get("dia_leader")
        if d.view == "front" and lb:
            segs.append((*lb["anchor"], *lb["elbow"]))
    if not segs:
        return

    def score():
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6
        return 10 * (len(out["crossings"]) + len(out["collisions"])) + len(out.get("dash_crossings") or [])

    def ras(d):
        return [r for r in plan.dims if r.kind == "roughness" and (r.extra or {}).get("on_frame") == d.ref[5:]
                and "sheet_at" in (r.extra or {})]

    def boxes(d):
        ex = d.extra
        x0 = gtol_frame_pos(ex)[0] - 3.5
        out = [(x0 - 0.5, ex["sheet_pos"][1] - 0.5, x0 + sum(_widths(ex["cells"])) + 0.5, ex["sheet_pos"][1] + 6.5)]
        for r in ras(d):
            rx, ry = r.extra["sheet_at"]
            out.append((rx - 3, ry, rx + 8 + len(r.text) * 2.0, ry + 9))
        return out

    def hit(d):
        return sum(_seg_box((q[0], q[1]), (q[2], q[3]), b) for b in boxes(d) for q in segs)

    def set_dx(d, dx):
        old = d.extra.get("frame_dx", 0.0) or 0.0
        d.extra = {**d.extra, "frame_dx": round(dx, 2)}
        for r in ras(d):
            er = r.extra
            at = (round(er["sheet_at"][0] - (dx - old), 2), er["sheet_at"][1])
            r.extra = {**er, "sheet_at": at, "sheet_pos": at}

    base = None
    for d in plan.dims:
        ex = d.extra or {}
        if not (d.view == "front" and d.kind == "gtol" and "sheet_pos" in ex and "cells" in ex) or ex.get("elbow"):
            continue
        if not hit(d):
            continue
        if base is None:
            base = score()
        W = sum(_widths(ex["cells"]))
        dx0 = ex.get("frame_dx", 0.0) or 0.0
        cands = sorted((-2.5 + k * 0.5 for k in range(int((W - 2.0) / 0.5) + 1)), key=lambda v: abs(v - dx0))
        done = False
        for dx in cands:
            if abs(dx - dx0) < 0.25:
                continue
            set_dx(d, dx)
            if hit(d):
                continue
            n = score()
            if n <= base:
                base, done = n, True
                break
        if not done:
            set_dx(d, dx0)
