"""轴类尺寸数字与引线避让。"""
from __future__ import annotations

import math

from ..ir.resolve import ResolvedPart
from .base import MARGIN, _tbh, _view_box
from .geometry import _box_hit, _seg_box, _seg_cross, text_width
from .shaft_common import _label_row_spans, RA_ON_DIM_GAP, ra_on_dim_len, _shaft_dia_label, shaft_sx, TRACK_DY
from .shaft_placement import bore_dia_overflow, shaft_dia_overflow, shaft_dia_place, shaft_dia_text_box, shaft_dia_z
from .sheet_space import gtol_frame_pos, notes_box


def _shaft_gear_lines(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """齿轮轴主视图的齿轮段（GB/T 4459.2 外形视图）：分度线细点画线（两端伸出端面 2 mm）、齿根线细实线，
    都不是模型几何，规划层给出图纸坐标写入 plan.lines，预览/SW/Creo 共用。
    尺寸数字不得被图线穿过（GB/T 4458.4）：穿过直径竖写文字处断开。"""
    fv = next((v for v in plan.views if v.type == "front"), None)
    gears = [f for f in p.shaft_features if f["kind"] == "gear"]
    if fv is None or not gears:
        return
    sc, cy = fv.scale, fv.origin_on_sheet[1]
    boxes = []
    for d in plan.dims:
        ex = d.extra or {}
        if d.view == "front" and d.kind == "diameter" and d.ref.startswith("step"):
            i = int(d.ref[4:].split("_")[0])
            boxes.append(shaft_dia_text_box(p, i, fv, d.text, ex.get("over_at")))

    def pieces(xa, xb, y):
        gaps = sorted((b[0] - 0.8, b[2] + 0.8) for b in boxes if b[1] - 0.3 < y < b[3] + 0.3 and b[0] < xb and xa < b[2])
        out, x = [], xa
        for g0, g1 in gaps:
            if g0 > x + 0.5:
                out.append((x, min(g0, xb)))
            x = max(x, g1)
        if xb > x + 0.5:
            out.append((x, xb))
        return out
    for f in gears:
        xa, xb = sorted((shaft_sx(fv, None, f["z0"]), shaft_sx(fv, None, f["z1"])))
        for sg in (1, -1):
            for r, style, ext in ((f["pd"] / 2, "center", 2.0), (f["df"] / 2, "thin", 0.0)):
                y = round(cy + sg * r * sc, 2)
                for a, b in pieces(xa - ext, xb + ext, y):
                    plan.lines.append({"view": "front", "pts": [(round(a, 2), y), (round(b, 2), y)], "style": style,
                                       "ref": f"{f['name']}:{'pitch' if style == 'center' else 'root'}"})


def _shaft_top_num_clear(plan: "DrawingPlan") -> None:
    """主视图上方（键槽/环槽/孔深定位行）写在两界线之间的数字，被竖直线穿过时在两界线之间平移到最近的空处，
    写入 text_x（预览与 CAD 共用）。竖线：其它水平尺寸的尺寸界线、几何公差框格竖引线、伸出轮廓的直径线（连同竖写文字）。"""
    fv = next((v for v in plan.views if v.type == "front"), None)
    if fv is None:
        return
    vlines = []  # (x0, x1, y0, y1)
    tboxes = []  # 竖写文字框（伸出轮廓的直径文字）：数字写到界线外时，延长的尺寸线也不能穿过它们
    for o in plan.dims:
        eo = o.extra or {}
        if o.view != "front":
            continue
        if o.kind == "linear" and eo.get("orient") == "h" and "sheet_pts" in eo and "sheet_pos" in eo:
            y_ = eo["sheet_pos"][1]
            vlines += [(q[0] - 0.3, q[0] + 0.3, min(q[1], y_), max(q[1], y_) + 2) for q in eo["sheet_pts"]]
        elif o.kind == "gtol" and "sheet_at" in eo and "sheet_pos" in eo:
            xl = (eo.get("elbow") or {}).get("x_leader", eo["sheet_at"][0])
            vlines.append((xl - 0.3, xl + 0.3, min(eo["sheet_at"][1], eo["sheet_pos"][1]), max(eo["sheet_at"][1], eo["sheet_pos"][1])))
        elif o.kind == "diameter" and eo.get("orient") == "v" and "sheet_pts" in eo:
            x_ = eo["sheet_pts"][0][0]
            ys = [q[1] for q in eo["sheet_pts"]]
            if eo.get("over_at") is not None:  # 文字整段在轮廓外：线延到文字末端，文字在线左侧约 4.5 mm
                oa = eo["over_at"]
                ys += [oa, oa + text_width(o.text, 3.5)]
                vlines.append((x_ - 4.8, x_ - 0.6, min(oa, oa + text_width(o.text, 3.5)), max(oa, oa + text_width(o.text, 3.5))))
                tboxes.append((x_ - 4.8, x_ - 0.6, min(oa, oa + text_width(o.text, 3.5)), max(oa, oa + text_width(o.text, 3.5))))
            vlines.append((x_ - 0.3, x_ + 0.3, min(ys), max(ys)))
    rows = [d for d in plan.dims if d.view == "front" and d.kind == "linear" and d.axis == "z"
            and d.ref != "overall_z" and not d.ref.startswith("step") and "sheet_pts" in (d.extra or {})
            and "sheet_pos" in (d.extra or {})]
    for d in rows:
        ex = d.extra
        xa, xb = sorted(q[0] for q in ex["sheet_pts"])
        tw = text_width(d.text, 3.5)
        outside = tw > xb - xa - 1  # 写在界线外的短数字（与 render_shaft._hdim 同一判据）：只在左右两侧之间换
        y = ex["sheet_pos"][1]
        own = {round(q[0], 2) for q in ex["sheet_pts"]}
        obs = [(a, b) for a, b, y0, y1 in vlines if y0 < y + 3.8 and y + 0.5 < y1
               and not (b - a < 1 and round((a + b) / 2, 2) in own)]
        for o in plan.dims:  # 引出标注（环槽、倒角、横孔…）的斜引线：在数字高度带内占的横向范围
            lb = (o.extra or {}).get("label") if o.view == "front" else None
            if lb and "anchor" in lb and "elbow" in lb:
                (x1_, y1_), (x2_, y2_) = lb["anchor"], lb["elbow"]
                ya_, yb_ = max(min(y1_, y2_), y + 0.5), min(max(y1_, y2_), y + 3.8)
                if ya_ < yb_ and abs(y2_ - y1_) > 1e-6:
                    xs_ = [x1_ + (x2_ - x1_) * (yy - y1_) / (y2_ - y1_) for yy in (ya_, yb_)]
                    obs.append((min(xs_) - 0.3, max(xs_) + 0.3))
        for o in rows:  # 同一行别的数字
            eo = o.extra
            if o is not d and abs(eo["sheet_pos"][1] - y) < 3.5:
                oc, ot = eo.get("text_x", eo["sheet_pos"][0]), text_width(o.text, 3.5)
                obs.append((oc - ot / 2, oc + ot / 2))
        free = lambda c_: not any(a - 0.4 < c_ + tw / 2 and c_ - tw / 2 < b + 0.4 for a, b in obs)  # noqa: E731
        if outside and "text_x" not in ex:
            # 预览默认写右侧界线外（同一行有字时改左侧），但看不到框格竖引线等：两侧都空着才交给预览，否则这里定位置
            cr, cl = xb + 1.5 + tw / 2, xa - 1.5 - tw / 2
            if free(cr) and free(cl):
                continue
            c0 = cr
        else:
            c0 = ex.get("text_x", ex["sheet_pos"][0])
            if free(c0):
                continue
        def put_outside():
            W_ = plan.sheet_size[0]
            sides = [(xa - 1.5 - tw / 2, -1), (xb + 1.5 + tw / 2, 1)]
            if c0 > xb:
                sides.reverse()
            sides.sort(key=lambda t: abs(t[0] - c0) > 1)  # 本侧先：再往外挪（尺寸线随之延长）
            alt = [c + sg * k * 0.5 for c, sg in sides for k in range(9)] \
                + [c + sg * k * 0.5 for c, sg in sides for k in range(9, 25)]  # 近处都挡住：再往外（越过一两根框格引线）
            alt = [c for c in alt if 7 < c - tw / 2 and c + tw / 2 < W_ - 7]

            def ext_ok(c_):  # 尺寸线从界线延长到数字：这一段不穿竖写文字
                e0, e1 = (c_ - tw / 2, xa) if c_ < xa else (xb, c_ + tw / 2)
                return not any(a < e1 and e0 < b and y0 < y + 0.3 and y - 0.3 < y1 for a, b, y0, y1 in tboxes)
            ok_ = [c for c in alt if free(c) and ext_ok(c)]
            if ok_:
                d.extra = {**ex, "text_x": round(ok_[0], 2), "sheet_pos": (round(ok_[0], 2), y)}
        if outside:
            put_outside()
            continue
        lo, hi = xa + tw / 2 + 0.8, xb - tw / 2 - 0.8
        cands = [lo + k * 0.25 for k in range(int((hi - lo) / 0.25) + 1)]
        ok = [c for c in cands if free(c)]
        if ok:
            c = min(ok, key=lambda c_: abs(c_ - c0))
            d.extra = {**ex, "text_x": round(c, 2), "sheet_pos": (round(c, 2), y)}
        else:  # 界线之间被别的界线隔得放不下：写到界线外侧
            put_outside()


def _shaft_label_rows(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """环槽/退刀槽/倒角引线标注同在主视图上方一行：相邻两个文字相压时，其中一个上移一行（5.5 mm）。
    先试“左边那个上移”（其引线一般在右边文字左侧），引线穿过别的标注文字时改试“右边那个上移”，取穿得少的。"""
    names = {"chamfer"} | {f["name"] for f in p.shaft_features}
    ds = [d for d in plan.dims if d.kind == "callout" and d.ref in names and "elbow" in (d.extra or {}).get("label", {})]
    if len(ds) < 2:
        return

    def run(order):
        out, placed = {}, []
        for d in order:
            lb = d.extra["label"]
            x0, x1 = sorted((lb["elbow"][0], lb["end"][0]))
            dy = 0.0
            while any(x0 < b_[2] + 1 and b_[0] - 1 < x1 and lb["elbow"][1] + dy < b_[3] and b_[1] < lb["elbow"][1] + dy + 4.5
                      for b_ in placed) and dy < 30:
                dy += 5.5
            if dy:
                lb = {**lb, "elbow": (lb["elbow"][0], round(lb["elbow"][1] + dy, 2)),
                      "end": (lb["end"][0], round(lb["end"][1] + dy, 2)),
                      "text_at": (lb["text_at"][0], round(lb["text_at"][1] + dy, 2))}
            out[id(d)] = lb
            placed.append((x0, lb["elbow"][1], x1, lb["elbow"][1] + 4.5))
        return out

    nums = []  # 主视图上方尺寸数字（放得进界线之间的，居中）：引线穿过它们也计
    for o in plan.dims:
        eo = o.extra or {}
        if o.view == "front" and o.kind == "linear" and eo.get("orient") == "h" and "sheet_pts" in eo and "sheet_pos" in eo \
                and o.ref != "overall_z" and not o.ref.startswith("step"):
            xa_, xb_ = sorted(q[0] for q in eo["sheet_pts"])
            tw_ = text_width(o.text, 3.5)
            if tw_ <= xb_ - xa_ - 1:
                c_ = eo.get("text_x", (xa_ + xb_) / 2)
                nums.append((c_ - tw_ / 2, eo["sheet_pos"][1] + 0.5, c_ + tw_ / 2, eo["sheet_pos"][1] + 3.8))

    def crossings(res):
        boxes = {k: (min(lb["elbow"][0], lb["end"][0]), lb["elbow"][1] + 0.3, max(lb["elbow"][0], lb["end"][0]),
                     lb["elbow"][1] + 4.2) for k, lb in res.items()}
        return sum(1 for k, lb in res.items() for k2, bx in boxes.items()
                   if k2 != k and _seg_box(lb["anchor"], lb["elbow"], bx))

    def num_x(res):
        return sum(1 for lb in res.values() for bx in nums if _seg_box(lb["anchor"], lb["elbow"], bx))
    W = plan.sheet_size[0]
    orig = {id(d): d.extra["label"] for d in ds}

    def flipped(lb):  # 反向书写：引线斜向另一侧，文字写在另一边
        ax, _ = lb["anchor"]
        w = abs(lb["end"][0] - lb["elbow"][0])
        y = lb["elbow"][1]
        if lb["end"][0] >= lb["elbow"][0]:  # 原向右 → 向左
            ex = ax - 6
            out = {**lb, "elbow": (ex, y), "end": (ex - w, y), "text_at": (ex - w + 0.5, lb["text_at"][1]), "dir": -1}
        else:
            ex = ax + 6
            out = {**lb, "elbow": (ex, y), "end": (ex + w, y), "text_at": (ex + 0.5, lb["text_at"][1]), "dir": 1}
        lo, hi = sorted((out["elbow"][0], out["end"][0]))
        return out if lo > MARGIN + 2 and hi < W - MARGIN - 2 else None

    def total(res):
        return (crossings(res), num_x(res), sum(res[k]["elbow"][1] - orig[k]["elbow"][1] for k in res))
    best, best_key = None, None
    n_ = len(ds)
    for mask in (range(1 << n_) if n_ <= 6 else (0,)):
        alt = {}
        ok = True
        for k, d in enumerate(ds):
            lb = orig[id(d)]
            if mask >> k & 1:
                lb = flipped(lb)
                if lb is None:
                    ok = False
                    break
            alt[id(d)] = lb
        if not ok:
            continue
        for d in ds:
            d.extra = {**d.extra, "label": alt[id(d)]}
        for sg in (-1, 1):
            res = run(sorted(ds, key=lambda d: sg * d.extra["label"]["anchor"][0]))
            key = (*total(res), bin(mask).count("1"))
            if best_key is None or key < best_key:
                best, best_key = res, key
        if best_key[0] == 0 and best_key[1] == 0 and best_key[2] == 0:
            break
    for d in ds:
        d.extra = {**d.extra, "label": best[id(d)]}


def _shaft_num_dodge(plan: "DrawingPlan", p: ResolvedPart, X, y_top: float, y_bot: float, sc: float) -> None:
    """伸出轮廓的直径尺寸线（竖直）正好穿过上方键槽/环槽尺寸行或下方链式尺寸行的数字时，
    该数字在自己的尺寸线上偏到直径线一侧（GB/T 4458.4 允许数字不居中），写入 extra["text_x"]。"""
    lines = []  # (x, 方向)
    bands = {}  # x → 直径线连同竖写文字的横向占位
    fv = next((v for v in plan.views if v.type == "front"), None)
    for j, (_, d_) in enumerate(p.shaft_steps):
        ov = shaft_dia_overflow(p, j, sc, _shaft_dia_label(p, j))
        if ov:
            x_ = X(shaft_dia_z(p, j, sc))
            lines.append((x_, ov))
            if fv is not None:
                tb = shaft_dia_text_box(p, j, fv, _shaft_dia_label(p, j))
                bands[x_] = (min(tb[0], x_ - 0.6), max(tb[2], x_ + 0.6))
    if not lines:
        return
    for d in plan.dims:
        ex = d.extra or {}
        if d.kind != "linear" or d.axis != "z" or "sheet_pts" not in ex or d.ref == "overall_z":
            continue
        below = d.ref.startswith("step")
        xa, xb = sorted(q[0] for q in ex["sheet_pts"])
        tw = text_width(d.text, 3.5)
        if tw > xb - xa - 1:
            continue  # 放不下的数字已移到界线外
        xc = (xa + xb) / 2
        # 直径线连同其左侧竖写文字的占位 (x − 4.8, x + 0.6)
        band = lambda x_: bands.get(x_, (x_ - 4.8, x_ + 0.6))  # noqa: E731
        hit = [x for x, ov in lines if (ov == "down") == below
               and band(x)[0] - 0.5 < xc + tw / 2 and xc - tw / 2 < band(x)[1] + 0.5]
        if not hit:
            continue
        x = hit[0]
        cands = [band(x)[0] - tw / 2 - 1, band(x)[1] + tw / 2 + 1]
        ok = [c for c in cands if xa + tw / 2 + 0.8 <= c <= xb - tw / 2 - 0.8
              and not any(band(x2)[0] - 0.5 < c + tw / 2 and c - tw / 2 < band(x2)[1] + 0.5
                          for x2, ov2 in lines if (ov2 == "down") == below)]
        if not ok:  # 界线之间偏不开：移到界线外（不压同行别的数字/界线、不压伸出的直径线）
            row = []
            for o in plan.dims:
                eo = o.extra or {}
                if o is d or o.kind != "linear" or o.axis != "z" or "sheet_pts" not in eo or o.ref == "overall_z" \
                        or o.ref.startswith("step") != below:
                    continue
                oa, ob = sorted(q[0] for q in eo["sheet_pts"])
                ot = text_width(o.text, 3.5)
                oc = eo.get("text_x", (oa + ob) / 2)
                row += [(oc - ot / 2, oc + ot / 2), (oa - 0.3, oa + 0.3), (ob - 0.3, ob + 0.3)]
            row += [(x2 - 4.5, x2 + 4.5) for x2, ov2 in lines if (ov2 == "down") == below]
            row += _label_row_spans(plan, ex["sheet_pos"][1])
            for c in (xb + 1.5 + tw / 2, xa - 1.5 - tw / 2):
                if 5.5 < c - tw / 2 and c + tw / 2 < plan.sheet_size[0] - 5.5 \
                        and not any(lo < c + tw / 2 + 0.5 and c - tw / 2 - 0.5 < hi for lo, hi in row):
                    ok = [c]
                    break
        if ok:
            c = min(ok, key=lambda c_: abs(c_ - xc))
            d.extra = {**ex, "text_x": round(c, 2), "sheet_pos": (round(c, 2), ex["sheet_pos"][1])}


def _shaft_ra_on_dim(plan: "DrawingPlan") -> None:
    """Ra 标在孔径尺寸线上（extra["on_dim"] = 尺寸 ref）：符号尖端在尺寸线上、文字末端之后 RA_ON_DIM_GAP，
    转 90°（与竖写尺寸文字同向，从右往左看），写入 sheet_at = sheet_pos = 尖端、rot = 90。预览与 CAD 共用。"""
    for r in plan.dims:
        er = r.extra or {}
        if r.kind != "roughness" or not er.get("on_dim"):
            continue
        d = next((o for o in plan.dims if o.ref == er["on_dim"] and o.view == "front"), None)
        ex = (d.extra or {}) if d else {}
        if d is None or ex.get("over_at") is None or "sheet_pts" not in ex:
            continue
        x = ex["sheet_pts"][0][0]
        tip = (round(x, 2), round(ex["over_at"] + text_width(d.text, 3.5) + RA_ON_DIM_GAP, 2))
        r.extra = {**er, "sheet_at": tip, "sheet_pos": tip, "rot": 90}


def _shaft_num_dodge_datum(plan: "DrawingPlan") -> None:
    """轴下方的基准方框（方框中心在 sheet_pos，边长约 6.6 mm）压到链式长度数字时：
    数字先在两界线之间偏到方框一侧，不行再移到界线外（不压同行数字/界线），写入 text_x。"""
    boxes, owners = [], []
    for o in plan.dims:
        eo = o.extra or {}
        if o.view == "front" and o.kind == "datum" and tuple(eo.get("normal", (0, 1))) == (0, -1) and "sheet_pos" in eo:
            bx, by = eo["sheet_pos"]
            boxes.append((bx - 3.3, by - 3.3, bx + 3.3, by + 3.3))  # 方框中心在 sheet_pos（render_shaft / SW datum_tag）
            owners.append(o)
    if not boxes:
        return
    row_dims = [d for d in plan.dims if d.view == "front" and d.kind == "linear" and d.ref.startswith("step")
                and "sheet_pts" in (d.extra or {})]
    for d in row_dims:
        ex = d.extra
        y = ex["sheet_pos"][1]
        tw = text_width(d.text, 3.5)
        xa, xb = sorted(q[0] for q in ex["sheet_pts"])
        xc = ex.get("text_x", ex["sheet_pos"][0])

        def hit(c):
            return any(b[0] < c + tw / 2 and c - tw / 2 < b[2] and b[1] < y + 4.3 and y + 0.3 < b[3] for b in boxes)
        if not hit(xc):
            continue
        row = []
        for o in row_dims:
            if o is d or abs(o.extra["sheet_pos"][1] - y) > 1:
                continue
            oa, ob = sorted(q[0] for q in o.extra["sheet_pts"])
            ot = text_width(o.text, 3.5)
            oc = o.extra.get("text_x", o.extra["sheet_pos"][0])
            row += [(oc - ot / 2, oc + ot / 2), (oa - 0.3, oa + 0.3), (ob - 0.3, ob + 0.3)]
        row += _label_row_spans(plan, y)
        cands = []
        for b in boxes:
            cands += [b[0] - tw / 2 - 0.5, b[2] + tw / 2 + 0.5]
        inside = [c for c in cands if xa + tw / 2 + 0.8 <= c <= xb - tw / 2 - 0.8 and not hit(c)]
        outside = [c for c in (xb + 1.5 + tw / 2, xa - 1.5 - tw / 2)
                   if 5.5 < c - tw / 2 and c + tw / 2 < plan.sheet_size[0] - 5.5 and not hit(c)
                   and not any(lo < c + tw / 2 + 0.5 and c - tw / 2 - 0.5 < hi for lo, hi in row)]
        ok = inside or outside
        if not ok:  # 界线外被别的基准方框挡住：缩短那个基准的引线（≥ 6 mm）把方框抬到数字之上，数字移到界线外
            for c in (xa - 1.5 - tw / 2, xb + 1.5 + tw / 2):
                if not (5.5 < c - tw / 2 and c + tw / 2 < plan.sheet_size[0] - 5.5) or \
                        any(lo < c + tw / 2 + 0.5 and c - tw / 2 - 0.5 < hi for lo, hi in row):
                    continue
                blk = [k for k, b in enumerate(boxes)
                       if b[0] < c + tw / 2 and c - tw / 2 < b[2] and b[1] < y + 4.3 and y + 0.3 < b[3]]
                lift = {}
                for k in blk:
                    eo = owners[k].extra
                    ny_ = y + 4.3 + 3.3 + 0.2
                    if eo["sheet_at"][1] - ny_ < 9.0:  # 引线（三角之下）≥ 约 3 mm
                        break
                    lift[k] = ny_
                else:
                    for k, ny_ in lift.items():
                        eo = owners[k].extra
                        owners[k].extra = {**eo, "sheet_pos": (eo["sheet_pos"][0], round(ny_, 2))}
                        b = boxes[k]
                        boxes[k] = (b[0], ny_ - 3.3, b[2], ny_ + 3.3)
                    ok = [c]
                    break
        if not ok:  # 数字两侧都挤（短段相邻都是短数字）：数字不动，压它的基准方框抬到数字行之上（引线缩短到 ≥ 4 mm）
            blk = [k for k, b in enumerate(boxes)
                   if b[0] < xc + tw / 2 and xc - tw / 2 < b[2] and b[1] < y + 4.3 and y + 0.3 < b[3]]
            ny_ = y + 4.3 + 3.3 + 0.2
            if blk and all(owners[k].extra["sheet_at"][1] - ny_ >= 6.6 for k in blk):  # 三角 2.6 + 方框半高 3.3 + 一小段引线
                for k in blk:
                    eo = owners[k].extra
                    owners[k].extra = {**eo, "sheet_pos": (eo["sheet_pos"][0], round(ny_, 2))}
                    b = boxes[k]
                    boxes[k] = (b[0], ny_ - 3.3, b[2], ny_ + 3.3)
                ok = [xc]
        if ok:
            c = min(ok, key=lambda c_: abs(c_ - xc))
            d.extra = {**ex, "text_x": round(c, 2), "sheet_pos": (round(c, 2), y)}


def _shaft_short_num_frame(plan: "DrawingPlan") -> None:
    """主视图上方放不进界线之间的短尺寸数字：默认写在右侧界线外，会出右图框时改写左侧；
    左侧贴着同行别的数字/界线（会读成一个数，如 18 与 3.5 → “183.5”）时降到低一道并写左侧。"""
    W = plan.sheet_size[0]
    for d in plan.dims:
        ex = d.extra or {}
        if d.view != "front" or d.kind != "linear" or d.axis != "z" or "sheet_pts" not in ex or "sheet_pos" not in ex \
                or d.ref == "overall_z" or d.ref.startswith("step") or "text_x" in ex:
            continue
        xa, xb = sorted(q[0] for q in ex["sheet_pts"])
        tw = text_width(d.text, 3.5)
        if tw <= xb - xa - 1 or xb + 1.5 + tw < W - 5 - 0.5:
            continue
        py = ex["sheet_pos"][1]
        c = xa - 1.5 - tw / 2
        row = []
        for o in plan.dims:
            eo = o.extra or {}
            if o is d or o.view != "front" or o.kind != "linear" or "sheet_pos" not in eo or "sheet_pts" not in eo \
                    or abs(eo["sheet_pos"][1] - py) > 1:
                continue
            ot = text_width(o.text, 3.5)
            oc = eo.get("text_x", eo["sheet_pos"][0])
            if oc - ot / 2 < c + tw / 2 + 3.0 and c - tw / 2 - 3.0 < oc + ot / 2:  # 贴着：该数字在自己的界线之间左移
                oa, ob_ = sorted(q[0] for q in eo["sheet_pts"])
                nc = min(oc, c - tw / 2 - 3.0 - ot / 2)
                if nc - ot / 2 >= oa + 0.8 and nc + ot / 2 <= ob_ - 0.8:
                    o.extra = {**eo, "text_x": round(nc, 2), "sheet_pos": (round(nc, 2), eo["sheet_pos"][1])}
                    oc = nc
            row.append((oc - ot / 2, oc + ot / 2))
        row += _label_row_spans(plan, py)
        if any(lo < c + tw / 2 + 1.5 and c - tw / 2 - 1.5 < hi for lo, hi in row):
            # 低一道；引出标注的斜引线穿过数字、或那一高度已有别的尺寸线（如第 1 道的孔深）时再往下退
            leaders = [((o.extra or {})["label"]["anchor"], (o.extra or {})["label"]["elbow"]) for o in plan.dims
                       if o.view == "front" and "anchor" in ((o.extra or {}).get("label") or {})]
            hl = []  # 别的水平尺寸线 (x0, x1, y)
            for o in plan.dims:
                eo = o.extra or {}
                if o is not d and o.view == "front" and eo.get("orient") == "h" and "sheet_pts" in eo and "sheet_pos" in eo:
                    oa, ob_ = sorted(q[0] for q in eo["sheet_pts"])
                    hl.append((oa, ob_, eo["sheet_pos"][1]))
            floor_ = max(q[1] for q in ex["sheet_pts"]) + 4  # 不低于轮廓之上 4 mm

            def free_(ly_):
                box_ = (c - tw / 2 - 0.5, ly_ + 0.3, c + tw / 2 + 0.5, ly_ + 4.0)
                if any(_seg_box(a_, e_, box_) for a_, e_ in leaders):
                    return False
                return not any(x0 < xb + 0.5 and box_[0] < x1 and ly_ - 1.0 < y_ < ly_ + 4.6 for x0, x1, y_ in hl)
            ly = next((py - k for k in (TRACK_DY, 7, 8, 11, 12) if py - k >= floor_ and free_(py - k)), py - TRACK_DY)
            d.extra = {**ex, "track": 1, "text_x": round(c, 2), "sheet_pos": (round(c, 2), round(ly, 2))}
        else:
            d.extra = {**ex, "text_x": round(c, 2), "sheet_pos": (round(c, 2), py)}


def _shaft_short_text_side(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """主视图水平尺寸数字写不进两界线之间、前面各步又没定位置（无 text_x）时，在规划层定下写在哪一侧，
    写进 extra["text_x"]：默认右侧界线外；右侧落在同一行别的数字/界线/引出标注/伸出的直径线上而左侧空时改左；
    右侧出图框时改左。预览与 CAD 都只读 text_x（原先只在预览渲染时决定，CAD 端不知道）。"""
    fv = next((v for v in plan.views if v.type == "front"), None)
    if fv is None:
        return
    sc = fv.scale
    x_max = plan.sheet_size[0] - 5
    X = lambda z: shaft_sx(fv, None, z)  # noqa: E731
    up_lines = []
    for j in range(len(p.shaft_steps)):
        if shaft_dia_overflow(p, j, sc, _shaft_dia_label(p, j)) == "up":
            x_ = X(shaft_dia_z(p, j, sc))
            up_lines.append((x_ - 4.5, x_ + 4.5))
    bore_up = []  # 内孔直径文字（孔里写不下）抬到轮廓上方的竖写框：(x0, x1, y0, y1)，只挡它高度范围内的尺寸行
    for d in plan.dims:
        eb = d.extra or {}
        if d.view == "front" and d.kind == "diameter" and d.ref.startswith("bore") and eb.get("over_at") is not None \
                and "sheet_pts" in eb:
            x_ = eb["sheet_pts"][0][0]
            bore_up.append((x_ - 4.5, x_ + 0.5, eb["over_at"], eb["over_at"] + text_width(d.text, 3.5)))
    fr = [d for d in plan.dims if d.view == "front" and d.kind == "linear" and d.at is not None]

    def spans(d, same_row):  # 同 render_shaft._row_text_spans
        out = []
        for d2 in fr:
            if d2 is d or not same_row(d2):
                continue
            a, b = sorted((X(d2.at[0]), X(d2.at[1])))
            tw = text_width(d2.text, 3.5)
            out.append(((a + b) / 2 - tw / 2, (a + b) / 2 + tw / 2) if tw <= b - a - 1 else (a, b))
            out += [(a - 0.3, a + 0.3), (b - 0.3, b + 0.3)]
        return out
    for d in fr:
        eo = d.extra or {}
        if d.ref == "overall_z" or "text_x" in eo or "sheet_pos" not in eo:
            continue
        xa, xb = sorted((X(d.at[0]), X(d.at[1])))
        tw = text_width(d.text, 3.5)
        if tw <= xb - xa - 1:
            continue
        y = eo["sheet_pos"][1]
        if d.ref.startswith("step"):
            busy = spans(d, lambda d2: d2.ref.startswith("step"))
        else:
            tr_ = eo.get("track", 0)
            busy = spans(d, lambda d2: d2.ref != "overall_z" and not d2.ref.startswith("step")
                         and (d2.extra or {}).get("track", 0) == tr_) + up_lines \
                + [(a_, b_) for a_, b_, c_, e_ in bore_up if c_ - 0.5 < y + 4.2 and y - 0.5 < e_]
            for d2 in fr:  # 更外层（track 小）尺寸的界线穿过本行
                if d2.ref != "overall_z" and not d2.ref.startswith("step") and (d2.extra or {}).get("track", 0) < tr_:
                    busy += [(X(z_) - 0.3, X(z_) + 0.3) for z_ in d2.at]
            for d2 in plan.dims:  # 引出标注水平线/文字、斜引线在本行高度
                lb_ = (d2.extra or {}).get("label") or {}
                if d2.view == "front" and d2.kind == "callout" and "elbow" in lb_:
                    (x1_, y1_), (x2_, y2_) = lb_["anchor"], lb_["elbow"]
                    (lx1_, ly_), (lx2_, _) = lb_["elbow"], lb_.get("end", lb_["elbow"])
                    if y + 0.3 < ly_ + 4.0 and ly_ - 0.3 < y + 3.4:
                        busy.append((min(lx1_, lx2_), max(lx1_, lx2_)))
                    for yy_ in (y + 0.8, y + 4.3):
                        if min(y1_, y2_) <= yy_ <= max(y1_, y2_) and abs(y2_ - y1_) > 1e-6:
                            xx_ = x1_ + (x2_ - x1_) * (yy_ - y1_) / (y2_ - y1_)
                            busy.append((xx_ - 0.5, xx_ + 0.5))
        hit_r = any(a < xb + 1.5 + tw + 1 and b > xb + 0.5 for a, b in busy)
        hit_l = any(a < xa - 0.5 and b > xa - 1.5 - tw - 1 for a, b in busy)
        out_r = xb + 1.5 + tw > x_max - 0.5
        tx = xa - 1.5 - tw / 2 if (hit_r and not hit_l or out_r) else xb + 1.5 + tw / 2
        d.extra = {**eo, "text_x": round(tx, 2)}


def _shaft_leader_dodge_nums(plan: "DrawingPlan") -> None:
    """数字让不开时改动引线：环槽/退刀槽/倒角引出标注的斜引线仍穿过主视图上方的尺寸数字（多为紧靠槽的定位尺寸），
    折点沿原方向外移 4/8/12 mm（引线更斜）或反向，取引线不穿数字、文字不压数字/别的标注、不出图框的第一个。"""
    W = plan.sheet_size[0]
    nums = []
    for o in plan.dims:
        eo = o.extra or {}
        if o.view != "front" or o.kind != "linear" or eo.get("orient") != "h" or "sheet_pts" not in eo or "sheet_pos" not in eo \
                or o.ref == "overall_z" or o.ref.startswith("step"):
            continue
        xa, xb = sorted(q[0] for q in eo["sheet_pts"])
        tw = text_width(o.text, 3.5)
        py = eo["sheet_pos"][1]
        if "text_x" in eo:
            c = eo["text_x"]
        elif tw > xb - xa - 1:
            c = xb + 1.5 + tw / 2  # 放不下：预览默认写右侧界线外
        else:
            c = (xa + xb) / 2
        nums.append((c - tw / 2 - 0.5, py + 0.3, c + tw / 2 + 0.5, py + 3.8))
    labs = [o for o in plan.dims if o.view == "front" and o.kind == "callout" and not o.ref.startswith("xh:")
            and "elbow" in ((o.extra or {}).get("label") or {}) and "anchor" in o.extra["label"]]

    def lbox(lb):
        return (min(lb["elbow"][0], lb["end"][0]), lb["elbow"][1] - 0.3, max(lb["elbow"][0], lb["end"][0]), lb["elbow"][1] + 4.2)
    for o in labs:
        lb = o.extra["label"]
        if not any(_seg_box(lb["anchor"], lb["elbow"], b) for b in nums):
            continue
        ax = lb["anchor"][0]
        ex, y = lb["elbow"]
        w = abs(lb["end"][0] - ex)
        dir0 = 1 if lb["end"][0] >= ex else -1
        off0 = ex - ax
        others = [q for q in labs if q is not o]
        for dir_, off in [(dir0, off0 + dir0 * k) for k in (4, 8, 12)] + [(-dir0, -off0 - dir0 * k) for k in (0, 4, 8)]:
            ne = ax + off
            nl = {**lb, "elbow": (round(ne, 2), y), "end": (round(ne + dir_ * w, 2), y),
                  "text_at": (round((ne if dir_ > 0 else ne - w) + 0.5, 2), lb["text_at"][1]), "dir": dir_}
            bx = lbox(nl)
            if bx[0] < 7 or bx[2] > W - 7:
                continue
            if any(_seg_box(nl["anchor"], nl["elbow"], b) for b in nums) or any(_box_hit(bx, b) > 0 for b in nums):
                continue
            if any(_box_hit(bx, lbox(q.extra["label"])) > 0 or _seg_box(q.extra["label"]["anchor"], q.extra["label"]["elbow"], bx)
                   or _seg_box(nl["anchor"], nl["elbow"], lbox(q.extra["label"])) for q in others):
                continue
            o.extra = {**o.extra, "label": nl}
            break


def _shaft_num_dodge_leaders(plan: "DrawingPlan") -> None:
    """环槽/退刀槽/倒角引出标注的斜引线穿过上方尺寸行（键槽/环槽定位）的数字：数字在自己的尺寸线上偏到引线一侧。"""
    leads = []
    for d in plan.dims:
        lb = (d.extra or {}).get("label") or {}
        if d.view == "front" and d.kind == "callout" and "elbow" in lb and "anchor" in lb:
            leads.append((tuple(lb["anchor"]), tuple(lb["elbow"])))
    if not leads:
        return

    def x_at(seg, y):
        (x1, y1), (x2, y2) = seg
        if abs(y2 - y1) < 1e-6 or not min(y1, y2) <= y <= max(y1, y2):
            return None
        return x1 + (x2 - x1) * (y - y1) / (y2 - y1)
    for d in plan.dims:
        ex = d.extra or {}
        if d.view != "front" or d.kind != "linear" or d.axis != "z" or "sheet_pts" not in ex or "sheet_pos" not in ex \
                or d.ref == "overall_z" or d.ref.startswith("step"):
            continue
        xa, xb = sorted(q[0] for q in ex["sheet_pts"])
        tw = text_width(d.text, 3.5)
        c0, py = ex["sheet_pos"]
        xs = [x for sg in leads for y in (py + 0.5, py + 2, py + 3.8) if (x := x_at(sg, y)) is not None]
        short = tw > xb - xa - 1 and "text_x" not in ex and not ex.get("track")
        if short:  # 放不下的短尺寸：预览默认放右侧界线外，按该处判断
            c0 = xb + 1.5 + tw / 2
        if not short and not any(c0 - tw / 2 - 0.6 < x < c0 + tw / 2 + 0.6 for x in xs):
            continue
        lo, hi = (min(xs), max(xs)) if xs else (c0, c0)
        row = []  # 同一行别的数字与界线
        for o in plan.dims:
            eo = o.extra or {}
            if o is d or o.view != "front" or o.kind != "linear" or o.axis != "z" or "sheet_pos" not in eo \
                    or "sheet_pts" not in eo or abs(eo["sheet_pos"][1] - py) > 1:
                continue
            ot = text_width(o.text, 3.5)
            row += [(eo["sheet_pos"][0] - ot / 2, eo["sheet_pos"][0] + ot / 2)] + \
                [(q[0] - 0.3, q[0] + 0.3) for q in eo["sheet_pts"]]
        cands = [c for c in (lo - tw / 2 - 1.2, hi + tw / 2 + 1.2) if xa + tw / 2 + 0.8 <= c <= xb - tw / 2 - 0.8]
        cands += [xb + 1.5 + tw / 2, xa - 1.5 - tw / 2]  # 界线之间偏不开：移到界线外（先界线之间）
        lrow = _label_row_spans(plan, py)  # 界线外的位置还要避开引出标注的文字/水平线
        W_ = plan.sheet_size[0]
        cands = [c for c in cands if 5.5 < c - tw / 2 and c + tw / 2 < W_ - 5.5 and not any(c - tw / 2 - 0.6 < x < c + tw / 2 + 0.6 for x in xs)
                 and not any(lo_ < c + tw / 2 + 0.5 and c - tw / 2 - 0.5 < hi_ for lo_, hi_ in row)
                 and (xa < c < xb or not any(lo_ < c + tw / 2 + 0.5 and c - tw / 2 - 0.5 < hi_ for lo_, hi_ in lrow))]
        if cands:
            c = min(cands, key=lambda c_: (not xa < c_ < xb, abs(c_ - c0)))
            d.extra = {**ex, "text_x": round(c, 2), "sheet_pos": (round(c, 2), py)}
        elif short:  # 两侧都被占（别的数字/引线）：放到轮廓与尺寸行之间的低一道，并按该道的引线位置定数字（可越过引线）
            hl_ = [(min(q[0] for q in (o.extra or {})["sheet_pts"]), max(q[0] for q in (o.extra or {})["sheet_pts"]),
                    (o.extra or {})["sheet_pos"][1]) for o in plan.dims
                   if o is not d and o.view == "front" and (o.extra or {}).get("orient") == "h"
                   and "sheet_pts" in (o.extra or {}) and "sheet_pos" in (o.extra or {})]
            floor_ = max(q[1] for q in ex["sheet_pts"]) + 4
            # 低一道：那一高度已有别的尺寸线（如第 1 道的孔深）横过数字可能的位置时换一档
            py1 = round(next((py - k for k in (7, 3, 10, 11) if py - k >= floor_ and not any(
                x0 < xb + tw + 3 and xa - tw - 3 < x1 and py - k - 1.0 < y_ < py - k + 4.6 for x0, x1, y_ in hl_)), py - 7), 2)
            xs1 = [x for sg in leads for y in (py1 + 0.5, py1 + 2, py1 + 3.8) if (x := x_at(sg, y)) is not None]
            row1 = _label_row_spans(plan, py1)
            for o in plan.dims:
                eo = o.extra or {}
                if o is d or o.view != "front" or o.kind != "linear" or o.axis != "z" or "sheet_pos" not in eo \
                        or "sheet_pts" not in eo or o.ref == "overall_z" or o.ref.startswith("step"):
                    continue
                row1 += [(q[0] - 0.3, q[0] + 0.3) for q in eo["sheet_pts"]]  # 外一道尺寸的界线也穿过这一道
                if eo.get("track") == 1:
                    ot = text_width(o.text, 3.5)
                    oc = eo.get("text_x", eo["sheet_pos"][0])
                    row1.append((oc - ot / 2, oc + ot / 2))
            row1 += [(xa - 0.3, xa + 0.3), (xb - 0.3, xb + 0.3)]  # 自己的界线（数字放不进两界线之间）
            c1 = [xb + 1.5 + tw / 2, xa - 1.5 - tw / 2]
            if xs1:
                c1 += [max(xs1) + 1.2 + tw / 2, min(xs1) - 1.2 - tw / 2]
            c1 = [c for c in c1 if 5.5 < c - tw / 2 and c + tw / 2 < plan.sheet_size[0] - 5.5
                  and not any(c - tw / 2 - 0.6 < x < c + tw / 2 + 0.6 for x in xs1)
                  and not any(lo_ < c + tw / 2 + 0.5 and c - tw / 2 - 0.5 < hi_ for lo_, hi_ in row1)]
            ne = {**ex, "track": 1, "sheet_pos": (ex["sheet_pos"][0], py1)}
            if c1:
                c = min(c1, key=lambda c_: abs(c_ - (xa + xb) / 2))
                ne = {**ne, "text_x": round(c, 2), "sheet_pos": (round(c, 2), py1)}
            d.extra = ne


def _shaft_num_dodge_vlines(plan: "DrawingPlan", vlines: list[tuple[float, float, float]]) -> None:
    """延长的直径线穿过主视图水平尺寸的数字：数字在本尺寸界线之间偏到直径线一侧（不与同行数字相压）。"""
    for d in plan.dims:
        ex = d.extra or {}
        if d.view != "front" or ex.get("orient") != "h" or "sheet_pts" not in ex or "sheet_pos" not in ex:
            continue
        xa, xb = sorted(q[0] for q in ex["sheet_pts"])
        tw = text_width(d.text, 3.5)
        px, py = ex["sheet_pos"]
        c0 = ex.get("text_x", px)
        crossing = [x for x, ylo, yhi in vlines if ylo < py + 4.2 and py < yhi and c0 - tw / 2 - 0.5 < x < c0 + tw / 2 + 0.5]
        if not crossing:
            continue
        row = []
        for o in plan.dims:
            eo = o.extra or {}
            if o is d or o.view != "front" or eo.get("orient") != "h" or "sheet_pos" not in eo or abs(eo["sheet_pos"][1] - py) > 1:
                continue
            ot = text_width(o.text, 3.5)
            oc = eo.get("text_x", eo["sheet_pos"][0])
            row.append((oc - ot / 2, oc + ot / 2))
        row += _label_row_spans(plan, py)
        for o in plan.dims:  # 同行及更外一道（更高）尺寸的界线竖穿本行
            eo = o.extra or {}
            if o is not d and o.view == "front" and o.kind == "linear" and "sheet_pts" in eo and "sheet_pos" in eo \
                    and o.ref != "overall_z" and not o.ref.startswith("step") and eo["sheet_pos"][1] >= py - 1:
                row += [(q[0] - 0.3, q[0] + 0.3) for q in eo["sheet_pts"]]
        xs_all = [x for x, ylo, yhi in vlines if ylo < py + 4.2 and py < yhi]
        inside = [c for c in (min(crossing) - tw / 2 - 0.6, max(crossing) + tw / 2 + 0.6) if xa + tw / 2 + 0.3 <= c <= xb - tw / 2 - 0.3]
        outside = [c for c in (xb + 1.5 + tw / 2, xa - 1.5 - tw / 2)  # 界线之间放不下：移到界线外（不出图框）
                   if 5.5 < c - tw / 2 and c + tw / 2 < plan.sheet_size[0] - 5.5]
        for c in sorted(inside, key=lambda c: abs(c - c0)) + sorted(outside, key=lambda c: abs(c - c0)):
            if True and not any(c - tw / 2 - 0.5 < x < c + tw / 2 + 0.5 for x in xs_all) \
                    and not any(a - 0.5 < c + tw / 2 and c - tw / 2 < b + 0.5 for a, b in row):
                d.extra = {**ex, "text_x": round(c, 2)}
                break


def _shaft_gtol_leader_dodge(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """轴段框格（引线竖直落到轮廓上）的竖引线穿过向上伸出的直径文字/直径线时（短轴承位：直径文字、圆柱度引线挤在一段里），
    引线在本轴段与框格宽度内平移到最近的空处，框格不动（frame_dx 同步加平移量，见 gtol_frame_pos），写回 sheet_at/sheet_pos。"""
    fv = next((v for v in plan.views if v.type == "front"), None)
    if fv is None:
        return
    from ..render_gdt import _widths
    sc = fv.scale
    boxes = []  # (x0, x1, y0, y1)：伸出轮廓的直径文字与直径线
    for d in plan.dims:
        ex = d.extra or {}
        if d.view != "front" or d.kind != "diameter" or ex.get("over_at") is None or "sheet_pts" not in ex:
            continue
        x = ex["sheet_pts"][0][0]
        tw = text_width(d.text, 3.5)
        oa = ex["over_at"]
        right = d.ref.startswith("step") and shaft_dia_place(p, int(d.ref[4:].split("_")[0]), sc)[1] == "right"
        boxes.append((x + 0.4, x + 4.8, oa - 0.5, oa + tw + 0.5) if right else (x - 4.8, x - 0.4, oa - 0.5, oa + tw + 0.5))
        boxes.append((x - 1.5, x + 1.5, min(q[1] for q in ex["sheet_pts"]), oa + tw))  # 直径线：引线离开 1.5 mm 才分得清
    if not boxes:
        return
    leaders = [d for d in plan.dims if d.view == "front" and d.kind == "gtol" and d.ref.startswith("gtol:")
               and "@step:" in d.ref and "sheet_at" in (d.extra or {}) and "sheet_pos" in (d.extra or {})
               and not (d.extra or {}).get("elbow") and tuple((d.extra or {}).get("normal", (0, 1))) == (0, 1)]
    for d in leaders:
        ex = d.extra
        (ax, ay), (_, py) = ex["sheet_at"], ex["sheet_pos"]
        hit = lambda x_: any(a < x_ < b and y0 < py and ay < y1 for a, b, y0, y1 in boxes)  # noqa: E731
        if not hit(ax):
            continue
        i = int(d.ref.split("@step:")[1])
        za, zb = p.step_z(i)
        xa, xb = sorted((shaft_sx(fv, None, za), shaft_sx(fv, None, zb)))
        g = next((g for g in p.geotols if f"gtol:{g['type']}@{g['target']}" == d.ref), None)
        if g is None:
            continue
        w = sum(_widths([g["symbol"], g["zone"], *g["datums"]]))
        dx = ex.get("frame_dx", 0.0)
        f0 = ax - 3.5 - dx  # 框格左端（不动）
        others = [o.extra["sheet_at"][0] for o in leaders if o is not d]
        others += [(o.extra.get("elbow") or {}).get("x_leader", o.extra["sheet_at"][0]) for o in plan.dims
                   if o.view == "front" and o.kind == "gtol" and o not in leaders and "sheet_at" in (o.extra or {})]
        cands = [xa + 1.5 + k * 0.25 for k in range(int(max(0.0, xb - xa - 3.0) / 0.25) + 1)]
        ok = [x_ for x_ in cands if f0 + 1.5 <= x_ <= f0 + w - 1.5 and not hit(x_)
              and all(abs(x_ - o_) >= 2.0 for o_ in others)]
        if not ok:
            continue
        nx = min(ok, key=lambda x_: abs(x_ - ax))
        ex.update({"sheet_at": (round(nx, 2), ay), "sheet_pos": (round(nx, 2), py), "frame_dx": round(dx + nx - ax, 2)})
    for d in plan.dims:  # 轴肩端面框格：竖段（x_leader → 框格行）穿过伸出的直径文字时，沿水平引线在小端一侧挪动，框格不动
        ex = d.extra or {}
        e = ex.get("elbow")
        if d.view != "front" or d.kind != "gtol" or not e or "sheet_pos" not in ex or "cells" not in ex:
            continue
        lx, ey, xf = e["x_leader"], e["y"], e["x_face"]
        py = ex["sheet_pos"][1]
        hit = lambda x_: any(a < x_ < b and y0 < py and ey < y1 for a, b, y0, y1 in boxes)  # noqa: E731
        if not hit(lx):
            continue
        sg = 1 if lx > xf else -1
        i = int(ex.get("shoulder", -1))
        if i < 0:
            continue
        da, db = p.shaft_steps[i][1], p.shaft_steps[i + 1][1]
        Ls = p.shaft_steps[i if da < db else i + 1][0] * sc
        w = sum(_widths(ex["cells"]))
        dx = ex.get("frame_dx", 0.0)
        f0 = lx - 3.5 - dx
        others = [(o.extra.get("elbow") or {}).get("x_leader", o.extra["sheet_at"][0]) for o in plan.dims
                  if o is not d and o.view == "front" and o.kind == "gtol" and "sheet_at" in (o.extra or {})]
        cands = [xf + sg * (3.0 + k * 0.25) for k in range(int(max(0.0, Ls - 5.0) / 0.25) + 1)]
        ok = [x_ for x_ in cands if f0 + 1.5 <= x_ <= f0 + w - 1.5 and not hit(x_) and all(abs(x_ - o_) >= 2.0 for o_ in others)]
        if not ok:
            continue
        nx = min(ok, key=lambda x_: abs(x_ - lx))
        d.extra = {**ex, "elbow": {**e, "x_leader": round(nx, 2)}, "sheet_pos": (round(nx, 2), py),
                   "frame_dx": round(dx + nx - lx, 2)}


def _shaft_dia_lift(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """向上伸出轮廓的直径文字（带极限偏差写全，短轴段放不下）：压到上方尺寸行（尺寸线、数字）或引出标注时，
    文字起点抬到这些行之上，直径线随之延长。结果 extra["over_at"]（文字下端的图纸 y），预览与 CAD 共用。"""
    fv = next((v for v in plan.views if v.type == "front"), None)
    if fv is None:
        return
    sc = fv.scale
    cy = fv.origin_on_sheet[1]
    obst, leads = [], []
    for v in plan.views:  # 局部放大图在主视图上的标号：引线 + 罗马数字
        dt = getattr(v, "detail", None) or {}
        if v.type == "detail" and "leader" in dt and "label_at" in dt:
            a_, b_ = dt["leader"]
            leads.append((tuple(a_), tuple(b_)))
            lx, ly = dt["label_at"]
            obst.append((lx - 1, ly - 0.5, lx + 4, ly + 5.5))
    circs = [tuple(v.detail["circle"]) for v in plan.views
             if v.type == "detail" and "circle" in (getattr(v, "detail", None) or {})]  # 局部放大图在主视图上的细实线圆

    def circ_cross(tb):  # 文字框与圆周相交（框跨圆周）
        out = []
        for ccx, ccy, cr in circs:
            near = math.hypot(max(tb[0] - ccx, 0, ccx - tb[2]), max(tb[1] - ccy, 0, ccy - tb[3]))
            far = max(math.hypot(qx - ccx, qy - ccy) for qx in (tb[0], tb[2]) for qy in (tb[1], tb[3]))
            if near < cr + 0.3 and far > cr - 0.3:
                out.append((ccx, ccy, cr))
        return out
    for o in plan.dims:
        eo = o.extra or {}
        if o.view != "front":
            continue
        if eo.get("orient") == "h" and "sheet_pts" in eo and "sheet_pos" in eo:
            xa, xb = sorted(q[0] for q in eo["sheet_pts"])
            px, py = eo["sheet_pos"]
            tw_ = text_width(o.text, 3.5)
            tx = eo.get("text_x", px)
            if "text_x" not in eo and tw_ > xb - xa - 1:  # 放不下又没定位置：预览默认写在右侧界线外（render_shaft._hdim）
                tx = xb + 1.5 + tw_ / 2
            obst.append((min(xa, tx - tw_ / 2), py - 0.6, max(xb, tx + tw_ / 2), py + 0.6))  # 尺寸线
            obst.append((tx - tw_ / 2, py, tx + tw_ / 2, py + 4.2))  # 数字
        lb = eo.get("label")
        if lb and "elbow" in lb and "end" in lb:
            (ex, ey), (nx, _) = lb["elbow"], lb["end"]
            obst.append((min(ex, nx), ey - 0.6, max(ex, nx), ey + 4.2))
            if "anchor" in lb:
                leads.append((tuple(lb["anchor"]), (ex, ey)))
    W, H = plan.sheet_size
    prof = []  # 各轴段轮廓（伸出的直径文字不能压到相邻较粗轴段的轮廓线）；只用于直径文字
    for j, (_, dj) in enumerate(p.shaft_steps):
        za, zb = p.step_z(j)
        xa_, xb_ = shaft_sx(fv, None, za), shaft_sx(fv, None, zb)
        prof.append((min(xa_, xb_), cy - dj / 2 * sc - 0.6, max(xa_, xb_), cy + dj / 2 * sc + 0.6))
    for o in plan.dims:  # 水平尺寸的界线（竖直细线，从轮廓到尺寸线）
        eo = o.extra or {}
        if o.view == "front" and eo.get("orient") == "h" and "sheet_pts" in eo and "sheet_pos" in eo:
            py_ = eo["sheet_pos"][1]
            for qx, qy in eo["sheet_pts"]:
                prof.append((qx - 0.2, min(qy, py_) - 1.5, qx + 0.2, max(qy, py_) + 1.5))
    for o in plan.dims:  # 标在框格上方的 Ra（√ 长边斜向右上、横线向右约 21 mm）：伸出的直径文字不压它
        eo = o.extra or {}
        if o.view == "front" and o.kind == "roughness" and eo.get("on_frame") and "sheet_at" in eo:
            rx, ry = eo["sheet_at"]
            prof.append((rx - 2.6, ry - 0.3, rx + 7 + len(o.text) * 2.0, ry + 9))
    for o in plan.dims:  # 轴肩端面框格的水平折线（引线竖段 → 端面）：伸出的直径文字从它上方起写
        el = (o.extra or {}).get("elbow")
        if o.view == "front" and o.kind == "gtol" and isinstance(el, dict) and "x_face" in el:
            prof.append((min(el["x_face"], el["x_leader"]) - 0.3, el["y"] - 0.8, max(el["x_face"], el["x_leader"]) + 0.3, el["y"] + 0.8))
    lines = []  # 向上伸出的直径线/文字：(x0, x1, 顶端 y)
    vlines = []  # 因越过尺寸行而延长的直径线段：(x, y 下端, y 上端)
    tboxes = []  # 向上伸出的直径文字框
    def dia_item(d):  # (伸出方向, 文字框, 直径线 x)；轴段直径与内孔直径（孔里写不下时文字在外轮廓之外）
        if d.ref.startswith("step"):
            i = int(d.ref[4:].split("_")[0])
            ov, box, x = shaft_dia_overflow(p, i, sc, d.text), shaft_dia_text_box(p, i, fv, d.text), \
                shaft_sx(fv, None, shaft_dia_z(p, i, sc))
            ra = next((r for r in plan.dims if r.kind == "roughness" and (r.extra or {}).get("on_dim") == d.ref), None)
            if ra is not None and ov == "up" and box is not None:  # 尺寸线上接着的 Ra（转 90°，在线左侧约 8.4 mm）
                box = (min(box[0], x - 8.9), box[1], box[2], box[3] + ra_on_dim_len(ra.text))
            return ov, box, x
        k = int(d.ref[4:].split("_")[0])
        ex = d.extra or {}
        ov = bore_dia_overflow(p, k, sc, d.text)
        if not ov or ex.get("over_at") is None or "sheet_pts" not in ex:
            return None, None, None
        x = ex["sheet_pts"][0][0]
        tw = text_width(d.text, 3.5)
        ra = next((r for r in plan.dims if r.kind == "roughness" and (r.extra or {}).get("on_dim") == d.ref), None)
        if ra is not None:  # 尺寸线上接着的 Ra 符号（转 90°）：与文字一起避让
            return ov, (x - 8.9, ex["over_at"], x - 1.0, ex["over_at"] + tw + ra_on_dim_len(ra.text)), x
        return ov, (x - 4.5, ex["over_at"], x - 1.0, ex["over_at"] + tw), x

    for d in plan.dims:
        if d.view != "front" or d.kind != "diameter" or not d.ref.startswith(("step", "bore")):
            continue
        ov_, box_, xline_ = dia_item(d)
        if ov_ == "down":  # 向下伸出：文字移到下方尺寸行之下（over_at 仍为文字下端）
            x0, y0, x1, y1 = box_
            tw = y1 - y0
            start = y0
            dboxes = []  # 轴下方的基准方框（引线末端下 6.3 mm）：内孔作基准时方框对齐孔径线，文字让到它下面
            for o in plan.dims:
                eo = o.extra or {}
                if o.view == "front" and o.kind == "datum" and tuple(eo.get("normal", (0, 1))) == (0, -1) and "sheet_pos" in eo:
                    bx_, by_ = eo["sheet_pos"]
                    dboxes.append((bx_ - 3.6, by_ - 6.6, bx_ + 3.6, by_ + 0.6))
            xh_ax = []  # 竖直横孔中心线（点画线）伸出轮廓约 2.5 mm：文字不压
            for h_ in p.cross_holes:
                if h_["dir"] == "vertical":
                    hx_ = shaft_sx(fv, None, h_["z"])
                    hr_ = h_["D"] / 2 * sc + 3.0
                    xh_ax.append((hx_ - 0.1, cy - hr_, hx_ + 0.1, cy + hr_))
            ttl_ = []  # 断面/放大图上方图名（断面 r + 11.2 起 4 mm 字高；放大图框顶 + 3 起两行，同 render_shaft），按字宽居中
            for v in plan.views:
                if v.type in ("section", "detail") and v.size_mm:
                    top_ = v.origin_on_sheet[1] + v.size_mm[1] / 2
                    xt_ = v.origin_on_sheet[0] + ((v.detail or {}).get("title_dx", 0.0) if v.type == "detail" else 0.0)
                    hw_ = (text_width(v.label or "", 4.0) if v.type == "section"
                           else max(text_width(v.label or "", 3.5), 10.0)) / 2  # 放大图：罗马数字下横线 ±5
                    ttl_.append((xt_ - hw_, top_ + (11.2 if v.type == "section" else 2.5), xt_ + hw_,
                                 top_ + (15.2 if v.type == "section" else 12.5)))

            from ..render_gdt import _widths as _gw
            secf_ = []
            for o in plan.dims:  # 断面图等的几何公差框格（在视图框外，如键槽对称度）
                eo = o.extra or {}
                if o.view != "front" and o.kind == "gtol" and "sheet_pos" in eo and "cells" in eo:
                    tot_, (sx_, sy_) = sum(_gw(eo["cells"])), eo["sheet_pos"]
                    if tuple(eo.get("normal", (0, 1))) == (-1, 0):  # 水平引出：框格在引线左端，上下居中
                        secf_.append((sx_ - tot_ - 0.5, sy_ - 3.5, sx_ + 0.5, sy_ + 3.5))
                    else:
                        fx_ = gtol_frame_pos(eo)[0] - 3.5
                        secf_.append((fx_ - 0.5, sy_ - 0.5, fx_ + tot_ + 0.5, sy_ + 6.5))
                elif o.view == "section" and eo.get("orient") == "h" and "sheet_pts" in eo and "sheet_pos" in eo and o.text:
                    # 断面图槽宽尺寸（视图上方）：数字放不下时写到界线外（render_shaft._hdim，左右都算）
                    xs_ = sorted(q[0] for q in eo["sheet_pts"])
                    tw_s, sy_ = text_width(o.text, 3.5), eo["sheet_pos"][1]
                    if tw_s > xs_[1] - xs_[0] - 1:
                        secf_.append((xs_[0] - 2.0 - tw_s, sy_ - 0.6, xs_[1] + 2.0 + tw_s, sy_ + 4.5))
                    else:
                        secf_.append((eo["sheet_pos"][0] - tw_s / 2 - 0.5, sy_ - 0.6, eo["sheet_pos"][0] + tw_s / 2 + 0.5, sy_ + 4.5))
            dboxes += secf_

            def go_down(extra_obs):
                st = y0
                for _ in range(12):
                    tb_ = (x0 - 0.3, st - 0.3, x1 + 0.3, st + tw + 0.3)
                    hit = [b for b in obst + prof + dboxes + xh_ax + extra_obs if _box_hit(tb_, b) > 0]
                    hit += [(0, min(a_[1], e_[1]) - 0.5, 0, 0) for a_, e_ in leads if _seg_box(a_, e_, tb_)]
                    hit += [(0, ccy - cr - 0.5, 0, 0) for ccx, ccy, cr in circ_cross(tb_)]
                    if not hit:
                        break
                    st = min(b[1] for b in hit) - 1.0 - tw
                return st

            W_n = plan.sheet_size[0]
            blk_ = [(W_n - 5 - 180, MARGIN, W_n - MARGIN, 5 + _tbh(plan) + 1)]  # 标题栏
            if plan.notes:  # 技术要求块（标题栏上方或左方）
                nb_ = notes_box(plan)
                blk_.append((nb_[0], nb_[1] - 2, nb_[2], nb_[3] + 3))

            def ok_down(st, pad):
                if any(_box_hit((x0, st, x1, st + tw), b_) > 0 or _box_hit((xline_ - 0.1, st, xline_ + 0.1, y0), b_) > 0
                       for b_ in blk_):
                    return False
                return st < y0 - 1e-6 and st > MARGIN + 2 and not any(
                    _box_hit((x0, st, x1, st + tw), _view_box(v)) > 0 for v in plan.views if v is not fv and _view_box(v)) \
                    and not any(_box_hit((x0 - pad, st - pad, x1 + pad, st + tw), t_) > 0
                                or _box_hit((xline_ - 0.1, st - 1.0, xline_ + 0.1, y0), t_) > 0 for t_ in ttl_) \
                    and not any(_box_hit((xline_ - 0.1, st - 1.0, xline_ + 0.1, y0), f_) > 0 for f_ in secf_)  # 延长的尺寸线
            vt_ = []  # 视图连同上方图名（文字不钻进视图与图名之间）
            for v in plan.views:
                b_ = _view_box(v) if v is not fv else None
                if b_ and v.type in ("section", "detail"):
                    vt_.append((b_[0], b_[1], b_[2], b_[3] + (15.2 if v.type == "section" else 12.5)))
            start = go_down([(t_[0] - 1.0, t_[1] - 1.5, t_[2] + 1.0, t_[3] + 1.0) for t_ in ttl_])  # 先连图名一起让（延长线不穿图名）
            if any(_box_hit((x0, start, x1, start + tw), b_) > 0 for b_ in vt_):
                start = y0
            if not ok_down(start, 1.0):
                start = go_down([])  # 让不开：照旧（只要不真压图名）
            if ok_down(start, 0.0):
                ex = d.extra or {}
                d.extra = {**ex, "over_at": round(start, 2), "sheet_pos": (ex.get("sheet_pos", (0, cy))[0], round(start + tw / 2, 2))}
                vlines.append((xline_, start - 1, y0))
            continue
        if ov_ != "up":
            continue
        x0, y0, x1, y1 = box_
        tw = y1 - y0
        start = y0
        for _ in range(12):
            hit = [b for b in obst + prof if b[0] < x1 + 0.3 and x0 - 0.3 < b[2] and b[1] < start + tw + 0.3 and start - 0.3 < b[3]]
            tb_ = (x0 - 0.3, start - 0.3, x1 + 0.3, start + tw + 0.3)
            hit += [(0, 0, 0, max(a_[1], e_[1]) + 0.5) for a_, e_ in leads if _seg_box(a_, e_, tb_)]  # 斜引线穿文字
            hit += [(0, 0, 0, ccy + cr + 0.5) for ccx, ccy, cr in circ_cross(tb_)]  # 局部放大图圆周穿文字
            if not hit:
                break
            start = max(b[3] for b in hit) + 1.0
        if start + tw >= H - MARGIN - 2:  # 抬到上方尺寸行之上会出图框：记下缺口，由 plan_shaft_drawing 下移视图重排
            plan._lift_need = max(getattr(plan, "_lift_need", 0.0), start + tw - (H - MARGIN - 2) + 1)
            continue
        has_ra = any(r.kind == "roughness" and (r.extra or {}).get("on_dim") == d.ref for r in plan.dims)
        if start > y0 + 1e-6 or (has_ra and (d.extra or {}).get("over_at") is None):  # 接 Ra 的：文字起点总要写定
            ex = d.extra or {}
            tw_t = text_width(d.text, 3.5)
            d.extra = {**ex, "over_at": round(start, 2), "sheet_pos": (ex.get("sheet_pos", (0, cy))[0], round(start + tw_t / 2, 2))}
        vlines.append((xline_, y0 - 1, start + tw + 1))
        lines.append((x0, x1, start + tw + 1))
        tboxes.append((x0, start, x1, start + tw))
    for d in plan.dims:  # 几何公差框格的竖引线（框格行 → 轮廓 / 轴肩水平引线）：数字与引出标注同样要让开
        ex = d.extra or {}
        if d.view != "front" or d.kind != "gtol" or "sheet_pos" not in ex or "sheet_at" not in ex:
            continue
        gx = ex["elbow"]["x_leader"] if ex.get("elbow") else ex["sheet_pos"][0]
        gy0 = ex["elbow"]["y"] if ex.get("elbow") else ex["sheet_at"][1]
        gy1 = ex["sheet_pos"][1]
        vlines.append((gx, gy0, gy1))
        lines.append((gx - 0.4, gx + 0.4, gy1))
    _shaft_num_dodge_vlines(plan, vlines)
    # 延长的直径线（及文字）穿过上方引出标注（环槽/退刀槽/倒角）文字：该标注反向书写（引线斜向另一侧）
    xl = {}
    for d in plan.dims:
        if d.view == "front" and d.kind == "diameter" and d.ref.startswith("step"):
            i = int(d.ref[4:].split("_")[0])
            if shaft_dia_overflow(p, i, sc, d.text) == "up":
                xl[i] = shaft_sx(fv, None, shaft_dia_z(p, i, sc))
    if not lines:
        return
    labels = [o for o in plan.dims if o.view == "front" and o.kind == "callout" and "elbow" in (o.extra or {}).get("label", {})]

    def lbox(lb):
        return (min(lb["elbow"][0], lb["end"][0]), lb["elbow"][1] - 0.3, max(lb["elbow"][0], lb["end"][0]), lb["elbow"][1] + 4.2)

    def hit_lines(bx):
        return any(bx[0] < b + 0.3 and a - 0.3 < bx[2] and bx[1] < top for a, b, top in lines)
    for o in labels:
        lb = o.extra["label"]
        if not hit_lines(lbox(lb)):
            continue
        ax = lb["anchor"][0]
        w = abs(lb["end"][0] - lb["elbow"][0])
        y = lb["elbow"][1]
        right = lb["end"][0] >= lb["elbow"][0]
        own = (min(lb["elbow"][0], lb["end"][0]), y - 0.6)
        obst_o = [ob for ob in obst if not (abs(ob[0] - own[0]) < 0.01 and abs(ob[1] - own[1]) < 0.01)]  # 不含自身原位置
        cands_ = [(ax - dx_ if right else ax + dx_, -1 if right else 1) for dx_ in (6, 10, 16)]  # 反向书写
        cands_ += [(b + 2.5, 1) for a, b, top in lines if a - 0.3 < lbox(lb)[2] and lbox(lb)[0] < b + 0.3]  # 平移到直径线右侧
        cands_ += [(a - 1.5, -1) for a, b, top in lines if a - 0.3 < lbox(lb)[2] and lbox(lb)[0] < b + 0.3]  # 整段移到直径线左侧
        ay_ = lb["anchor"][1]
        cands_ = [(e_, d_) for e_, d_ in cands_ if abs(e_ - ax) <= 1.2 * (y - ay_)]  # 引线不能太平（穿过一串尺寸/剖切符号）
        for ex_, dir_ in cands_:
            nl = {**lb, "elbow": (ex_, y), "end": (ex_ + dir_ * w, y),
                  "text_at": ((ex_ if dir_ > 0 else ex_ - w) + 0.5, lb["text_at"][1]), "dir": dir_}
            bx = lbox(nl)
            others = [lbox(q.extra["label"]) for q in labels if q is not o]
            oleads = [(q.extra["label"]["anchor"], q.extra["label"]["elbow"]) for q in labels if q is not o]
            if any(_seg_box(a_, e_, bx) for a_, e_ in oleads):  # 别的标注的引线穿过新位置
                continue
            if bx[0] > MARGIN + 2 and bx[2] < W - MARGIN - 2 and not hit_lines(bx) \
                    and not any(_box_hit(bx, ob) > 0 for ob in others) \
                    and not any(_box_hit((bx[0], bx[1] + 0.6, bx[2], bx[3]), ob) > 0 for ob in obst_o if ob[1] > y - 5) \
                    and not any(_seg_box(nl["anchor"], nl["elbow"], ob) for ob in obst_o + others + tboxes if ob[3] - ob[1] > 2):
                o.extra = {**o.extra, "label": nl}  # ↑ 数字占位按 4.2 高估，紧贴其上的标注行实际不压（实际字高约 3.5）
                break
        else:  # 反向也不行：整条标注抬到这些直径线顶端之上（引线变长）
            top_ = max(t for a, b, t in lines if lbox(lb)[0] < b + 0.3 and a - 0.3 < lbox(lb)[2]) + 1.0
            dy_ = top_ - (y - 0.3)
            nl = {**lb, "elbow": (lb["elbow"][0], round(y + dy_, 2)), "end": (lb["end"][0], round(y + dy_, 2)),
                  "text_at": (lb["text_at"][0], round(lb["text_at"][1] + dy_, 2))}
            bx = lbox(nl)
            others = [lbox(q.extra["label"]) for q in labels if q is not o]
            if bx[3] < H - MARGIN - 2 and not hit_lines(bx) and not any(_box_hit(bx, ob) > 0 for ob in others + obst_o) \
                    and not any(_seg_box(nl["anchor"], nl["elbow"], ob) for ob in obst_o + others + tboxes if ob[3] - ob[1] > 2):
                o.extra = {**o.extra, "label": nl}
            elif bx[3] >= H - MARGIN - 2:  # 上方没地方抬：记下缺口，由 plan_shaft_drawing 下移视图 / 换 A3 重排
                plan._lift_need = max(getattr(plan, "_lift_need", 0.0), bx[3] - (H - MARGIN - 2) + 1)
            else:  # 抬上去也压字/穿线：A4 时由 plan_shaft_drawing 换 A3 重排（横向更宽，标注能往外让）
                plan._xh_bad = True


def _xh_callout_flip(plan: "DrawingPlan", p: ResolvedPart | None = None) -> None:
    """横孔引线布置：候选 右上 45° / 左上 45° / 再高一行（右、左），取第一个引线不穿尺寸数字、文字不压别的引线标注的。"""
    boxes = []
    for d in plan.dims:
        ex = d.extra or {}
        if d.view == "front" and d.kind == "linear" and ex.get("orient") == "h" and ex.get("sheet_pos"):
            px, py = ex["sheet_pos"]
            hw = text_width(d.text, 3.5) / 2 + 1.0  # 引线离数字至少 1 mm（贴着擦过读起来像穿字）
            boxes.append((px - hw, py, px + hw, py + 4.5))
        elif p is not None and d.view == "front" and d.kind == "diameter" and d.ref.startswith("step") \
                and (fv := next((v for v in plan.views if v.type == "front"), None)) is not None:
            try:
                boxes.append(shaft_dia_text_box(p, int(d.ref[4:].split("_")[0]), fv, d.text))
            except (ValueError, IndexError):
                pass
        elif d.view == "front" and d.kind == "diameter" and ex.get("orient") == "v" and ex.get("sheet_pts"):
            (x_, ya_), (_, yb_) = ex["sheet_pts"]  # 轴段直径：竖写文字在尺寸线旁（左右侧都算），居中
            ym, hh = (ya_ + yb_) / 2, min(text_width(d.text, 3.5), abs(yb_ - ya_)) / 2
            boxes.append((x_ - 4.5, ym - hh, x_ + 4.5, ym + hh))
    for v in plan.views:  # 局部放大图在主视图上的罗马数字标号
        dt = getattr(v, "detail", None) or {}
        if v.type == "detail" and "label_at" in dt:
            lx, ly = dt["label_at"]
            boxes.append((lx - 0.5, ly - 1, lx + text_width(v.label, 3.5) + 0.5, ly + 4))
    front = next((v for v in plan.views if v.type == "front"), None)
    if p is not None and front is not None and p.shaft_steps:  # 键槽剖切位置符号（短粗线 + 字母），同 render_shaft
        R_ = max(d_ for _, d_ in p.shaft_steps) / 2 * front.scale
        yt_, yb_ = front.origin_on_sheet[1] + R_, front.origin_on_sheet[1] - R_
        for v in plan.views:
            f_ = next((k for k in p.shaft_features if k["name"] == v.target), None) if v.type == "section" else None
            if f_ is None:
                continue
            mx = shaft_sx(front, None, (f_["z0"] + f_["z1"]) / 2)
            boxes += [(mx - 0.6, yt_ + 3, mx + 4, yt_ + 8.5), (mx - 0.6, yb_ - 8.5, mx + 4, yb_ - 3)]
    placed = [(lb["text_at"][0], lb["elbow"][1], lb["text_at"][0] + text_width(d.text, 3.5), lb["elbow"][1] + 4.5)
              for d in plan.dims if d.kind == "callout" and not d.ref.startswith("xh:") and d.view == "front"
              and (lb := (d.extra or {}).get("label"))]

    def hits(a, b, bxs):  # 线段与框相交（精确；窄的竖写文字框采样会漏）
        return sum(1 for bx in bxs if _seg_box(a, b, bx)
                   or bx[0] <= a[0] <= bx[2] and bx[1] <= a[1] <= bx[3] or bx[0] <= b[0] <= bx[2] and bx[1] <= b[1] <= bx[3])
    xs = sorted((d for d in plan.dims if d.kind == "callout" and d.ref.startswith("xh:") and (d.extra or {}).get("label")),
                key=lambda d: d.extra["label"]["anchor"][0])
    lows_ = [(d.extra or {})["sheet_pos"][1] for d in plan.dims if d.view == "front" and d.kind == "linear"
             and isinstance((d.extra or {}).get("sheet_pos"), (tuple, list)) and front is not None
             and (d.extra or {})["sheet_pos"][1] < front.origin_on_sheet[1]]
    low_y = min(lows_) if lows_ else None  # 主视图下方最低一道尺寸
    vboxes = []
    for v in plan.views:
        if v.type in ("section", "detail"):
            bx_ = _view_box(v)
            if bx_:
                vboxes.append((bx_[0] - 2, bx_[1] - 2, bx_[2] + 2, bx_[3] + 18))  # 上方留标题与槽宽尺寸
    lines_: list = []
    for d in xs:
        lb = d.extra["label"]
        (ax, ay), (ex0, ty0) = lb["anchor"], lb["elbow"]
        w = lb["end"][0] - ex0
        best = None
        cands = [(sg, dy, f, 1) for f in (1.0, 0.577) for dy in (0, 7, 14) for sg in (1, -1)]  # 45° / 60° 引线
        h_ = next((h for h in (p.cross_holes if p is not None else []) if h["name"] == d.ref[3:]), None)
        if h_ is not None and h_["dir"] != "vertical" and low_y is not None:  # 向下引到主视图下方尺寸带之外
            cands += [(sg, dy, f, -1) for f in (1.0, 0.577) for dy in (0, 7) for sg in (1, -1)]
        for k, (sg, dy, f, up) in enumerate(cands):
            ax, ay = lb["anchor"]
            if up < 0:  # 箭头改在孔圆周右下/左下 45°
                rh_ = h_["hole"] / 2 * front.scale
                hx_, hy_ = ax - rh_ * 0.7071, ay - rh_ * 0.7071
                ax, ay = hx_ + sg * rh_ * 0.7071, hy_ - rh_ * 0.7071
                ty = low_y - 8 - dy
                ex_ = ax + sg * (ay - ty) * f
            else:
                ty = ty0 + dy
                ex_ = ax + sg * (ty - ay) * f
            tb = (ex_ + 0.5, ty, ex_ + w, ty) if sg > 0 else (ex_ - w + 0.5, ty, ex_, ty)
            tbox = (tb[0], ty, tb[2], ty + 4.5)
            over = sum(1 for x0, y0, x1, y1 in placed if tbox[0] < x1 and x0 < tbox[2] and tbox[1] < y1 and y0 < tbox[3])
            segs_ = [((ax, ay), (ex_, ty)), ((ex_, ty), (ex_ + sg * w, ty))]
            xing = sum(1 for p1, p2 in segs_ for q1, q2 in lines_ if _seg_cross(p1, p2, q1, q2))
            out_ = tbox[0] < 6 or tbox[2] > plan.sheet_size[0] - 6 or ty + 4.5 > plan.sheet_size[1] - 6 or ty < 6  # 出图框
            over += sum(1 for vb in vboxes if _box_hit(tbox, vb) > 0)  # 压到断面图/放大图（含标题）
            pen = 100 * out_ + 10 * (hits((ax, ay), (ex_, ty), boxes + placed + vboxes) + over) + 5 * xing
            cost = pen + 0.2 * k  # 候选序号只在同等干净时定先后（向上优先）
            if best is None or cost < best[0]:
                best = (cost, sg, ty, ex_, tbox, pen >= 10, (ax, ay))  # 末项前：出框 / 穿字 / 压字（不计候选序号）
        if best[5]:  # 找不到不穿字、不出框的位置：记下，由 plan_shaft_drawing 换大图幅再排
            plan._xh_bad = True
        _, sg, ty, ex_, tbox, _, (ax, ay) = best
        lb = {**lb, "anchor": (round(ax, 2), round(ay, 2))}
        end = ex_ + sg * w
        lines_ += [((ax, ay), (ex_, ty)), ((ex_, ty), (end, ty))]
        d.extra["label"] = {**lb, "elbow": (round(ex_, 2), round(ty, 2)), "end": (round(end, 2), round(ty, 2)),
                            "text_at": (round(min(ex_, end) + 0.5, 2), round(ty + 0.8, 2)), "dir": sg}
        placed.append(tbox)


def _section_t_left(plan: "DrawingPlan", p: ResolvedPart) -> bool:
    """键槽断面图 d−t 尺寸是否统一放在断面左侧：默认右侧；任一张右侧出图框时整排改左（断面间距按一侧尺寸留，
    一张左一张右会在两图之间相撞），前提是最左一张的左侧不出框。"""
    W = plan.sheet_size[0]
    secs = []
    for v in plan.views:
        f = next((k for k in p.shaft_features if k["name"] == v.target and k["kind"] == "keyway"), None) \
            if v.type == "section" and v.target else None
        if f is not None:
            secs.append((v.origin_on_sheet[0], f["d"] / 2 * v.scale))
    if not secs:
        return False
    need_left = any(x + r + 6 + 6 > W - MARGIN - 2 for x, r in secs)
    can_left = all(x - r - 6 - 4.5 > 5 + 2 for x, r in secs)  # 图框线在 5 mm 处
    return need_left and can_left


def _shaft_section_dim_sheet(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """移出断面图（键槽）上的尺寸：图纸坐标与 render_shaft 一致（键槽朝上，断面中心 = 视图 origin_on_sheet）。
    槽宽 = 两侧壁上的点（水平）；槽底到对侧轮廓 d−t = 圆周最低点 + 槽底线上的点（竖直），
    extra["arc_end"] = ("max", None) 表示第一个点在圆上、应量到圆的远端（CAD 端设圆弧条件“最大”）。
    extra["section"] = 断面标签（A-A），供 CAD 端在多张同类断面图中找到对应视图。"""
    left_all = _section_t_left(plan, p)
    for v in plan.views:
        if v.type != "section" or not v.target:
            continue
        f = next((k for k in p.shaft_features if k["name"] == v.target and k["kind"] == "keyway"), None)
        if f is None:
            continue
        sc = v.scale
        vx, vy = v.origin_on_sheet
        r, hb, t1 = f["d"] / 2 * sc, f["width"] / 2 * sc, f["depth"] * sc
        y_floor = vy + r - t1
        y_rim = vy + math.sqrt(max(r * r - hb * hb, 0.0))
        for d in plan.dims:  # 键槽对称度：箭头与槽宽尺寸线对齐（GB/T 1182 中心要素），框格在断面左侧
            if d.view == "section" and d.kind == "gtol" and (d.extra or {}).get("keyway") == f["name"]:
                y_dim = vy + r + 5
                ex_ = vx - r - 3  # 框格右端
                if "cells" in d.extra:  # 断面贴着图框左边：框格左端出框时引线缩短、框格右移（框格在外圆顶之上，不压断面）
                    from ..render_gdt import _widths
                    need_ = 5 + 2 + sum(_widths(d.extra["cells"]))  # 图框线 x = 5
                    if ex_ < need_ <= vx - hb - 5:
                        ex_ = need_
                d.extra = {**d.extra, "sheet_at": (round(vx - hb, 2), round(y_dim, 2)), "normal": (-1, 0),
                           "reach": round(vx - hb - ex_, 2), "sheet_pos": (round(ex_, 2), round(y_dim, 2)),
                           "section": v.label}
        for d in plan.dims:
            if d.view != "section" or not d.ref.startswith(f["name"] + "_"):
                continue
            if d.ref.endswith("_w"):
                ym = (y_rim + y_floor) / 2
                ex = {"sheet_pts": [(round(vx - hb, 2), round(ym, 2)), (round(vx + hb, 2), round(ym, 2))],
                      "sheet_pos": (round(vx, 2), round(vy + r + 5, 2)), "orient": "h"}
            elif d.ref.endswith("_t"):  # 尺寸线默认在断面右侧；右侧出图框（断面贴着右框）时放左侧（整排一起，见 _section_t_left）
                xs = vx + r + 6
                if left_all or xs + 6 > plan.sheet_size[0] - MARGIN - 2:
                    xs = vx - r - 6
                ex = {"sheet_pts": [(round(vx, 2), round(vy - r, 2)), (round(vx, 2), round(y_floor, 2))],
                      "sheet_pos": (round(xs, 2), round((vy - r + y_floor) / 2, 2)), "orient": "v",
                      "arc_end": ("max", None)}
            else:
                continue
            d.extra = {**(d.extra or {}), **ex, "section": v.label}
