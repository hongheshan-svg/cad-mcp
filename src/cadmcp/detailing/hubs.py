"""盘类：法兰孔、盘件中心尺寸、轮毂键槽及其重排。"""
from __future__ import annotations

import math

from ..ir.drawing import DrawingSpec
from ..ir.resolve import face_point, ResolvedPart
from .base import Dim, hole_view, vc, VIEW_AXES, vrange
from .geometry import text_width, _uv_sheet
from .notes import tol_text
from .precision import _face_anchor, _face_gaps


def flange_hole_sheet(v: "ViewPlan", x: float, y: float) -> tuple[float, float]:
    """左视图（从 z=0 端看，模型 −Y 朝上、+X 朝右）：模型 (x, y) → 图纸。"""
    ex, ey = v.origin_on_sheet
    return ex + x * v.scale, ey - y * v.scale


def _flange_hole_dims(p: ResolvedPart, lv: "ViewPlan", D: float) -> list[Dim]:
    """左视图：均布孔 n×Φd EQS（引线从最靠右上的孔引出，向右上）与分布圆直径（引线从右下方分布圆上引出，向右下）。"""
    out = []
    ex, ey = lv.origin_on_sheet
    sc = lv.scale
    R = D / 2 * sc
    for k, fh in enumerate(p.flange_holes):
        sp = [flange_hole_sheet(lv, *q) for q in fh["pts"]]
        hx, hy = max(sp, key=lambda q: (q[0] - ex) + (q[1] - ey))  # 最靠右上的孔
        up = 1 if k % 2 == 0 else -1  # 多组孔：交替上/下引出
        elbow = (ex + (R + 6) * 0.7071 + 4 * k, ey + up * ((R + 6) * 0.7071 + 4 * k))
        dx, dy = elbow[0] - hx, elbow[1] - hy
        n = math.hypot(dx, dy) or 1
        rh = fh["d"] / 2 * sc
        anchor = (hx + dx / n * rh, hy + dy / n * rh)
        tw = text_width(fh["callout"], 3.5)
        out.append(Dim("left", "callout", None, fh["d"], fh["callout"], fh["name"], None, {"label": {
            "anchor": (round(anchor[0], 2), round(anchor[1], 2)), "elbow": (round(elbow[0], 2), round(elbow[1], 2)),
            "end": (round(elbow[0] + tw + 1, 2), round(elbow[1], 2)),
            "text_at": (round(elbow[0] + 0.5, 2), round(elbow[1] + 0.8, 2)), "on_edge": True, "dir": 1}}))
        # 分布圆引线落点：图纸方向最接近右下 45°，且不落在孔上、不贴着水平/竖直中心线
        half_a = math.degrees(math.asin(min(1.0, (fh["d"] / 2 + 1.5) / (fh["pcd"] / 2))))
        hole_sheet_angs = [math.degrees(math.atan2(ey - flange_hole_sheet(lv, *q)[1] - 0, flange_hole_sheet(lv, *q)[0] - ex))
                           for q in fh["pts"]]
        hole_sheet_angs = [-a for a in hole_sheet_angs]  # 图纸角（y 向上）

        def bad(a):
            return any(abs((a - h + 180) % 360 - 180) < half_a for h in hole_sheet_angs) or \
                any(abs((a - ax + 180) % 360 - 180) < 6 for ax in (0, 90, 180, 270))
        cand = [a for a in range(0, 360, 5) if not bad(a)] or [315]
        a_best = min(cand, key=lambda a: abs((a - (-45 if up > 0 else 45) + 180) % 360 - 180))
        rp = fh["pcd"] / 2 * sc
        qa = (ex + rp * math.cos(math.radians(a_best)), ey + rp * math.sin(math.radians(a_best)))
        el2 = (ex + (R + 6) * 0.7071 + 4 * k, ey - up * ((R + 6) * 0.7071 + 4 * k))
        t2 = f"Φ{fh['pcd']:g}"
        tw2 = text_width(t2, 3.5)
        out.append(Dim("left", "callout", None, fh["pcd"], t2, f"{fh['name']}.pcd", None, {"label": {
            "anchor": (round(qa[0], 2), round(qa[1], 2)), "elbow": (round(el2[0], 2), round(el2[1], 2)),
            "end": (round(el2[0] + tw2 + 1, 2), round(el2[1], 2)),
            "text_at": (round(el2[0] + 0.5, 2), round(el2[1] + 0.8, 2)), "on_edge": True, "dir": 1}}))
    return out


def disc_hub_keyway(p: ResolvedPart) -> dict | None:
    """拉伸圆盘上的轮毂键槽：圆形底座、同心通孔（中心孔），矩形通槽（无圆角）关于孔中心左右对称、位于孔的 +Y 侧
    且从孔里开出。返回 {pocket, bore, w, top（槽底到孔轴线）, rb, center}；不是返回 None。"""
    pr0 = p.profile
    if p.base_type != "extrude" or pr0 is None or pr0.shape != "circle":
        return None
    cx, cy = pr0.data.get("center", (0.0, 0.0))
    bore = next((h for h in p.holes if h.face in ("top", "bottom") and len(h.instances) == 1 and not h.circular
                 and abs(h.instances[0].xyz[0] - cx) < 1e-6 and abs(h.instances[0].xyz[1] - cy) < 1e-6
                 and h.through and h.max_dia == h.drill), None)
    if bore is None:
        return None
    rb = bore.drill / 2
    for pk in p.pockets:
        pr = pk["profile"]
        if not pk.get("through") or pr.shape != "rect" or pr.data.get("corner_radius") or pk["face"] not in ("top", "bottom"):
            continue
        x0, x1, y0, y1 = pr.bbox2d
        w = x1 - x0
        if abs((x0 + x1) / 2 - cx) < 1e-6 and y0 < cy + rb - 1e-6 and y1 > cy + rb + 1e-6 and y0 > cy and w < 2 * rb:
            return {"pocket": pk, "bore": bore, "w": w, "top": y1 - cy, "rb": rb, "center": (cx, cy)}
    return None


def _disc_center_dims(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """圆盘（拉伸圆形底座）俯视图：孔位从中心线标注，不用包围盒角点（盘外的空点）作坐标基准。
    对称于中心线的一对孔注中心距（如 80），单侧的孔注到中心线的距离（如 45）；x 向尺寸在视图下方、y 向在右侧，
    小尺寸靠里。外径在主视图注 Φ（俯视图不再重复注总宽）。尺寸按图纸坐标给定（extra hubkw：与轮毂键槽尺寸同一通路，
    预览 draw_sheet_linear、SW/Creo 选两条孔边线标注，pick_pts 在孔圆/外圆上）。
    另一面已出孔表时，只给本面剩余的对称孔组标中心距。"""
    v = next((v_ for v_ in plan.views if v_.type == "top"), None)
    if v is None or p.base_type != "extrude" or p.profile is None or p.profile.shape != "circle":
        return
    if plan.hole_table and (plan.hole_table_view != "bottom" or p.bosses
                            or not any(d.view == "top" and d.kind == "ordinate" for d in plan.dims)):
        return
    b = p.bbox
    ha, va = VIEW_AXES["top"]
    (ulo, uhi), (wlo, whi) = vrange(b, ha), vrange(b, va)
    c0 = ((ulo + uhi) / 2, (wlo + whi) / 2)
    R = p.profile.data["diameter"] / 2
    hk = disc_hub_keyway(p)
    pts = []  # (u, w, 选边半径)：要定位的圆心
    tabulated = {row["group"] for row in plan.hole_table}
    for h in p.holes:
        if h.name in tabulated:
            continue
        if hole_view(h.face, {"top"}) != "top":
            return
        if h.circular:
            from ..ir.resolve import face_point
            cc = face_point(h.face, (h.circular["center_u"], h.circular["center_v"]), b, h.at)
            pts.append((vc(cc, ha), vc(cc, va), h.circular["pcd"] / 2))
        else:
            pts += [(vc(i.xyz, ha), vc(i.xyz, va), h.max_dia / 2) for i in h.instances]
    for pk in p.pockets + p.bosses:
        pr = pk["profile"]
        if hk is not None and pk is hk["pocket"]:
            continue
        if plan.hole_table and pk["face"] == "top" and pr.shape == "polygon":
            continue  # polygon location is specified by the contour, not a corner ordinate
        if pr.shape != "circle" or pk["face"] not in ("top", "bottom"):
            return
        u_, w_ = pr.data["center"]
        pts.append((vc((u_, w_, b.zmax), ha), vc((u_, w_, b.zmax), va), pr.data["diameter"] / 2))
    if plan.hole_table:
        # A center distance locates the pair only if both holes are symmetric
        # about the disc axis. Never infer symmetry from just a common pitch.
        points = {(round(u-c0[0], 6), round(w-c0[1], 6), r) for u, w, r in pts}
        if not points or any((-x, y, r) not in points or (x, -y, r) not in points for x, y, r in points):
            return
    sc = v.scale
    cx, cy = _uv_sheet(v, b, c0)
    vx0, vx1 = v.origin_on_sheet[0] - v.size_mm[0] / 2, v.origin_on_sheet[0] + v.size_mm[0] / 2
    vy0 = v.origin_on_sheet[1] - v.size_mm[1] / 2
    plan.dims[:] = [d for d in plan.dims if not (d.view == "top" and d.kind == "ordinate")
                    and not (d.view == "top" and d.ref == f"overall_{va[-1]}")]
    # The cut can hide one or both complete outer rims from the native dimension tool.
    sectioned_cup = (not p.holes and not p.bosses and len(p.pockets) == 1 and len(pts) == 1
                     and 0 < pts[0][2] < R and math.dist(pts[0][:2], c0) < 1e-6
                     and not p.pockets[0]["through"] and not p.pockets[0].get("entry_flare")
                     and p.pockets[0].get("at") is None and p.pockets[0]["face"] == "top"
                     and any(s.view == "front" and s.kind == "full" for s in plan.sections))
    for d in plan.dims:  # 外径：主视图（全剖）总宽注 Φ
        if sectioned_cup and d.ref == p.pockets[0]["name"] and d.view == "top":
            rim = dict(center_mm=[*p.pockets[0]["profile"].data["center"], b.zmax],
                       axis=[0, 0, 1], diameter_mm=2 * pts[0][2])
            d.extra = {**(d.extra or {}), "opening_rim": rim}
        if d.kind == "linear" and d.ref == f"overall_{ha[-1]}" and not d.text.startswith("Φ"):
            d.text = f"Φ{d.text}"
            # A projected cylindrical rim needs a native diameter even without a hole table.
            d.extra = {**(d.extra or {}), "prefix": "Φ", "suffix": "", "disc_rim": True}
        if plan.hole_table and d.ref == "overall_z" and d.view == "front":
            d.extra = {**(d.extra or {}), "disc_thickness": True}
    if not any(d.ref == f"overall_{ha[-1]}" for d in plan.dims):
        f_ = next((v_ for v_ in plan.views if v_.type != "top" and v_.type in VIEW_AXES and ha in VIEW_AXES[v_.type]), None)
        if f_ is not None:
            plan.dims.append(Dim(f_.type, "linear", ha, 2 * R, f"Φ{2 * R:g}", f"overall_{ha[-1]}",
                                 extra={"prefix": "Φ", "suffix": "", "disc_rim": True}))

    # A stepped cut off the disc axis can expose a chord in place of the rim.
    # Dimension the actual cylinder in an intact edge view, retaining the
    # thickness on the section and leaving the face views for the hole table.
    cut_views = {s.view for s in plan.sections}
    side = next((w for w in plan.views if w.type in ("left", "right") and w.type not in cut_views), None)
    if side and "front" in cut_views and not any(d.ref == "overall_y" for d in plan.dims):
        for d in plan.dims:
            if d.view == "front" and d.ref == "overall_x" and (d.extra or {}).get("disc_rim"):
                d.view, d.axis, d.ref = side.type, VIEW_AXES[side.type][0], "overall_y"
                if sectioned_cup:
                    d.extra["projected_rim"] = dict(center_mm=[*p.profile.data["center"], b.zmin],
                                                    axis=[0, 0, 1], diameter_mm=2 * R)
            if sectioned_cup and d.view == "front" and d.ref == "overall_z":
                d.view = side.type
                d.extra = {**(d.extra or {}), "disc_thickness": True}

    def spans(k):  # k = 0：x 向（沿 ha），1：y 向（沿 va）
        offs = {}
        for q in pts:
            o = round(q[k] - c0[k], 3)
            if abs(o) > 1e-6:
                offs.setdefault(o, q)
        out, used = [], set()
        for o in sorted(offs, key=abs):
            if o in used:
                continue
            if -o in offs:  # 对称一对：中心距
                out.append((offs[-o] if o > 0 else offs[o], offs[o] if o > 0 else offs[-o], round(2 * abs(o), 3)))
                used |= {o, -o}
            else:  # 单侧：到中心线
                out.append((None, offs[o], round(abs(o), 3)) if o > 0 else (offs[o], None, round(abs(o), 3)))
                used.add(o)
        return sorted(out, key=lambda t: t[2])

    def sheet(q):
        return _uv_sheet(v, b, (q[0], q[1]))
    xs = spans(0)
    rows = []
    for k, (qa, qb, val) in enumerate(xs):
        y = vy0 - 10 - 7 * k
        ends = []
        for q in (qa, qb):
            if q is None:  # 中心线：外圆最下点（选外圆）
                ends.append(((cx, vy0), (cx, cy - R * sc)))
            else:
                sx, sy = sheet(q)
                ends.append(((sx, sy - q[2] * sc), (sx, sy - q[2] * sc)))
        (pa, ka), (pb, kb) = sorted(ends, key=lambda e: e[0][0])
        rows.append([pa, pb, ka, kb, y, val])
    ys = spans(1)
    cols = []
    x_kw = max([d.extra["sheet_pos"][0] for d in plan.dims if d.view == "top" and (d.extra or {}).get("hubkw")
                and d.extra.get("orient") == "v"] or [vx1 + 5])  # 轮毂键槽深度尺寸线（在右侧时）
    for k, (qa, qb, val) in enumerate(ys):
        x = max(vx1 + 12, x_kw + 7) + 7 * k
        ends = []
        for q in (qa, qb):
            if q is None:
                ends.append(((vx1, cy), (cx + R * sc, cy)))
            else:
                sx, sy = sheet(q)
                ends.append(((sx + q[2] * sc, sy), (sx + q[2] * sc, sy)))
        (pa, ka), (pb, kb) = sorted(ends, key=lambda e: e[0][1])
        cols.append([pa, pb, ka, kb, x, val])

    def text_at(lo, hi, mid, tw, blocked):  # 数字在两界线之间、避开外层尺寸的界线；放不下写到外侧
        cands = [mid + sg * 0.5 * j for j in range(0, 80) for sg in ((1, -1) if j else (1,))]
        cands = [c for c in cands if lo + tw / 2 + 1 <= c <= hi - tw / 2 - 1]
        cands += [hi + 1.5 + tw / 2 + 0.5 * j for j in range(10)] + [lo - 1.5 - tw / 2 - 0.5 * j for j in range(10)]
        return next((c for c in cands if not any(abs(c - e) < tw / 2 + 0.8 for e in blocked)), mid)
    for k, (pa, pb, ka, kb, y, val) in enumerate(rows):
        txt = f"{val:g}"
        tw = text_width(txt, 3.5)
        outer = [q[0] for r in rows[k + 1:] for q in r[:2]]
        tx = text_at(pa[0], pb[0], (pa[0] + pb[0]) / 2, tw, outer)
        plan.dims.append(Dim("top", "linear", ha, val, txt, f"cpos:{ha}={val:g}", None,
                             {"hubkw": True, "cpos": True, "orient": "h", "sheet_pts": [pa, pb],
                              "pick_pts": [ka, kb], "sheet_pos": (round(tx, 2), round(y, 2))}))
    for k, (pa, pb, ka, kb, x, val) in enumerate(cols):
        txt = f"{val:g}"
        tw = text_width(txt, 3.5)
        outer = [q[1] for c_ in cols[k + 1:] for q in c_[:2]]
        ty = text_at(pa[1], pb[1], (pa[1] + pb[1]) / 2, tw, outer)
        plan.dims.append(Dim("top", "linear", va, val, txt, f"cpos:{va}={val:g}", None,
                             {"hubkw": True, "cpos": True, "orient": "v", "sheet_pts": [pa, pb],
                              "pick_pts": [ka, kb], "sheet_pos": (round(x, 2), round(ty, 2))}))


def _disc_keyway_sheet(plan: "DrawingPlan", p: ResolvedPart, spec: DrawingSpec) -> None:
    """圆盘俯视图上的轮毂键槽：去掉型腔通用标注（宽×高）和型腔坐标，改注槽宽 b（JS9）与 d + t2（GB/T 1095），
    与齿轮/套类同一规则（hub_keyway_dims）。"""
    hk = disc_hub_keyway(p)
    v = next((v_ for v_ in plan.views if v_.type == "top"), None)
    if hk is None or v is None:
        return
    name = hk["pocket"]["name"]
    pr = hk["pocket"]["profile"]
    ha, va = VIEW_AXES["top"]
    lo = (vrange(p.bbox, ha)[0], vrange(p.bbox, va)[0])
    corner = {ha: vc((pr.bbox2d[0], pr.bbox2d[2], 0), ha) - lo[0], va: vc((pr.bbox2d[0], pr.bbox2d[2], 0), va) - lo[1]}
    drop = {f"ord:top.{ax}={round(val, 3):g}" for ax, val in corner.items()}
    keep_ord = {d.ref for d in plan.dims if d.kind == "ordinate" and d.ref in drop
                and any(o is not d and o.kind == "ordinate" and o.ref == d.ref for o in plan.dims)}
    plan.dims[:] = [d for d in plan.dims if not (d.view == "top" and d.kind == "callout" and d.ref == name)
                    and not (d.kind == "ordinate" and d.ref in drop and d.ref not in keep_ord and not _ord_shared(plan, p, d))]
    ex, ey = _uv_sheet(v, p.bbox, (vc((*hk["center"], 0), ha), vc((*hk["center"], 0), va)))
    sc = v.scale
    rings = (hk["rb"] * sc, p.profile.data["diameter"] / 2 * sc) + tuple(
        bs["profile"].data["diameter"] / 2 * sc for bs in p.bosses if bs["profile"].shape == "circle")
    rings += tuple(h.circular["pcd"] / 2 * sc for h in p.holes if h.circular)
    circles = tuple((*_uv_sheet(v, p.bbox, (vc(i.xyz, ha), vc(i.xyz, va))), h.max_dia / 2 * sc + 3.0)
                    for h in p.holes if h is not hk["bore"] for i in h.instances)

    def dev(t):
        return t if spec.fit_deviations else t.split("(")[0]
    vx1 = v.origin_on_sheet[0] + v.size_mm[0] / 2
    skip = [(vx1 - 1.0, vx1 + 14.0)] if any(d.view == "top" and d.kind == "ordinate" and d.axis == va
                                             for d in plan.dims) else []  # 右侧坐标值引线与数字
    for sec in plan.sections:  # 阶梯剖的剖切线折角（竖直粗短画）在槽深尺寸的高度范围内
        if sec.parent != "top" or len(sec.cut_points) < 2:
            continue
        cps = [_uv_sheet(v, p.bbox, (vc(q, ha), vc(q, va))) for q in sec.cut_points]
        y_lo, y_hi = ey - hk["rb"] * sc - 2, ey + hk["top"] * sc + 2
        for (xa_, ya_), (xb_, yb_) in zip(cps, cps[1:]):
            if abs(xa_ - xb_) < 1e-6 and min(ya_, yb_) < y_hi and max(ya_, yb_) > y_lo:
                skip.append((xa_ - 8.0, xa_ + 8.0))  # 折角粗短画的水平臂约 4 mm、转角外侧的字母
    for d in hub_keyway_dims("top", ex, ey, sc, hk["rb"], hk["w"], hk["top"], name, dev, rings=rings, circles=circles,
                             x_skip=skip):
        d.extra["hubkw"] = True
        plan.dims.append(d)


def _plate_gtol_dx_retry(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """零件图（非轴类）面上的几何公差框格（引线竖直）出图检查仍被线穿过（框格右伸跨过总体尺寸的尺寸界线等）：
    框格沿行整体左移（引线仍在框格内，frame_dx 左移为正，CAD 端 gtol_frame_pos 同用），必要时箭头沿面挪到别的实体段，
    由近及远、严格变好才改。"""
    gs = [d for d in plan.dims if d.kind == "gtol" and (d.extra or {}).get("attach") != "callout"
          and tuple((d.extra or {}).get("normal", (0, 1))) in ((0, 1), (0, -1)) and (d.extra or {}).get("sheet_pos")]
    if not gs:
        return
    from ..render_gdt import _widths
    from ..render_svg import render

    def score():
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6
        return 10 * (len(out["crossings"]) + len(out["collisions"]) + len(out.get("frame_clashes") or [])) \
            + len(out.get("dash_crossings") or []) + 10 * len(out.get("outside") or [])
    n0 = score()
    if n0 == 0:
        return
    vmap = {v.type: v for v in plan.views if v.type in VIEW_AXES}
    for d in gs:
        w = sum(_widths(d.extra["cells"]))
        ex0, at0 = dict(d.extra), d.at
        (sx, sy), (px, py) = ex0["sheet_at"], ex0["sheet_pos"]
        face = d.ref.split("@face:")[-1] if "@face:" in d.ref else None
        anchors = [(at0, (sx, sy))]
        if face and d.view in vmap and d.at is not None:  # 箭头沿面挪到别的实体段（_face_anchor 按比例取点，避开孔口）
            for k in range(1, 20):
                fa = _face_anchor(face, [vmap[d.view]], p.bbox, "gtol", p, frac=k / 20)
                if fa is None or fa[0] != d.view:
                    continue
                q = _uv_sheet(vmap[d.view], p.bbox, fa[1])
                if all(abs(q[0] - a[1][0]) > 0.5 for a in anchors):
                    anchors.append((fa[1], (round(q[0], 2), round(q[1], 2))))
            # 窄实体段（孔与孔之间不足 4 mm，_face_anchor 留 2 mm 余量后排除了）：取段中点，段宽 ≥ 1.5 mm 即可
            v_ = vmap[d.view]
            ha, va = VIEW_AXES[v_.type]
            ti = 0 if abs(d.extra.get("normal", (0, 1))[0]) < 0.5 else 1
            ax_ = (ha, va)[ti]
            lo_, hi_ = vrange(p.bbox, ax_)
            dep = next((a_ for a_ in "xyz" if a_ not in (ha[-1], va[-1])), None)
            segs = []
            # 剖切深度内的孔口（剖视实际断开处）；全剖视图后方的孔也画出孔口，再按全部孔口分一遍（候选都逐个出图评分）
            for dep_ in dict.fromkeys((dep if p.base_type == "extrude" else None, None)):
                cur, ss = lo_, []
                for a_, b_ in sorted(_face_gaps(face, p, ax_, depth=dep_)):
                    if a_ > cur:
                        ss.append((cur, a_))
                    cur = max(cur, b_)
                ss.append((cur, hi_))
                segs += [s_ for s_ in ss if len(ss) > 1 or not (s_[0] <= lo_ + 1e-6 and s_[1] >= hi_ - 1e-6)]
            for a_, b_ in segs:
                edge = a_ <= lo_ + 1e-6 or b_ >= hi_ - 1e-6  # 贴面端的实体段：够宽（≥ 2 mm）也可取，箭头离角 ≥ 1 mm
                if (b_ - a_) * v_.scale < (2.0 if edge else 1.5):
                    continue
                t_ = (a_ + b_) / 2
                uw = (t_, d.at[1]) if ti == 0 else (d.at[0], t_)
                q = _uv_sheet(v_, p.bbox, uw)
                if all(abs(q[0] - a[1][0]) > 0.5 for a in anchors):
                    anchors.append((uw, (round(q[0], 2), round(q[1], 2))))
        anchors.sort(key=lambda a: abs(a[1][0] - sx))
        ext_x = [q[0] for o in plan.dims if o.view == d.view and o.kind == "linear" and (o.extra or {}).get("orient") == "h"
                 for q in (o.extra or {}).get("sheet_pts", [])]  # 水平尺寸的竖直尺寸界线：框格左右边框不与它重合
        best = (n0, None)
        for at_, (qx, qy) in anchors:
            for k in range(0, int((w - 4.5) / 1.5) + 1):
                if at_ is at0 and k == 0:
                    continue
                fx0 = qx - 3.5 - 1.5 * k
                if any(abs(x_ - fx0) < 1.0 or abs(x_ - fx0 - w) < 1.0 for x_ in ext_x):
                    continue
                d.at = at_
                d.extra = {**ex0, "sheet_at": (qx, qy), "sheet_pos": (qx, round(qy + py - sy, 2)),
                           "frame_dx": round(1.5 * k, 2)}
                n = score()
                if n < best[0]:
                    best = (n, (at_, dict(d.extra)))
                    if n == 0:
                        break
            if best[0] == 0:
                break
        d.at, d.extra = (best[1] if best[1] else (at0, ex0))
        n0 = best[0]
        if n0 == 0:
            return


def _hub_w_retry(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """圆盘轮毂键槽宽 b 的尺寸数字（写在左尺寸界线外）仍被线穿过/压字（剖切符号转折处、引出标注横线等）：
    尺寸线连同数字逐 1.5 mm 上移（尺寸界线加长），或换到右尺寸界线外，严格变好才改。"""
    ds = [d for d in plan.dims if d.view == "top" and (d.extra or {}).get("hubkw") and d.ref.endswith("_w")]
    if not ds:
        return
    from ..render_svg import render

    def score(text):
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6, True
        hard = list(out["crossings"]) + [t for pair in out["collisions"] for t in pair]
        return 10 * len(hard) + len(out.get("dash_crossings") or []) + len(out.get("outside") or []), text in hard
    for d in ds:
        n0, mine = score(d.text)
        if n0 == 0 or not mine:
            continue
        ex0 = dict(d.extra)
        (x0, _), (x1, _) = ex0["sheet_pts"]
        tx, ty = ex0["sheet_pos"]
        # 别的水平线（剖切符号横段、竖直尺寸的水平尺寸界线）：尺寸线不与它们重合（出图检查只查线压字）
        hy = [q[1] for o in plan.dims if o is not d and o.view == d.view and o.kind == "linear"
              and (o.extra or {}).get("orient") == "v" for q in (o.extra or {}).get("sheet_pts", [])]
        vv = next((v for v in plan.views if v.type == d.view), None)
        if vv is not None:
            for sec in plan.sections:
                if getattr(sec, "parent", None) == d.view and getattr(sec, "cut_points", None):
                    ha, va = VIEW_AXES[d.view]
                    hy += [_uv_sheet(vv, p.bbox, (vc(q, ha), vc(q, va)))[1] for q in sec.cut_points]
        best = (n0, None)
        for x_ in (tx, x0 + x1 - tx):
            for k in range(0, 9):
                if x_ == tx and k == 0 or any(abs(ty + 1.5 * k - y_) < 1.5 for y_ in hy):
                    continue
                d.extra = {**ex0, "sheet_pos": (round(x_, 2), round(ty + 1.5 * k, 2))}
                n, _ = score(d.text)
                if n < best[0]:
                    best = (n, dict(d.extra))
                    if n == 0:
                        break
            if best[0] == 0:
                break
        d.extra = best[1] or ex0


def _hub_t2_retry(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """圆盘轮毂键槽的 d + t2 尺寸在出图检查里仍被线穿过/压字（孔径引出标注的斜引线等，键槽尺寸排定在引出标注之前）：
    数字沿尺寸线上下挪（先 ±4.5 mm，再至 ±15 mm 或两箭头之间），竖直尺寸线逐 1.5 mm 外移（至多 18 mm），或换到键槽左侧对称位置（至多再外移 6 mm；左尺寸界线从槽底左角引出），
    严格变好才改。离孔太远的位置不试：尺寸线会横穿别的引线，读图时认不出是哪个槽的尺寸。"""
    ds = [d for d in plan.dims if d.view == "top" and (d.extra or {}).get("hubkw") and d.ref.endswith("_t")]
    if not ds:
        return
    from ..render_svg import render

    def score(text):
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6, True
        hard = list(out["crossings"]) + [t for pair in out["collisions"] for t in pair]
        return 10 * len(hard) + len(out.get("dash_crossings") or []) + len(out.get("outside") or []), text in hard
    for d in ds:
        n0, mine = score(d.text)
        if n0 == 0:
            continue  # 不只自己被压：它的尺寸界线穿过孔 Ra 等别人的文字时也挪（换到左侧常能让开）
        ex0 = dict(d.extra)
        (xa, ya), (xk, yk) = ex0["sheet_pts"]  # 孔底象限点、槽底右角
        xt, ty = ex0["sheet_pos"]
        w = xk - xa
        # 先原位沿尺寸线上下挪数字（压的常是别的尺寸的水平界线），再横向外移/换左侧
        cands = [(1, xt, dy) for dy in (-1.5, 1.5, -3.0, 3.0, -4.5, 4.5)] + \
            [(1, xt + 1.5 * k, dy) for k in range(1, 13) for dy in (0.0, -2.0, 2.0)] + \
            [(-1, 2 * xa - xt - 1.5 * k, dy) for k in range(0, 5) for dy in (0.0, -2.0, 2.0)]
        # 再试数字沿尺寸线挪得更远（让开别的尺寸的水平界线）、或放在两箭头之间（尺寸线够长时）
        ym = (ya + yk) / 2
        cands += [(1, xt, s_ * 1.5 * k) for k in range(4, 11) for s_ in (1, -1)] + \
            [(sd, xt if sd > 0 else 2 * xa - xt, ym - ty + dy) for sd in (1, -1) for dy in (0.0, -3.0, 3.0, -6.0, 6.0)]
        # 左侧再外移到 18 mm（让开分布圆上的孔与其中心线），数字原位或在两箭头之间
        y_lo, y_hi = min(ya, yk) - 2, max(ya, yk) + 2
        sym = []  # 别的符号（粗糙度、基准、框格）的引出端/引线横段：远处的竖直尺寸线不从它们上面穿过（出图检查只查文字）
        for o in plan.dims:
            eo = o.extra or {}
            if o is d or o.view != d.view or o.kind not in ("roughness", "datum", "gtol") or "sheet_pos" not in eo:
                continue
            (sx_, sy_), (px_, py_) = eo.get("sheet_at", eo["sheet_pos"]), eo["sheet_pos"]
            sym.append((min(sx_, px_) - 5, max(sx_, px_) + 5, min(sy_, py_) - 1, max(sy_, py_) + 9))
        def ext_hit(c):  # 左侧：两条水平尺寸界线（孔底、槽底）从尺寸线引到孔/槽，不穿过别的符号（基准三角形等）
            return any(c_ - 0.5 <= y_ <= e_ - 8.5 and a_ < max(xa, xa - w) and b_ > c[1]
                       for a_, b_, c_, e_ in sym for y_ in (ya, yk))
        far = [(-1, 2 * xa - xt - 1.5 * k, dy) for k in range(5, 13) for dy in (0.0, ym - ty)]
        cands += [c for c in far if not ext_hit(c)
                  and not any(a_ <= c[1] <= b_ and c_ < y_hi and e_ > y_lo for a_, b_, c_, e_ in sym)]
        best = (n0, None)
        for side, x_, dy in cands:
            pts = [(xa, ya), (round(xa + side * w, 2), yk)]
            d.extra = {**ex0, "sheet_pts": pts, "sheet_pos": (round(x_, 2), round(ty + dy, 2))}
            n, _ = score(d.text)
            if n < best[0]:
                best = (n, dict(d.extra))
                if n == 0:
                    break
        d.extra = best[1] or ex0


def _ord_shared(plan: "DrawingPlan", p: ResolvedPart, d: Dim) -> bool:
    """坐标值还被别的要素（孔、凸台、外形顶点）用着：同值坐标只出一个，去掉会让那些要素失去定位。"""
    if d.at is None:
        return False
    for h in p.holes:
        for i in h.instances:
            ha, va = VIEW_AXES["top"]
            lo = {ha: vrange(p.bbox, ha)[0], va: vrange(p.bbox, va)[0]}
            if abs(vc(i.xyz, d.axis) - lo[d.axis] - d.value) < 1e-6:
                return True
    for bs in p.bosses:
        pr = bs["profile"]
        if pr.shape == "circle":
            ha, va = VIEW_AXES["top"]
            lo = {ha: vrange(p.bbox, ha)[0], va: vrange(p.bbox, va)[0]}
            if abs(vc((*pr.data["center"], 0), d.axis) - lo[d.axis] - d.value) < 1e-6:
                return True
    return False


def hub_keyway_dims(view: str, ex: float, cy: float, sc: float, rb: float, w: float, top: float, name: str, dev,
                    rings: tuple[float, ...] = (), circles: tuple[tuple[float, float, float], ...] = (),
                    x_skip: list[tuple[float, float]] | None = None) -> list[Dim]:
    """端视图上的轮毂键槽尺寸（GB/T 1095）：槽宽 b（JS9）与 d + t2（上偏差按 b）。键槽在端视图上方。
    ex, cy = 端视图中心（图纸 mm）；top = 槽底到轴线（模型 mm）；dev(text) 决定是否保留偏差。齿轮盘与套类共用。
    rings = 端视图上同心实线圆的图上半径（齿根圆、齿顶圆、外圆…）：文字压圆时槽宽文字上移、槽深尺寸线外移。"""
    from ..standards import tol_text

    cs = [(ex, cy, r) for r in rings] + list(circles)  # circles = 端视图上其他实线圆（分布孔等）(x, y, r)

    def on_ring(b):
        for x0, y0, r in cs:
            dx = max(b[0] - x0, 0.0, x0 - b[2])
            dy = max(b[1] - y0, 0.0, y0 - b[3])
            far = max(abs(b[0] - x0), abs(b[2] - x0)) ** 2 + max(abs(b[1] - y0), abs(b[3] - y0)) ** 2
            if (dx * dx + dy * dy) ** 0.5 - 0.6 < r < far ** 0.5 + 0.6:
                return True
        return False
    yk = cy + top * sc
    tw_ = dev(tol_text(w, "JS9"))
    tx = ex - w / 2 * sc - 1.5 - text_width(tw_, 3.5) / 2  # 文字放在左尺寸界线之外，不压中心线与界线
    yt = yk + 8
    for k in range(60):  # 槽宽文字压同心圆：逐 1 mm 上移（尺寸线随之，界线加长）
        if not on_ring((tx - text_width(tw_, 3.5) / 2, yk + 8 + k - 0.7, tx + text_width(tw_, 3.5) / 2, yk + 8 + k + 3.8)):  # 带偏差的文字框更高
            yt = yk + 8 + k
            break
    yw = (yk + cy + (rb * rb - w * w / 4) ** 0.5 * sc) / 2  # 键槽侧壁中点
    out = [Dim(view, "linear", "x", w, tw_, f"{name}_w", None, {
        "sheet_pts": [(round(ex - w / 2 * sc, 2), round(yk, 2)), (round(ex + w / 2 * sc, 2), round(yk, 2))],
        "pick_pts": [(round(ex - w / 2 * sc, 2), round(yw, 2)), (round(ex + w / 2 * sc, 2), round(yw, 2))],
        "sheet_pos": (round(tx, 2), round(yt, 2)), "orient": "h"})]
    t = 0.1 if w <= 6 else 0.2  # GB/T 1095 轮毂槽深 t2 上偏差
    tt = dev(f"{top + rb:g}(+{t:g}/0)")
    half = text_width(tt, 3.5) / 2
    ty = max(cy + (top - rb) / 2 * sc, cy + half + 1.5)  # 文字不压水平中心线
    if ty + half > yk - 1:  # 也不压槽底的尺寸界线：放不下就移到尺寸界线之外（上方），尺寸线延长
        ty = yk + 1.5 + half
    xt = ex + rb * sc + 8
    for k in range(80):  # 槽深文字压同心圆：尺寸线逐 1 mm 外移
        x_ = ex + rb * sc + 8 + k
        if any(a_ < x_ + 0.35 and x_ - 2.8 < b_ for a_, b_ in x_skip or ()):  # 坐标尺寸引线带、剖切线折角等：整体跳过
            continue
        if not on_ring((x_ - 2.8, ty - half, x_ + 0.35, ty + half)) and all(abs(x_ - ex - r) > 1.5 for r in rings):  # 也不贴着同心圆切过
            xt = x_
            break
    out.append(Dim(view, "linear", "y", top + rb, tt, f"{name}_t", None, {
        "sheet_pts": [(round(ex, 2), round(cy - rb * sc, 2)), (round(ex + w / 2 * sc, 2), round(yk, 2))],
        "pick_pts": [(round(ex, 2), round(cy - rb * sc, 2)), (round(ex, 2), round(yk, 2))],  # 孔底象限点、槽底中点
        "sheet_pos": (round(xt, 2), round(ty, 2)), "orient": "v"}))
    return out
