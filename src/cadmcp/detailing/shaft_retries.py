"""轴类数字、引线、内孔粗糙度、剖切标记的重排。"""
from __future__ import annotations

import math

from ..ir.resolve import ResolvedPart
from .geometry import leader_segments, _seg_box, text_width
from .shaft_common import _cross_pen, _leader_outside_shaft, shaft_sx, unbreak_z


def _shaft_num_collision_retry(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """主视图水平尺寸数字出图检查仍互相压（各处避让分别挪过 text_x，彼此没对上，如短段数字挪到界线外、邻段数字又让基准往这边偏），
    或被引线穿过（内孔挡圈槽标注的长斜引线等）：这些数字逐个试：本段内每 0.5 mm、段外紧贴界线左/右（再外移 2 mm），由近及远，严格变好才改 text_x。"""
    from ..render_svg import render

    def score():
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6, []
        allc = out["crossings"] + out["collisions"]
        return 10 * len(allc) + len(out.get("dash_crossings") or []), allc
    n0, allc = score()
    if n0 == 0:
        return
    pairs = [c for c in allc if isinstance(c, tuple) and len(c) == 2 and all(isinstance(t, str) for t in c)]
    names = {t for c in pairs for t in c} | {c for c in allc if isinstance(c, str)}  # 互压的数字、被线穿过的数字
    ds = [d for d in plan.dims if d.view == "front" and d.kind == "linear" and d.text in names
          and (d.extra or {}).get("orient") == "h" and "sheet_pts" in (d.extra or {}) and "sheet_pos" in (d.extra or {})]
    vs = [d for d in plan.dims if d.view == "front" and d.kind in ("diameter", "linear") and d.text in names
          and (d.extra or {}).get("orient") == "v" and "sheet_pts" in (d.extra or {}) and "sheet_pos" in (d.extra or {})
          and not (d.extra or {}).get("leader") and not (d.extra or {}).get("dia_leader")]
    for d in vs:  # 竖直（直径）尺寸数字压上横孔圆等：沿尺寸线在两界线之间移
        ex = d.extra
        ya, yb = sorted(q[1] for q in ex["sheet_pts"])
        tw = text_width(d.text, 3.5)
        c0 = ex.get("text_y", ex["sheet_pos"][1])
        cands = sorted((ya + tw / 2 + 0.5 + k * 0.5 for k in range(int(max(0.0, yb - ya - tw - 1.0) / 0.5) + 1)),
                       key=lambda c: abs(c - c0))
        orig = dict(ex)
        best = (n0, orig)
        for c in cands:
            if abs(c - c0) <= 0.25:
                continue
            d.extra = {**orig, "text_y": round(c, 2)}
            n, _ = score()
            if n < best[0]:
                best = (n, dict(d.extra))
                if n == 0:
                    break
        d.extra = best[1]
        n0 = best[0]
        if n0 == 0:
            return
    for d in ds:
        ex = d.extra
        xa, xb = sorted(q[0] for q in ex["sheet_pts"])
        tw = text_width(d.text, 3.5)
        c0 = ex.get("text_x", ex["sheet_pos"][0])
        y = ex["sheet_pos"][1]
        inside = [xa + tw / 2 + 0.5 + k * 0.5 for k in range(int(max(0.0, xb - xa - tw - 1.0) / 0.5) + 1)]
        outside = [xa - tw / 2 - 1.2, xb + tw / 2 + 1.2, xa - tw / 2 - 3.2, xb + tw / 2 + 3.2]
        cands = sorted((c for c in inside + outside if abs(c - c0) > 0.25), key=lambda c: abs(c - c0))
        orig = dict(ex)
        best = (n0, orig)
        for c in cands:
            d.extra = {**orig, "text_x": round(c, 2), "sheet_pos": (round(c, 2), y)}
            n, _ = score()
            if n < best[0]:
                best = (n, dict(d.extra))
                if n == 0:
                    break
        d.extra = best[1]
        n0 = best[0]
        if n0 == 0:
            return
    n0 = _num_pair_push(plan, ds, n0, score)
    if n0 == 0:
        return
    _num_leader_joint(plan, p, ds, n0, score)


def _num_pair_push(plan: "DrawingPlan", ds: list, n0: int, score) -> int:
    """单挪数字仍压线时的联动：同一行三个短尺寸挤在一起（如键槽定位 6、横孔定位 12.5、退刀槽界线），
    数字往外多挪 1–16 mm 才离开界线（中间可隔着伸出的直径线），却又落到同行邻近数字上：把那个邻近数字再往同一方向推开，严格变好才保留。"""
    for d in ds:
        _, allc = score()
        if d.text not in {t for c in allc for t in ((c,) if isinstance(c, str) else c)}:
            continue
        ex = d.extra
        xa, xb = sorted(q[0] for q in ex["sheet_pts"])
        tw = text_width(d.text, 3.5)
        y = ex["sheet_pos"][1]
        orig = dict(ex)
        best = (n0, None)
        for sgn in (1, -1):
            for k in range(1, 17):
                c = xb + tw / 2 + 1.2 + k if sgn > 0 else xa - tw / 2 - 1.2 - k
                lo, hi = c - tw / 2 - 0.5, c + tw / 2 + 0.5
                os_ = [o for o in plan.dims if o is not d and o.view == "front" and o.kind == "linear"
                       and (o.extra or {}).get("orient") == "h" and "sheet_pos" in (o.extra or {})
                       and abs(o.extra["sheet_pos"][1] - y) < 0.5
                       and abs(o.extra.get("text_x", o.extra["sheet_pos"][0]) - c)
                       < (tw + text_width(o.text, 3.5)) / 2 + 0.5]
                if len(os_) > 1:
                    continue
                d.extra = {**orig, "text_x": round(c, 2), "sheet_pos": (round(c, 2), y)}
                if not os_:
                    n, _ = score()
                    if n < best[0]:
                        best = (n, [(d, dict(d.extra))])
                    continue
                o = os_[0]
                eo = dict(o.extra)
                otw = text_width(o.text, 3.5)
                oc = hi + otw / 2 + 0.6 if sgn > 0 else lo - otw / 2 - 0.6
                for step in range(4):
                    oc2 = oc + sgn * step
                    o.extra = {**eo, "text_x": round(oc2, 2), "sheet_pos": (round(oc2, 2), eo["sheet_pos"][1])}
                    n, _ = score()
                    if n < best[0]:
                        best = (n, [(d, dict(d.extra)), (o, dict(o.extra))])
                        break
                o.extra = eo
                if best[0] == 0:
                    break
            if best[0] == 0:
                break
        d.extra = orig
        if best[1] is not None:
            for x, e in best[1]:
                x.extra = e
            n0 = best[0]
            if n0 == 0:
                return 0
    return n0


def _num_leader_joint(plan: "DrawingPlan", p: ResolvedPart, ds: list, n0: int, score) -> None:
    """_shaft_num_collision_retry 的兜底：键槽定位尺寸（自左轴肩）的短数字在界线外两侧都被线夹住（左边框格竖引线、
    右边键槽剖切粗短画与直径线等），单挪数字找不到空：改从本轴段右轴肩定位（键槽另一端到右轴肩），
    数字在新尺寸两界线之间/界线外各位置试，严格变好才改（d.at、数值、sheet_pts 同改，CAD 共用）。"""
    from .shaft_sheet import shaft_dim_coords
    import dataclasses
    for d in ds:
        _, allc = score()
        if d.text not in {t for c in allc for t in ((c,) if isinstance(c, str) else c)} or not d.ref.endswith("_pos"):
            continue
        f = next((g for g in p.shaft_features if g["kind"] == "keyway" and f"{g['name']}_pos" == d.ref), None)
        if f is None or f["step"] == len(p.shaft_steps) - 1:
            continue
        sz0, sz1 = p.step_z(f["step"])
        if abs(d.at[0] - sz0) > 1e-6 or sz1 - f["z1"] <= 1e-6:
            continue
        od = (d.at, d.value, d.text, dict(d.extra))
        v_ = round(sz1 - f["z1"], 6)
        d.at, d.value, d.text = (f["z1"], sz1), v_, f"{v_:g}"
        d.extra = {k: v for k, v in od[3].items() if k not in ("text_x", "sheet_pts", "sheet_pos", "pick_pts")}
        shaft_dim_coords(plan, p, d)
        ex = dict(d.extra)
        xa, xb = sorted(q[0] for q in ex["sheet_pts"])
        tw = text_width(d.text, 3.5)
        y = od[3]["sheet_pos"][1]  # 留在原来那一道（单独排时会落到第一道，可能与内孔深度等尺寸线共线重叠）
        if "track" in od[3]:
            ex["track"] = od[3]["track"]
        inside = [xa + tw / 2 + 0.5 + k * 0.5 for k in range(int(max(0.0, xb - xa - tw - 1.0) / 0.5) + 1)]
        outside = [xb + tw / 2 + 1.5, xa - tw / 2 - 1.5, xb + tw / 2 + 3.2, xa - tw / 2 - 3.2]
        best = (n0, None)
        for c in (inside or []) + outside:
            d.extra = {**ex, "text_x": round(c, 2), "sheet_pos": (round(c, 2), y)}
            n, _ = score()
            if n < best[0]:
                best = (n, dict(d.extra))
                if n == 0:
                    break
        if best[1] is None:
            d.at, d.value, d.text, d.extra = od
            continue
        d.extra, n0 = best[1], best[0]
        if n0 == 0:
            return


def _shaft_cut_retry(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """键槽移出断面的剖切符号（主视图上下短粗线 + 右侧字母）出图检查仍被压（表面 Ra、框格引线…，shaft_cut_z 选位时还没排）：
    剖切位置在键槽平直段内每 1 mm（图纸）试一次，逐个出图检查，严格变好才改 v.cut_z（预览/SW/Creo 共用，断面形状不变）。"""
    fv = next((v for v in plan.views if v.type == "front"), None)
    if fv is None:
        return
    from ..render_svg import render

    def score():
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6, []
        allc = out["crossings"] + out["collisions"]
        return 10 * len(allc) + len(out.get("dash_crossings") or []), allc
    sc = fv.scale
    for v in plan.views:
        if v.type != "section" or v.cut_z is None:
            continue
        f = next((g for g in p.shaft_features if g["name"] == v.target and g["kind"] == "keyway"), None)
        if f is None:
            continue
        n0, allc = score()
        letter = v.label[0]
        if not any(c == letter or (not isinstance(c, str) and letter in c) for c in allc):
            continue
        a, b = f["z0"] + f["width"] / 2 + 1.0, f["z1"] - f["width"] / 2 - 1.0
        orig = v.cut_z
        best = (n0, orig)
        nk = max(1, int((b - a) * sc))
        for k in range(nk + 1) if b > a else ():  # 短键槽没有平直段可挪：只换字母位置
            v.cut_z = round(a + (b - a) * k / nk, 4)
            n, _ = score()
            if n < best[0] or (n == best[0] and best[1] != orig and abs(v.cut_z - orig) < abs(best[1] - orig)):
                best = (n, v.cut_z)
        v.cut_z = best[1]
        if best[0] > 0:  # 换剖切位置后字母仍被压（如贯穿键槽全长的尺寸线正好在字母高度）：字母换到短粗线左侧/上下挪
            n1, allc = score()
            if any(c == letter or (not isinstance(c, str) and letter in c) for c in allc):
                bl = (n1, v.cut_letter)
                for cand in [(sg, dy) for dy in (0.0, -1.5, 1.5, -2.5, 2.5) for sg in (1, -1)]:
                    v.cut_letter = cand
                    n, _ = score()
                    if n < bl[0]:
                        bl = (n, cand)
                v.cut_letter = bl[1]
    plan._sec_z = [v.cut_z for v in plan.views if v.type == "section" and v.cut_z is not None]


def _shaft_bore_ra_retry(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """套类内孔 Ra（从下孔壁向下引出，_bore_anchor 按竖线数选位）出图检查仍压线压字（盲孔短、基准方框/剖切符号挤在孔下方）：
    沿孔长每 4 mm 换位置、引线长取穿出外轮廓再加 2 / 6 / 10 mm，逐个出图检查，严格变好才改（d.at 与 sheet_at/sheet_pos 同改）。"""
    fv = next((v for v in plan.views if v.type == "front"), None)
    if fv is None or not p.shaft_bores:
        return
    from ..render_svg import render

    def score():
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6, []
        allc = out["crossings"] + out["collisions"]
        return 10 * len(allc) + len(out.get("dash_crossings") or []), allc
    sc, cy = fv.scale, fv.origin_on_sheet[1]
    for d in plan.dims:
        ex = d.extra or {}
        lead_ = ex.get("on_leader")  # 立在孔径引出折线上的 Ra（孔作基准）：被压时也可退回从下孔壁向下引出
        if d.view != "front" or d.kind != "roughness" or not d.ref.startswith("ra:bore:") or ex.get("on_dim") \
                or "sheet_at" not in ex:
            continue
        up_ = tuple(ex.get("normal", (0, 1))) == (0, 1) and not lead_  # 孔内立在下孔壁上（朝上）：先沿孔长滑动
        n0, allc = score()
        if not any(c == d.text or (not isinstance(c, str) and d.text in c) for c in allc):
            continue
        b = p.shaft_bores[int(d.ref.split(":")[2])]
        rb = b["d"] / 2
        orig = (d.at, dict(ex))
        best = (n0, orig)
        dd_ = next((o for o in plan.dims if lead_ and o.ref == lead_ and (o.extra or {}).get("dia_leader")), None)
        dd_orig = dict(dd_.extra) if dd_ is not None else None
        if lead_:
            if dd_ is None:
                continue
            ex = {k: v for k, v in ex.items() if k != "on_leader"}
            ex["normal"] = (0, -1)
            lb = dict(dd_.extra["dia_leader"])  # 折线缩回到只够写孔径文字
            sg = 1 if lb["end"][0] >= lb["elbow"][0] else -1
            lb["end"] = (round(lb["elbow"][0] + sg * (text_width(dd_.text, 3.5) + 1.0), 2), lb["end"][1])
            if sg < 0:
                lb["text_at"] = (round(lb["end"][0] + 0.5, 2), lb["text_at"][1])
            dd_.extra = {**dd_orig, "dia_leader": lb}
            orig = (d.at, ex)
        if up_:
            zs = [b["z0"] + 2 / sc + k * 2 / sc for k in range(int((b["z1"] - b["z0"] - 4 / sc) / (2 / sc)) + 1)]
            for z in sorted(zs, key=lambda z_: abs(z_ - orig[0][0])):  # 由近及远
                x = shaft_sx(fv, None, z)
                d.at = (z, -rb)
                d.extra = {**orig[1], "sheet_at": (round(x, 2), round(cy - rb * sc, 2)),
                           "sheet_pos": (round(x, 2), round(cy - rb * sc, 2))}
                n, _ = score()
                if n < best[0]:
                    best = (n, (d.at, dict(d.extra)))
                    if n == 0:
                        break
            if best[0] == 0:
                d.at, d.extra = best[1]
                continue
            orig = (orig[0], {**orig[1], "normal": (0, -1)})
        z = b["z0"] + 2 / sc
        while z <= b["z1"] - 2 / sc + 1e-9:
            r_out = next((dd / 2 for j, (_, dd) in enumerate(p.shaft_steps)
                          if p.step_z(j)[0] - 1e-9 <= z <= p.step_z(j)[1] + 1e-9), rb)
            x = shaft_sx(fv, None, z)
            ya = cy - rb * sc
            for extra_ in (2.0, 6.0, 10.0):
                reach = (r_out - rb) * sc + extra_
                d.at = (z, -rb)
                d.extra = {**orig[1], "reach": round(reach, 2), "sheet_at": (round(x, 2), round(ya, 2)),
                           "sheet_pos": (round(x, 2), round(ya - reach, 2))}
                n, _ = score()
                if n < best[0]:
                    best = (n, (d.at, dict(d.extra)))
            z += 4 / sc
        d.at, d.extra = best[1]
        if lead_ and d.extra.get("on_leader") and dd_ is not None:
            dd_.extra = dd_orig  # 没变好：仍立在折线上，折线长度复原


def _detail_label_retry(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """主视图上局部放大图的圆 + 引线 + 罗马数字：出图检查标号被压（或压别人）时，引线沿 45° 换方向（左右上下）、换长度
    （5/9/13/17 mm），逐个出图检查，严格变好才改。改 detail["leader"/"label_at"]（预览与 CAD 共用）。"""
    from ..render_svg import _seg_hits_box, render

    def score():
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6, []
        allc = out["crossings"] + out["collisions"]
        return 10 * len(allc) + len(out.get("dash_crossings") or []), allc
    for v in plan.views:
        dt = getattr(v, "detail", None) or {}
        if v.type != "detail" or "circle" not in dt or "leader" not in dt or "label_at" not in dt:
            continue
        n0, allc = score()
        sv = getattr(render, "_last", None)
        (a0, b0) = dt["leader"]
        crosses = sv is not None and any(  # 标号引线斜穿别的文字（如伸出的直径文字）
            t != v.label and t in allc and _seg_hits_box(*a0, *b0, b[0] + 0.4, b[1] + 0.4, b[2] - 0.4, b[3] - 0.4)
            for t, b in sv.texts)
        dashed = sv is not None and any(  # 标号压点画线（中心线、分度线…）：次一等，也换位置
            t == v.label and any(_seg_hits_box(*q, *b) for q in sv.dashes) for t, b in sv.texts)
        if not crosses and not dashed and not any(c == v.label or (not isinstance(c, str) and v.label in c) for c in allc):
            continue
        cx, cy, r = dt["circle"]
        tw = text_width(v.label, 3.5)
        orig = (dt["leader"], dt["label_at"])
        fv = next((v2 for v2 in plan.views if v2.type == "front"), None)
        if fv is None:
            continue
        ax_y = fv.origin_on_sheet[1]
        spans = [(min(shaft_sx(fv, None, z0), shaft_sx(fv, None, z1)), max(shaft_sx(fv, None, z0), shaft_sx(fv, None, z1)),
                  dd / 2 * fv.scale) for (z0, z1), (_, dd) in ((p.step_z(j), st) for j, st in enumerate(p.shaft_steps))]

        def outside(box):  # 标号框整体在轴外轮廓之外（留 1 mm）
            return not any(a_ - 1 < box[2] and box[0] < b_ + 1 and ax_y - r_ - 1 < box[3] and box[1] < ax_y + r_ + 1
                           for a_, b_, r_ in spans)
        best = ((n0, 10 ** 6), orig)
        dirs = [(sy, sg, 0.7071, 0.7071) for sy in (1, -1) for sg in (1, -1)]
        dirs += [(sy, sg, math.cos(math.radians(t_)), math.sin(math.radians(t_)))  # 45° 都不干净时：再试竖直（标号在
                 for t_ in (90, 75, 60, 30) for sy in (1, -1) for sg in (1, -1)]  # 引线一侧）、75°/60°/30°
        for i_, (sy, sg, kx, ky) in enumerate(dirs):
            if i_ == 4 and best[0][0] == 0:
                break
            for L_ in (5, 9, 13, 17):
                if True:
                    a = (cx + sg * r * kx, cy + sy * r * ky)
                    b = (cx + sg * (r + L_) * kx, cy + sy * (r + L_) * ky)
                    lx = b[0] + sg * 1.2 + (0 if sg > 0 else -tw)
                    ly = b[1] - 1.2 if sy > 0 else b[1] - 3.0
                    if lx < 12 or lx + tw > plan.sheet_size[0] - 12 or ly < 12 or ly + 4 > plan.sheet_size[1] - 12 \
                            or not outside((lx - 0.5, ly - 1, lx + tw + 0.5, ly + 4)):
                        continue
                    dt["leader"] = [(round(a[0], 2), round(a[1], 2)), (round(b[0], 2), round(b[1], 2))]
                    dt["label_at"] = (round(lx, 2), round(ly, 2))
                    n, _ = score()
                    sv = getattr(render, "_last", None)
                    lb_ = (lx - 1.5, ly - 1.5, lx + tw + 1.5, ly + 5.0)  # 标号四周 1.5 mm 内的线（挤在界线之间）
                    near = 0 if sv is None else sum(
                        _seg_box((q[0], q[1]), (q[2], q[3]), lb_) for q in sv.leaders + sv.outlines + sv.thins
                        if not (abs(q[0] - a[0]) < 0.05 and abs(q[1] - a[1]) < 0.05))
                    key_ = (n, near + 2 * _cross_pen(sv, [(a[0], a[1], b[0], b[1])], skip=lambda q: abs(
                        math.hypot((q[0] + q[2]) / 2 - cx, (q[1] + q[3]) / 2 - cy) - r) < 0.3))  # 引线穿轮廓线（圆周本身不算）
                    if key_ < best[0]:
                        best = (key_, (dt["leader"], dt["label_at"]))
        dt["leader"], dt["label_at"] = best[1]


def _shaft_label_retry(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """主视图引出标注（环槽/挡圈槽/退刀槽、倒角、横孔：引线 + 水平折线 + 文字）出图检查仍压线压字时（排行只看了别的
    引出标注，没看几何公差框格及其上方的 Ra），折线上下换行（±5.5 mm 一档）、文字朝向左右互换、折点横移，逐个出图检查，
    取冲突最少的（不比原位置好则不改）。改 extra["label"] 的 elbow/end/text_at（预览与 CAD 共用）。"""
    from ..render_svg import render
    fv = next((v for v in plan.views if v.type == "front"), None)
    H = plan.sheet_size[1]

    def score():
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6, []
        allc = out["crossings"] + out["collisions"]
        return 10 * len(allc) + len(out.get("dash_crossings") or []), allc

    def mine(d, allc):
        ts = [d.text] + ([d.extra["sub"]] if (d.extra or {}).get("sub") else [])  # 折线下方的标准号也算自己的字
        return any(t == c or (not isinstance(c, str) and t in c) for t in ts for c in allc)
    n0, allc = score()
    if n0 == 0:  # 整张干净：只有跨过好几条图线（引到很远处、斜穿别的轴段）的横孔标注还要重排（同冲突数取跨线少的）
        sv_ = getattr(render, "_last", None)
        if not any(d.view == "front" and d.ref.startswith("xh:") and "elbow" in ((d.extra or {}).get("label") or {})
                   and _cross_pen(sv_, [(*d.extra["label"]["anchor"], *d.extra["label"]["elbow"]),
                                        (*d.extra["label"]["elbow"], *d.extra["label"]["end"])]) >= 3
                   for d in plan.dims):
            return
    from ..render_gdt import _widths
    busy = []  # 框格与框格上方的 Ra（图纸 mm，外扩 1）：引出标注的文字与引线不进来（数值上不压也挤得难看）
    for o in plan.dims:
        eo = o.extra or {}
        if o.view != "front":
            continue
        if o.kind == "gtol" and "cells" in eo and isinstance(eo.get("sheet_pos"), (tuple, list)):
            lx = (eo.get("elbow") or {}).get("x_leader", eo["sheet_pos"][0])
            fx, fy = lx - 3.5 - eo.get("frame_dx", 0.0), eo["sheet_pos"][1]
            busy.append((fx - 1, fy - 1, fx + sum(_widths(eo["cells"])) + 1, fy + 8))
        elif o.kind == "roughness" and eo.get("on_frame") and "sheet_at" in eo:
            rx, ry = eo["sheet_at"]
            busy.append((rx - 5.5, ry - 1, rx + 9 + len(o.text) * 1.8, ry + 11))

    def clear(c, fs, sub=False):
        (x1, y1), (x2, y2), (x3, _) = c["anchor"], c["elbow"], c["end"]
        tb = (min(x2, x3), y2 - (fs + 1.0 if sub else 0.5), max(x2, x3), y2 + fs + 1.3)
        return not any((tb[0] < b[2] and b[0] < tb[2] and tb[1] < b[3] and b[1] < tb[3])
                       or _seg_box((x1, y1), (x2, y2), b) for b in busy)
    labs = [d for d in plan.dims if d.view == "front" and d.kind == "callout" and (d.extra or {}).get("label")
            and "elbow" in d.extra["label"] and "end" in d.extra["label"]
            and ("sym_at" not in d.extra["label"] or d.ref.startswith(("ch:", "eh:")))]  # 中心孔：符号随文字平移
    # 第一轮：自己的文字被压的；第二轮：引线压了别人（剖切字母、尺寸数字…）的，其余引出标注逐个试，严格变好才改
    def long_xh(d):  # 横孔引线跨过好几条图线（引到很远处）：也当自己的问题重排
        lb_ = d.extra["label"]
        segs_ = [(*lb_["anchor"], *lb_["elbow"]), (*lb_["elbow"], *lb_["end"])]
        return d.ref.startswith("xh:") and _cross_pen(getattr(render, "_last", None), segs_) >= 3
    def thru_frame(d):  # 引线穿过几何公差框格（或其上方 Ra）
        lb_ = d.extra["label"]
        return any(_seg_box(lb_["anchor"], lb_["elbow"], b) for b in busy)
    def blamed(d):  # 冲突里没提到它，但它的引线/折线穿过别人的字（冲突里只有对方）：去掉它冲突就少
        k_ = plan.dims.index(d)
        plan.dims.pop(k_)
        n_wo, _ = score()
        plan.dims.insert(k_, d)
        return n_wo < n0
    own_ = {id(d) for d in labs if mine(d, allc) or long_xh(d) or thru_frame(d)}
    own_ |= {id(d) for d in labs if id(d) not in own_ and blamed(d)}
    order = [(d, True) for d in labs if id(d) in own_] + [(d, False) for d in labs if id(d) not in own_]
    for d, own in order:
        lb = d.extra["label"]
        (ax, ay), (ex_, ey), (nx_, _) = lb["anchor"], lb["elbow"], lb["end"]
        L = abs(nx_ - ex_)
        fs = 3.5 if d.ref.startswith("xh:") else 3.0
        best = (n0, lb)
        cands = []
        # 22/27.5：越过框格行；−16.5/−22：轴下方越过总长尺寸行
        for dy in ((5.5, -5.5, 11.0, -11.0, 16.5, 22.0, 27.5, -16.5, -22.0) if own else (5.5, -5.5, 11.0)):
            for dxe in ((0.0, -6.0, 6.0, -12.0, 12.0) if own else (0.0, -6.0, 6.0)):
                for sg in ((1, -1) if nx_ >= ex_ else (-1, 1))[:2 if own else 1]:
                    y = ey + dy
                    if abs(y - ay) < 4 or y + fs + 2 > H - 10:
                        continue
                    x = ex_ + dxe
                    end = x + sg * L
                    if min(x, end) < 12 or max(x, end) > plan.sheet_size[0] - 12:
                        continue
                    cands.append({**lb, "elbow": (round(x, 2), round(y, 2)), "end": (round(end, 2), round(y, 2)),
                                  "text_at": (round(min(x, end) + 0.5, 2), round(y + 0.8, 2)), "dir": sg})
        if own and not d.ref.startswith(("xh:", "ch:", "eh:")):
            # 从锚点按不同斜度引到原折线高度附近（引线可近乎竖直地从两个标注之间穿过），文字朝左右
            for dy in (0.0, 5.5, -5.5):
                y = ey + dy
                if abs(y - ay) < 4 or y + fs + 2 > H - 10:
                    continue
                for slope in (0.125, 0.268, 0.577):
                    for sx in (1, -1):
                        x = ax + sx * abs(y - ay) * slope
                        for sg in (1, -1):
                            end = x + sg * L
                            if min(x, end) < 12 or max(x, end) > plan.sheet_size[0] - 12:
                                continue
                            cands.append({**lb, "elbow": (round(x, 2), round(y, 2)), "end": (round(end, 2), round(y, 2)),
                                          "text_at": (round(min(x, end) + 0.5, 2), round(y + 0.8, 2)), "dir": sg})
        xh_ = next((h for h in p.cross_holes if d.ref == f"xh:{h['name']}" and h.get("dir") == "view"), None)
        if xh_ is not None and fv is not None:  # 横孔（视向，画成圆）：引线可从圆的四个 45° 方向引出，折线到全轴轮廓外上/下方
            hx, hy, hr = shaft_sx(fv, None, xh_["z"]), fv.origin_on_sheet[1], xh_["hole"] / 2 * fv.scale
            R_ = max(dd for _, dd in p.shaft_steps) / 2 * fv.scale
            sa_, sb_ = sorted(shaft_sx(fv, None, z_) for z_ in p.step_z(xh_["step"]))
            for sy, sx, (ca_, sa_a) in ((sy_, sx_, cs_) for cs_ in ((0.707, 0.707), (0.342, 0.94))  # 孔圆上 45° / 70°
                                        for sy_ in (-1, 1) for sx_ in (1, -1)):
                    ax2, ay2 = hx + sx * hr * ca_, hy + sy * hr * sa_a
                    for k in (6.0, 10.0, 14.0, 18.0):
                        y = hy + sy * (R_ + k) - (fs + 1 if sy < 0 else 0)
                        if y < 12 or y + fs + 2 > H - 10:
                            continue
                        for slope in (1.0, 0.577, 0.268, 0.125):  # 45° / 60° / 75° / 83°（短轴段内要穿出轮廓）
                            x = ax2 + sx * abs(y - ay2) * slope
                            end = x + sx * L
                            if min(x, end) < 12 or max(x, end) > plan.sheet_size[0] - 12:
                                continue
                            if not _leader_outside_shaft(p, fv, ax2, ay2, x, y, sa_, sb_, 1.5):
                                continue
                            cands.append({**lb, "anchor": (round(ax2, 2), round(ay2, 2)), "elbow": (round(x, 2), round(y, 2)),
                                          "end": (round(end, 2), round(y, 2)),
                                          "text_at": (round(min(x, end) + 0.5, 2), round(y + 0.8, 2)), "dir": sx})
        if d.ref.startswith(("ch:", "eh:")) and own and fv is not None:  # 中心孔（锚点在端面轴线上）：向外斜引到轴上方/下方
            cy_ = fv.origin_on_sheet[1]
            R_ = max(dd for _, dd in p.shaft_steps) / 2 * fv.scale
            sx = 1 if ax > fv.origin_on_sheet[0] else -1
            for sy in (1, -1):
                for k in (4.0, 8.0, 12.0, 16.0, 22.0):
                    y = cy_ + sy * (R_ + k) - (fs + 1 if sy < 0 else 0)
                    if y < 12 or y + fs + 2 > H - 10:
                        continue
                    for slope in (0.268, 0.577, 1.0):
                        x = ax + sx * abs(y - ay) * slope
                        end = x + sx * L
                        if min(x, end) < 12 or max(x, end) > plan.sheet_size[0] - 12:
                            continue
                        cands.append({**lb, "elbow": (round(x, 2), round(y, 2)), "end": (round(end, 2), round(y, 2)),
                                      "text_at": (round(min(x, end) + 0.5, 2), round(y + 0.8, 2)), "dir": sx})
        elif xh_ is None and own and fv is not None:  # 自己的文字被压（环槽/挡圈槽长标注挤在上方尺寸区）：锚点对轴线镜像，折线到轴另一侧
            cy_ = fv.origin_on_sheet[1]
            R_ = max(dd for _, dd in p.shaft_steps) / 2 * fv.scale
            ay2 = 2 * cy_ - ay
            sy = 1 if ay2 > cy_ else -1
            zz_ = None
            for j_ in range(len(p.shaft_steps)):
                a_, b_ = sorted(shaft_sx(fv, None, z_) for z_ in p.step_z(j_))
                if a_ - 0.3 <= ax <= b_ + 0.3:
                    zz_ = (a_, b_)
                    break
            for k in (3.0, 6.0, 10.0, 14.0, 33.0, 38.0):  # 33/38：轴下方越过链式尺寸行与总长行（轮廓下 15/26 mm）
                y = cy_ + sy * (R_ + k) - (fs + 1 if sy < 0 else 0)
                if zz_ is None or y < 12 or y + fs + 2 > H - 10:
                    continue
                for sx in (1, -1):
                    for slope in (1.0, 0.577, 0.268, 0.125):  # 83°：近乎竖直地从下方两个基准方框/数字之间穿过
                        x = ax + sx * abs(y - ay2) * slope
                        if not _leader_outside_shaft(p, fv, ax, ay2, x, y, *zz_):
                            continue
                        for sg in ((sx, -sx) if slope < 0.3 else (sx,)):  # 陡引线：文字也可朝另一侧写
                            end = x + sg * L
                            if min(x, end) < 12 or max(x, end) > plan.sheet_size[0] - 12:
                                continue
                            cands.append({**lb, "anchor": (round(ax, 2), round(ay2, 2)), "elbow": (round(x, 2), round(y, 2)),
                                          "end": (round(end, 2), round(y, 2)),
                                          "text_at": (round(min(x, end) + 0.5, 2), round(y + 0.8, 2)), "dir": sg})
        if "sym_at" in lb:  # 中心孔符号与文字的相对位置不变
            ox_, oy_ = lb["sym_at"][0] - lb["text_at"][0], lb["sym_at"][1] - lb["elbow"][1]
            cands = [{**c, "sym_at": (round(c["text_at"][0] + ox_, 2), round(c["elbow"][1] + oy_, 2))} for c in cands]
        cands = [c for c in cands if clear(c, fs, bool(d.extra.get("sub")))]

        def pen(c):  # 引线/折线压别的图线数 + 文字框 1.5 mm 内贴着别的文字（出图检查不计），同冲突数时取少的
            segs = [(*c["anchor"], *c["elbow"]), (*c["elbow"], *c["end"])]
            (x2, y2), (x3, _) = c["elbow"], c["end"]
            tb = (min(x2, x3) - 1.5, y2 - (fs + 2.5 if d.extra.get("sub") else 1.5), max(x2, x3) + 1.5, y2 + fs + 2.5)
            own_t = {d.text, d.extra.get("sub")}
            sv = getattr(render, "_last", None)
            near = 0 if sv is None else sum(t not in own_t and b[0] < tb[2] and tb[0] < b[2] and b[1] < tb[3] and tb[1] < b[3]
                                            for t, b in sv.texts)
            return _cross_pen(sv, segs) + 2 * near
        score()
        best_pen = pen(lb)
        for c in cands:
            d.extra = {**d.extra, "label": c}
            n, _ = score()
            pn = pen(c)
            if n < best[0] or (n == best[0] and pn < best_pen and (xh_ is not None or own)):
                best, best_pen = (n, c), pn
                if n == 0 and pn == 0:
                    break
        d.extra = {**d.extra, "label": best[1]}
        n0, allc = score()
        if n0 == 0:
            return
        if own and mine(d, allc):
            plan._lab_bad = True  # 没有干净位置：plan_shaft_drawing 先试加大断面行间距（轴下方给标注让出一行）
            if plan.sheet == "A4":
                plan._xh_bad = True  # A4 上没有干净位置：plan_shaft_drawing 换 A3 重排


def _shaft_step_ra_leader(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """轴段外圆的 Ra 立在轮廓上仍压线/压字（短轴段：文字向右撞上右邻粗段端面；上方挤满尺寸界线）时，改为带箭头的引线
    指向该段外圆（GB/T 131：符号立在引线的水平折线上）。箭头在段内 1/2、1/3、2/3 处的上/下轮廓，引线 60° 向左/右
    引到全轴最高轮廓之外的折线高度；逐个用预览出图检查，取冲突最少的（不比原位置好则不改）。"""
    ds = [d for d in plan.dims if d.kind == "roughness" and d.ref.startswith("ra:step:") and d.view == "front"
          and not (d.extra or {}).get("on_frame") and not (d.extra or {}).get("leader_pts")]
    fv = next((v for v in plan.views if v.type == "front"), None)
    if not ds or fv is None:
        return
    from ..render_svg import render

    last: list = [None]

    def bad(text=None) -> int:
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            last[0] = None
            return 10 ** 6
        last[0] = out
        allc = out["crossings"] + out["collisions"]
        dash = out.get("dash_crossings") or []
        if text is not None and not any(text in (c if isinstance(c, str) else " ".join(map(str, c))) for c in allc):
            return 0  # 只在压实线/压字时动（压点画线另由别处处理）
        return 10 * len(allc) + len(dash)
    def own() -> int:  # 上一次 bad() 出图的冲突里提到 d 的条数
        out = last[0]
        if out is None:
            return 0
        return sum(1 for c in out["crossings"] + out["collisions"]
                   if d.text in (c if isinstance(c, str) else " ".join(map(str, c))))
    sc, cy = fv.scale, fv.origin_on_sheet[1]
    R = max(dd for _, dd in p.shaft_steps) / 2 * sc
    y_top, y_bot = cy + R, cy - R
    for d in ds:
        i = int(d.ref.split(":")[-1])
        if i >= len(p.shaft_steps):
            continue
        if bad(d.text) == 0:  # 冲突里没提到它：它的符号横线穿过别人的文字（如抬高的直径文字）时冲突里只有对方
            n_all = bad()
            if n_all == 0:
                continue
            k_ = plan.dims.index(d)
            plan.dims.pop(k_)
            n_wo = bad()
            plan.dims.insert(k_, d)
            if n_wo >= n_all:
                continue
        orig_at, orig = d.at, dict(d.extra)
        best = (bad(), orig_at, orig)
        own0 = own()  # 此时别处的冲突（引出标注、框格…）多半由后面各步再修：总数持平时自己的冲突少了也算变好
        z0, z1 = p.step_z(i)
        r_ = p.shaft_steps[i][1] / 2
        cands = []
        # 水平折线加长、符号放在远端（ext>0）：短轴段两侧挤满尺寸界线/引出线时，让文字离开箭头附近；排在常规候选之后
        for ext in (0.0, 8.0, 14.0):
          for t in (0.5, 0.35, 0.65, 0.2, 0.8):
            z = unbreak_z(p, z0 + t * (z1 - z0))
            ax = shaft_sx(fv, None, z)
            for side, ys in ((1, (y_top + 3.0, y_top + 6.0, y_top + 9.0)), (-1, (y_bot - 10.5, y_bot - 13.5))):
                ay = cy + side * r_ * sc
                for ye in ys:
                    h = abs(ye - ay)
                    if h < 5.0:
                        continue
                    for g in (1, -1):
                        bx = ax + g * h * 0.577
                        cx_ = bx + g * (6.5 + ext)
                        vx = (bx + 2.5 + ext) if g > 0 else (bx - 4.0 - ext)
                        cands.append(((round(z, 6), side * r_), {
                            "leader_pts": [(round(ax, 2), round(ay, 2)), (round(bx, 2), round(ye, 2)),
                                           (round(cx_, 2), round(ye, 2))],
                            "sheet_at": (round(vx, 2), round(ye, 2)), "sheet_pos": (round(vx, 2), round(ye, 2)),
                            "normal": (0, 1)}))
        # 标在直径尺寸线延长线上的（on_dim）也可改引线注法（键槽定位尺寸界线等穿过文字时）
        base = {k: v for k, v in orig.items() if k not in ("sheet_at", "sheet_pos", "normal", "reach", "on_dim")}
        for at_, c in cands:
            d.at, d.extra = at_, {**base, **c}
            n = bad()
            if n < best[0] or (n == best[0] and own0 and own() < own0):
                best = (n, d.at, dict(d.extra))
                own0 = own()
                if n == 0:
                    break
        _, d.at, d.extra = best
        if "leader_pts" in d.extra:
            d.extra = {**d.extra, "leader_segs": leader_segments(d.extra["leader_pts"])}
