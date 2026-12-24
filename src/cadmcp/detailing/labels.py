"""标签排布与避让（place_labels）、精度符号落位。"""
from __future__ import annotations

import math

from ..ir.resolve import Box, face_point, ResolvedPart
from .base import bom_above_h, _tbh, vc, VIEW_AXES, _view_box, vrange
from .bom import bom_left_box
from .dim_sheets import local_section_sheet, _overall_horizontal_y
from .geometry import (
    _box_hit, FACE_AXIS, _flip_hole_roughness, LABEL_H, _leader_enters_box, _leaders_cross, _ra_box, ORD_H, ra_reach,
    _seg_box, _seg_cross, _seg_point_dist, _seg_through, text_width, _tw, _uv_sheet,)
from .holes import _cut_lane
from .precision import _face_anchor
from .shaft_common import GTOL_ROW, GTOL_ROW_GAP, shaft_sx
from .shaft_placement import shaft_gtol_layout, shoulder_gtol_geom
from .sheet_space import notes_box, notes_col_h, notes_low


def place_labels(plan: "DrawingPlan", bbox, reserved: list[tuple[float, float, float, float]] | None = None,
                 part: ResolvedPart | None = None) -> None:
    """引出标注排布（孔标注/半径/型腔/倒角等）：对每个标注在 8 个方向 × 5 个距离中选位置，
    硬约束：不压其他文字、不出图框、不进标题栏/技术要求区、不压坐标尺寸带；软约束：少压视图、引线不交叉、引线短。
    结果写入 Dim.extra["label"] = {anchor, elbow, text_at, dir}（图纸坐标 mm），预览与 CAD 共用。"""
    W, H = plan.sheet_size
    landscape_a4 = plan.sheet == "A4" and W > H
    vmap = {v.type: v for v in plan.views if v.type in VIEW_AXES}
    hard: list[tuple[float, float, float, float]] = list(reserved or [])
    unused_overall = {}
    low_notes = notes_low(plan)
    if low_notes:
        hard.append(notes_box(plan))
    title_zone = _tbh(plan) + 28
    if landscape_a4 and low_notes:
        # The separate notes box and actual title block height leave another callout lane.
        title_zone = _tbh(plan) + 5
    hard.append((W - 5 - 180, 0, W, 5 + title_zone + notes_col_h(plan)
                 + (7 * (len(plan.cut_list) + 1) + 16 if plan.cut_list else 0)
                 + bom_above_h(plan)))
    if (lb := bom_left_box(plan)) is not None:
        hard.append((lb[0] - 2, lb[1], lb[2], lb[3] + 2))
    if plan.hole_table_box:
        b_ = plan.hole_table_box
        # Native row heights can exceed the nominal 5 mm. A 36-row table
        # grows past its planned top on either side of the sheet.
        hard.append((b_[0] - 2, b_[1] - 2, b_[2] + 2, b_[3] + 14))
    soft = []
    for v in plan.views:  # 轴测图等非正投影视图：整块不放文字
        if v.type not in VIEW_AXES and v.type in ("iso", "flat_pattern"):
            x0, y0, x1, y1 = _view_box(v)
            if landscape_a4:
                # Native note text can descend into an auxiliary view from above.
                x0, y0, x1, y1 = x0 - 2, y0 - 2, x1 + 2, y1 + 4
            hard.append((x0, y0, x1, y1))
    for v in vmap.values():
        cx, cy = v.origin_on_sheet
        w, h = v.size_mm
        soft.append((cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2))
        ha, va = VIEW_AXES[v.type]
        ordinates = {d.axis for d in plan.dims if d.view == v.type and d.kind == "ordinate"}
        if ha in ordinates and not landscape_a4:
            hard.append((cx - w / 2 - 2, cy - h / 2 - 14, cx + w / 2 + 2, cy - h / 2))
        if va in ordinates:
            hard.append((cx + w / 2, cy - h / 2 - 2, cx + w / 2 + 12, cy + h / 2 + 2))
        overall = {d.axis for d in plan.dims if d.view == v.type and d.ref.startswith("overall_")}
        if not landscape_a4 or ha in overall:
            hard.append((cx - w / 2 - 2, cy - h / 2 - 26, cx + w / 2 + 2, cy - h / 2 - 4))
            if ha in ordinates and ha not in overall:
                unused_overall[v.type] = hard[-1]
        if not landscape_a4 or va in overall:
            hard.append((cx - w / 2 - 26, cy - h / 2 - 2, cx - w / 2 - 6, cy + h / 2 + 2))
        if v.label:
            hard.append((cx - 10, cy + h / 2 + 2, cx + 10, cy + h / 2 + 9))
    for d in plan.dims:  # 规划层已定位的自由尺寸（等距节距、安装尺寸）：尺寸线与文字占位
        ex = d.extra or {}
        if ex.get("sheet_pos") and (ex.get("pitch") or ex.get("install") or ex.get("fit")):
            (x1_, y1_), (x2_, y2_) = ex["sheet_pts"]
            px_, py_ = ex["sheet_pos"]
            hard.append((min(x1_, x2_, px_ - 4), min(y1_, y2_, py_) - 1, max(x1_, x2_, px_ + 4), max(y1_, y2_, py_) + 5)
                        if ex["orient"] == "h" else
                        (min(x1_, x2_, px_) - 5, min(y1_, y2_, py_ - 4), max(x1_, x2_, px_) + 1, max(y1_, y2_, py_ + 4)))
    for d in plan.dims:  # 展开图尺寸（尺寸线、界线、数字）与折弯说明
        ex = d.extra or {}
        if d.view != "flat_pattern":
            continue
        if ex.get("sheet_pts") and ex.get("sheet_pos") and ex.get("orient"):
            (x1_, y1_), (x2_, y2_) = ex["sheet_pts"]
            px_, py_ = ex["sheet_pos"]
            hard.append((min(x1_, x2_, px_ - 4), min(y1_, y2_, py_) - 1, max(x1_, x2_, px_ + 4), max(y1_, y2_, py_) + 5)
                        if ex["orient"] == "h" else
                        (min(x1_, x2_, px_) - 5, min(y1_, y2_, py_ - 4), max(x1_, x2_, px_) + 1, max(y1_, y2_, py_ + 4)))
        if ex.get("box"):
            hard.append(tuple(ex["box"]))
    for d in plan.dims:  # 精度符号大致占位
        if d.kind in ("datum", "gtol", "roughness") and d.at is not None and d.view in vmap \
                and (d.extra or {}).get("attach") != "callout" \
                and not (d.ref.startswith("ra:hole:") and not (d.extra or {}).get("in_section")):
            # 挂在孔标注下的框格随标注摆放（below 计入）；孔的 Ra 排完后选边（标在剖视图孔壁上的照常占位）
            x, y = _uv_sheet(vmap[d.view], bbox, d.at)
            nx, ny = (d.extra or {}).get("normal", (0, 1))
            if d.kind == "roughness" and (nx, ny) != (0, 1):  # 同 render_gdt.roughness：引出 8 mm 后画符号
                hard.append(_ra_box(x, y, nx, ny, d.text))
            else:
                if d.kind == "datum":  # 三角 + 7 mm 引线 + 方框（沿法线）
                    bx_, by_ = x + nx * (7 + 3.5), y + ny * (7 + 3.5)
                    hard.append((min(x, bx_ - 4.5), min(y, by_ - 4.5), max(x, bx_ + 4.5), max(y, by_ + 4.5)))
                else:
                    hard.append((x - 4, y - 14, x + 26, y + 2))
    for s in plan.sections:  # 局部剖区域（剖面线 + 波浪线）：文字不得压在上面
        if s.kind == "local":
            loc = local_section_sheet(plan, s)
            if loc:
                xs, ys = [q[0] for q in loc["boundary"]], [q[1] for q in loc["boundary"]]
                hard.append((min(xs) - 1, min(ys), max(xs) + 1, max(ys)))
    feat: list[tuple[float, float, float, float]] = []  # 孔、型腔投影（文字不压图形）
    edges_: list[tuple[float, float, float, float]] = []  # 凸台轮廓小段：文字不压，引线可穿
    if part is not None:
        for h in part.holes:
            for v in vmap.values():
                if FACE_AXIS.get(h.face) != FACE_AXIS.get(v.type):
                    continue
                ha_, va_ = VIEW_AXES[v.type]
                for inst in h.instances:
                    if h.slot:
                        # Reserve both end arcs and the straight span. Native notes
                        # can extend below their insertion point by one line.
                        a, b, radius = h.capsule(inst)
                        ends = [face_point(h.face, cap, bbox, h.at) for cap in (a, b)]
                        pts = [_uv_sheet(v, bbox, (vc(q, ha_), vc(q, va_))) for q in ends]
                        xs, ys = zip(*pts)
                        margin = radius * v.scale + 1
                        feat.append((min(xs) - margin, min(ys) - margin,
                                     max(xs) + margin, max(ys) + margin + LABEL_H))
                        continue
                    x, y = _uv_sheet(v, bbox, (vc(inst.xyz, ha_), vc(inst.xyz, va_)))
                    r = h.max_dia / 2 * v.scale + 1
                    feat.append((x - r, y - r, x + r, y + r))
                if h.circular:
                    c = h.circular
                    cxyz = face_point(h.face, (c["center_u"], c["center_v"]), bbox, h.at)
                    x, y = _uv_sheet(v, bbox, (vc(cxyz, ha_), vc(cxyz, va_)))
                    r = c["pcd"] / 2 * v.scale
                    feat.append((x - r, y - r, x + r, y + r))
        for pk in part.pockets:
            for v in vmap.values():
                if pk["face"] in ("top", "bottom") and v.type in ("top", "bottom"):
                    ha_, va_ = VIEW_AXES[v.type]
                    pts = [_uv_sheet(v, bbox, (vc((x, y, 0), ha_), vc((x, y, 0), va_))) for x, y in pk["profile"].outline]
                    feat.append((min(q[0] for q in pts), min(q[1] for q in pts), max(q[0] for q in pts), max(q[1] for q in pts)))
        outl = [(bs["face"], bs["profile"]) for bs in part.bosses]  # 凸台：文字可放在凸台顶面内，只是不压轮廓线（轮廓按小段计）
        prof = getattr(part, "profile", None)
        if prof is not None and prof.shape != "rect" and not part.shaft_steps:  # 圆盘/异形底座外轮廓（矩形与视图框重合，已算视图）
            outl += [("top", prof), ("bottom", prof)]
        for face_, pr_ in outl:
            v = vmap.get(face_)
            if v is None:
                continue
            ha_, va_ = VIEW_AXES[v.type]
            pts = [_uv_sheet(v, bbox, (vc((x, y, 0), ha_), vc((x, y, 0), va_))) for x, y in pr_.drawn()]
            for q1, q2 in zip(pts, pts[1:] + pts[:1]):
                for k in range(max(1, math.ceil(math.dist(q1, q2) / 4))):  # 长边切成 ≤ 4 mm 的小段
                    t0, t1 = k / max(1, math.ceil(math.dist(q1, q2) / 4)), (k + 1) / max(1, math.ceil(math.dist(q1, q2) / 4))
                    a_ = (q1[0] + (q2[0] - q1[0]) * t0, q1[1] + (q2[1] - q1[1]) * t0)
                    b_ = (q1[0] + (q2[0] - q1[0]) * t1, q1[1] + (q2[1] - q1[1]) * t1)
                    edges_.append((min(a_[0], b_[0]) - 0.4, min(a_[1], b_[1]) - 0.4, max(a_[0], b_[0]) + 0.4, max(a_[1], b_[1]) + 0.4))
    if part is not None and part.bends and part.thickness:  # 钣金：各视图外轮廓内侧一个板厚处是折边壁线，文字不压
        for v in vmap.values():
            cx, cy = v.origin_on_sheet
            w, h = v.size_mm
            t_ = part.thickness * v.scale + 0.8
            x0, y0, x1, y1 = cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2
            hard += [(x0, y0, x0 + t_, y1), (x1 - t_, y0, x1, y1), (x0, y0, x1, y0 + t_), (x0, y1 - t_, x1, y1)]
    for s in plan.sections:  # 全剖/阶梯剖视图满布剖面线：文字压在上面须断开剖面线，尽量放到视图外
        if s.kind != "local" and s.view in vmap:
            v = vmap[s.view]
            cx, cy = v.origin_on_sheet
            w, h = v.size_mm
            feat.append((cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2))
    if part is not None and getattr(part, "weld_bodies", None):  # 焊接件：杆件/板件投影（文字不压型材）
        for body in part.weld_bodies:
            bb = Box(*body["box"])
            for v in vmap.values():
                if v.type not in VIEW_AXES:
                    continue
                ha_, va_ = VIEW_AXES[v.type]
                (u0, u1), (w0, w1) = vrange(bb, ha_), vrange(bb, va_)
                x0, y0 = _uv_sheet(v, bbox, (u0, w0))
                x1, y1 = _uv_sheet(v, bbox, (u1, w1))
                feat.append((min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)))
    for sec in plan.sections:  # 剖切符号与字母
        pv = vmap.get(sec.parent)
        if pv is None:
            continue
        ha_, va_ = VIEW_AXES[pv.type]
        for k_, q in enumerate(sec.cut_points):
            x, y = _uv_sheet(pv, bbox, (vc(q, ha_), vc(q, va_)))
            r_ = 6 if k_ in (0, len(sec.cut_points) - 1) else 10  # 转折处：字母在斜角 4.5–6.5 mm 处
            hard.append((x - r_, y - r_, x + r_, y + r_))
        if sec.cut_points:  # 起止处箭头 + 字母（与 render_svg._draw_cut_line 同算法：沿投射方向 9 mm）
            from ..section import AX, FRAME
            q0 = sec.cut_points[0]
            q1 = list(q0)
            q1[AX[FRAME[sec.view][1]]] += -1.0 if sec.view == "side_section" else 1.0
            p0 = _uv_sheet(pv, bbox, (vc(q0, ha_), vc(q0, va_)))
            p1 = _uv_sheet(pv, bbox, (vc(tuple(q1), ha_), vc(tuple(q1), va_)))
            n_ = math.dist(p0, p1) or 1.0
            ddx, ddy = (p1[0] - p0[0]) / n_, (p1[1] - p0[1]) / n_
            for q in (sec.cut_points[0], sec.cut_points[-1]):
                x, y = _uv_sheet(pv, bbox, (vc(q, ha_), vc(q, va_)))
                tx_, ty_ = x + ddx * 9, y + ddy * 9 - 1.5
                hard.append((min(x, tx_ - 3) - 0.5, min(y, ty_ - 1.0) - 0.5, max(x, tx_ + 3) + 0.5, max(y, ty_ + 4.0) + 0.5))
    ord_texts: list = []  # 坐标尺寸数字（引线穿过算硬伤）
    if part is not None:  # 孔的表面结构（默认在孔左侧，排完后才选边）：引线不穿默认位置的 Ra 值文字
        for d in plan.dims:
            ex_ = d.extra or {}
            if d.kind != "roughness" or not d.ref.startswith("ra:hole:") or d.at is None or d.view not in vmap \
                    or ex_.get("in_section") or tuple(ex_.get("normal", ())) != (-1, 0):
                continue
            h_ = next((h for h in part.holes if h.name == d.ref[len("ra:hole:"):]), None)
            if h_ is None:
                continue
            x, y = _uv_sheet(vmap[d.view], bbox, d.at)
            sx = x - ra_reach(-1, d.text, h_.max_dia / 2 * vmap[d.view].scale)
            ord_texts.append((sx + 5.0, y + 3.8, sx + 7 + len(d.text) * 2.0, y + 8.0))  # 只框 Ra 值文字（孔本身不算）
    for v in vmap.values():  # 总体尺寸数字（overall_dim_sheet 后定位，规则相同：先按它的规则占位，引线不穿）
        ha, va = VIEW_AXES[v.type]
        (ulo, uhi), (wlo, whi) = vrange(bbox, ha), vrange(bbox, va)
        (x0, y0), (x1, y1) = _uv_sheet(v, bbox, (ulo, wlo)), _uv_sheet(v, bbox, (uhi, whi))
        ords = [d for d in plan.dims if d.view == v.type]
        has_ord_h = any(d.kind == "ordinate" and d.axis == ha for d in ords)
        norms = [tuple(d.extra["normal"]) for d in ords if d.kind in ("datum", "gtol", "roughness")
                 and d.extra and "normal" in d.extra and not d.extra.get("attach")]
        for d in ords:
            ex_ = d.extra or {}
            if d.kind != "linear" or d.at is not None or ex_.get("install") or ex_.get("pitch") or ex_.get("fit") \
                    or ex_.get("hubkw"):
                continue
            tw = text_width(d.text, 3.5)
            if d.axis == ha:
                y = _overall_horizontal_y(plan, v, y0, has_ord_h, norms)
                xm = (x0 + x1) / 2 if tw <= abs(x1 - x0) - 1 else max(x0, x1) + 1.5 + tw / 2
                ord_texts.append((xm - tw / 2, y - 0.5, xm + tw / 2, y + 4.0))
                if y > y1:
                    hard.extend([(x0 - 2, y - 2, x1 + 2, y + 5),
                                 (x0 - 2, y1, x0 + 2, y), (x1 - 2, y1, x1 + 2, y)])
                if landscape_a4 or y > y1:
                    ord_texts.append((x0, y - 0.5, x1, y + 0.5))
            elif d.axis == va:
                x = x0 - (22 if (-1, 0) in norms else 10 + _cut_lane(plan, d.view))
                ym = (y0 + y1) / 2 if tw <= abs(y1 - y0) - 1 else min(y0, y1) - 1.5 - tw / 2
                ord_texts.append((x - 4.0, ym - tw / 2, x + 0.5, ym + tw / 2))
    for d in plan.dims:  # 坐标值数字（ordinate_dim_sheet 已定位；靠近剖切符号时外移 8 mm，按外移后的位置占位）
        ex = d.extra or {}
        if d.kind != "ordinate" or "sheet_pos" not in ex or d.view not in vmap:
            continue
        px_, py_ = ex["sheet_pos"]
        tw_ = text_width(d.text, ORD_H) + 0.5
        o_, k = 0.0, 0 if ex["orient"] == "h" else 1
        chain = [o.extra["sheet_pos"][k] for o in plan.dims if o.kind == "ordinate" and o.view == d.view
                 and (o.extra or {}).get("orient") == ex["orient"] and "sheet_pos" in o.extra]
        for sec in plan.sections:  # 有一个数字挨着剖切符号，这一侧整串外移
            pv = vmap.get(sec.parent)
            if pv is None or pv.type != d.view or not sec.cut_points:
                continue
            ha_, va_ = VIEW_AXES[pv.type]
            for q in (sec.cut_points[0], sec.cut_points[-1]):
                end = _uv_sheet(pv, bbox, (vc(q, ha_), vc(q, va_)))
                if any(abs(end[k] - t) < 13 for t in chain):
                    o_ = 8.0
        if ex["orient"] == "h":
            hard.append((px_ - 3.0, py_ - o_ - tw_ / 2 - 0.3, px_ + 0.5, py_ - o_ + tw_ / 2 + 0.3))  # 竖排文字以该点居中
            if landscape_a4 and ex.get("sheet_pts"):
                (_, _), (wx, wy) = ex["sheet_pts"]
                edges_.append((min(wx, px_) - .5, min(wy, py_), max(wx, px_) + .5, max(wy, py_)))
        else:
            hard.append((px_ + o_ - 0.5, py_ - 1.8, px_ + o_ + tw_, py_ + 1.8))
        ord_texts.append(hard[-1])
    for d in plan.dims:  # 轮毂键槽尺寸（_disc_keyway_sheet 已定位）：数字、尺寸线与界线都是硬障碍
        ex = d.extra or {}
        if not (ex.get("hubkw") or "deviations" in ex) or "sheet_pos" not in ex:
            continue
        px_, py_ = ex["sheet_pos"]
        tw_ = text_width(d.text, 3.5)
        (xa_, ya_), (xb_, yb_) = ex["sheet_pts"]
        if ex["orient"] == "h":
            hard.append((px_ - tw_ / 2 - 1, py_ - 1, px_ + tw_ / 2 + 1, py_ + 4.5))
            ord_texts.append(hard[-1])
            hard.append((min(xa_, px_ - tw_ / 2), py_ - 0.6, max(xb_, px_), py_ + 0.6))
            for x_ in (xa_, xb_):  # 尺寸界线（竖直，自槽底到尺寸线之上 2 mm）：文字不压，引线可穿
                edges_.append((x_ - 0.6, min(ya_, py_) - 0.5, x_ + 0.6, py_ + 2.5))
        else:
            hard.append((px_ - 4.5, py_ - tw_ / 2 - 1, px_ + 1, py_ + tw_ / 2 + 1))
            ord_texts.append(hard[-1])
            hard.append((px_ - 0.6, min(ya_, yb_, py_ - tw_ / 2), px_ + 0.6, max(ya_, yb_, py_ + tw_ / 2)))
            for x_, y_ in ((xa_, ya_), (xb_, yb_)):  # 尺寸界线（水平，自被注点到尺寸线之外 2 mm）：文字不压，引线可穿
                edges_.append((min(x_, px_) - 0.5, y_ - 0.6, px_ + 2.5, y_ + 0.6))
    leaders: list[tuple[tuple[float, float], tuple[float, float]]] = []
    labels = [d for d in plan.dims if d.kind in ("callout", "radius", "diameter") and d.view in vmap
              and not (plan.layout == "shaft" and d.kind == "diameter")]
    for d in labels:  # 各标注的引出点：别的标注文字不得压上（否则其引线无处可走）；自身引线从 1.5 mm 外起算，不受影响
        if d.at is not None:
            x, y = _uv_sheet(vmap[d.view], bbox, d.at)
            hard.append((x - 1.2, y - 1.2, x + 1.2, y + 1.2))
    for d in sorted(labels, key=lambda d: (not (d.extra or {}).get("toleranced_diameter"), -_tw(d.text))):
        v = vmap[d.view]
        cx, cy = v.origin_on_sheet
        anchors = [d.at] if d.at is not None else [None]
        anchors.extend((d.extra or {}).get("alternate_anchors", ()))
        outward = {}
        h_ = next((h for h in (part.holes if part is not None else []) if h.name == d.ref), None)
        recess_callout = h_ is not None and (h_.cbore is not None or h_.csink is not None)
        # 孔是基准（基准符号与孔的尺寸对齐，须同一个孔）时不换实例；挂在标注下的位置度框格、孔壁 Ra 不受影响
        dnames = {f"datum:{(x['name'] if isinstance(x, dict) else x.name)}" for x in (getattr(part, "datums", None) or [])
                  if (x["target"] if isinstance(x, dict) else x.target) == f"hole:{d.ref}"}
        tied = any(d2.kind == "datum" and (d2.ref.endswith(f"hole:{d.ref}") or d2.ref in dnames) for d2 in plan.dims)
        if d.kind == "callout" and h_ is not None and not h_.circular and not tied and v.type in VIEW_AXES \
                and FACE_AXIS.get(h_.face) == FACE_AXIS.get(v.type):
            ha_, va_ = VIEW_AXES[v.type]  # 多个同规格孔：引线可指向任一个，取最好放的
            anchors += [(vc(i.xyz, ha_), vc(i.xyz, va_)) for i in h_.instances[1:]]
        edge_anchors = False
        if h_ is not None and v.type in VIEW_AXES and FACE_AXIS.get(h_.face) == FACE_AXIS.get(v.type):
            ha_, va_ = VIEW_AXES[v.type]
            if h_.slot:
                anchors = []
                for inst in h_.instances[:1] if tied else h_.instances:
                    a, b, radius = h_.capsule(inst)
                    for cap, other in ((a, b), (b, a)):
                        tip = tuple(x + (x - y) * radius / h_.slot["length"] for x, y in zip(cap, other))
                        xyz = face_point(h_.face, tip, bbox, h_.at)
                        anchors.append((vc(xyz, ha_), vc(xyz, va_)))
                        if "slot_angle_deg" in (d.extra or {}):
                            outward[anchors[-1]] = (anchors[-1][0] - vc(inst.xyz, ha_),
                                                    anchors[-1][1] - vc(inst.xyz, va_))
                    if landscape_a4 and "slot_angle_deg" not in (d.extra or {}):
                        dx, dy = (b[0] - a[0]) * radius / h_.slot["length"], (b[1] - a[1]) * radius / h_.slot["length"]
                        u, w = inst.uv
                        for sign in (-1, 1):
                            xyz = face_point(h_.face, (u - sign * dy, w + sign * dx), bbox, h_.at)
                            anchor = (vc(xyz, ha_), vc(xyz, va_))
                            outward[anchor] = (anchor[0] - vc(inst.xyz, ha_), anchor[1] - vc(inst.xyz, va_))
                            anchors.append(anchor)
                edge_anchors = True
            elif h_.type == "tapped" or recess_callout:
                r = (h_.max_dia if (h_.cbore or h_.csink) and v.type == h_.face else h_.drill) / 2
                filter_rims = h_.cbore and v.type == h_.face == "top" and part.profile and not h_.plate_box
                if filter_rims:
                    from ..ir.resolve import dist_to_outline

                    intact = [pt for pt in anchors if dist_to_outline(pt, part.profile.outline) > r]
                    anchors = intact or anchors
                rims = {(u + du * r, w + dw * r): (du, dw) for u, w in anchors
                        for du, dw in ((0, 1), (1, 0), (0, -1), (-1, 0))}
                if filter_rims:
                    rims = {pt: direction for pt, direction in rims.items()
                            if dist_to_outline(pt, part.profile.outline) > 1e-6} or rims
                anchors = list(rims)
                if recess_callout:
                    outward = rims
                edge_anchors = True
            if v.type == "top" and (h_.slot or h_.type == "tapped"):
                # A leader on the section line can select its sketch segment
                # instead of the hole rim. Keep a free point on the same group.
                cuts = [s.path[0][2] for s in plan.sections
                        if s.kind == "full" and s.parent == "top" and s.view == "front"]
                if cuts:
                    anchors = [pt for pt in anchors if all(abs(pt[1] - y) > 1e-7 for y in cuts)] or anchors
        pk_ = next((pk for pk in (part.pockets if part is not None else []) if pk["name"] == d.ref), None)
        if d.kind == "callout" and pk_ is not None and d.at is not None and v.type in ("top", "bottom") \
                and not (d.extra or {}).get("shoulder_edge") \
                and pk_["face"] in ("top", "bottom") and "×R" not in d.text:  # 型腔：引出点可取任一边中点（注圆角的须指在圆弧上，不换）
            ha_, va_ = VIEW_AXES[v.type]
            ol = list(pk_["profile"].outline)
            # 边中点总在轮廓上（圆角型腔的角点不在），圆形等多点轮廓取均布的 8 点
            cand_ = [((ol[k][0] + ol[(k + 1) % len(ol)][0]) / 2, (ol[k][1] + ol[(k + 1) % len(ol)][1]) / 2)
                     for k in range(len(ol))] if len(ol) <= 8 else ol[::max(1, len(ol) // 8)]
            if part.profile and part.profile.shape == "circle" and pk_["profile"].shape == "polygon":
                # A corner removed by a fillet cannot carry a native leader.
                anchors = []
                cand_ = [((x + a) / 2, (y + b) / 2) for (x, y), (a, b) in zip(ol, ol[1:] + ol[:1])]
            if pk_["profile"].shape == "slot":
                # The short sides of the slot's bounding polygon are chords, not model edges.
                slot = pk_["profile"].data
                u, w = slot["center"]
                a = math.radians(slot["angle"])
                dx, dy = slot["length"] / 2 * math.cos(a), slot["length"] / 2 * math.sin(a)
                cand_ = [(u + dx, w + dy), (u - dx, w - dy)]
                if not (d.extra or {}).get("recessed_slot"):
                    cand_ = [*ol, *cand_]
            anchors += [(vc((x, y, 0.0), ha_), vc((x, y, 0.0), va_)) for x, y in cand_
                        if abs(vc((x, y, 0.0), ha_) - d.at[0]) > 1e-6 or abs(vc((x, y, 0.0), va_) - d.at[1]) > 1e-6]
            if part.profile and part.profile.shape == "polygon" and pk_["profile"].shape in ("circle", "rect"):
                from ..ir.resolve import dist_to_outline

                # Discard the open side of a notch and any portions removed by
                # another cut on this face (for example reliefs at the root).
                others = [pk["profile"] for pk in part.pockets if pk is not pk_
                          and pk["face"] == pk_["face"] and pk["at"] == pk_["at"]]
                points = [(x, y, 0.) for x, y in cand_ if dist_to_outline((x, y), part.profile.outline) > 1e-6
                          and all(dist_to_outline((x, y), other.outline) < -1e-6 for other in others)]
                anchors = [(vc(pt, ha_), vc(pt, va_)) for pt in points] or anchors
            if d.text.startswith("轮廓按模型") and pk_["profile"].shape == "rect":
                clipped = [(min(max(x, bbox.xmin), bbox.xmax), min(max(y, bbox.ymin), bbox.ymax)) for x, y in ol]
                x0, x1, y0, y1 = pk_["profile"].bbox2d
                openings = [(axis, edge, direction) for outside, axis, edge, direction in (
                    (x0 < bbox.xmin, 0, bbox.xmin, (-1, 0, 0)), (x1 > bbox.xmax, 0, bbox.xmax, (1, 0, 0)),
                    (y0 < bbox.ymin, 1, bbox.ymin, (0, -1, 0)), (y1 > bbox.ymax, 1, bbox.ymax, (0, 1, 0)),
                ) if outside]
                fractions = (.2, .5, .8) if len(openings) > 1 else (.5,)
                points = [(a + (c - a) * t, b + (e - b) * t)
                          for (a, b), (c, e) in zip(clipped, clipped[1:] + clipped[:1]) for t in fractions]
                interior = [(x, y, 0) for x, y in points if bbox.xmin < x < bbox.xmax and bbox.ymin < y < bbox.ymax]
                anchors = [(vc(point, ha_), vc(point, va_)) for point in interior] or anchors
                if openings and pk_["face"] == v.type:
                    for model_point, anchor in zip(interior, anchors):
                        _, _, direction = min(openings, key=lambda opening: abs(model_point[opening[0]] - opening[1]))
                        outward[anchor] = (vc(direction, ha_), vc(direction, va_))
        tw = _tw(d.text) + 1
        if (d.extra or {}).get("boss_count") and part.holes:
            # Leave room for the native quantity prefix and the adjacent hole leader elbow.
            tw += 4
        toleranced = bool((d.extra or {}).get("toleranced_diameter"))
        if landscape_a4 or recess_callout:
            # Symbol widths and the native stacked tolerances need their full printed clearance.
            symbols = sum(d.text.count(symbol) for symbol in "⌴⌵↧")
            tw += max(3 if recess_callout else 0, 2 * symbols) + (8 if toleranced else 0)
        above = 4.0 if toleranced else 0.0
        diameter = (d.extra or {}).get("through_diameter")
        grouped_through = diameter is not None and diameter["count"] > 1
        frame = next((d2 for d2 in plan.dims if d2.kind == "gtol" and (d2.extra or {}).get("attach") == "callout"
                      and d2.ref.endswith(f"hole:{d.ref}")), None)
        below = 4.0 if landscape_a4 and toleranced else 0.0
        limits = (d.extra or {}).get("toleranced_diameter")
        grouped_limits = bool(limits and limits["count"] > 1)
        grouped_tap = (h_ is not None and h_.type == "tapped" and len(h_.instances) > 1
                       and (d.extra or {}).get("outside_view") and d.kind == "callout")
        if grouped_tap:
            # A native thread note descends below its insertion point. The
            # overall dimension's witness extends beyond the model outline.
            below = max(below, 4.)
        if grouped_limits:
            # A grouped native diameter adds a prefix and printed zeroes.
            # The lower deviation sits below the planned text insertion.
            tw += 10
            below = max(below, 4.)
        # With ordinate chains, a leader inside the view can run through
        # extension lines and hidden edges missing from the visible contour.
        pocket_ordinates = (pk_ is not None and d.kind == "callout" and part.profile
                            and part.profile.shape == "rect" and v.type in ("top", "bottom")
                            and any(o.view == d.view and o.kind == "ordinate" for o in plan.dims))
        external = pocket_ordinates or recess_callout or (d.kind == "callout" and part and part.profile
                                      and part.profile.shape == "polygon"
                                      and any(o.view == d.view and (o.kind == "ordinate"
                                              or (o.extra or {}).get("groove_width_points")) for o in plan.dims))
        if external:
            # A native note descends several millimeters from its insertion point.
            below = max(below, 5.0)
        if frame is not None:  # 孔标注下方挂位置度框格：占位一并计入
            cells = frame.extra.get("cells", ["", "", ""])
            fw = 7.0 + max(7.0, len(cells[1]) * 2.2 + 3) + 6.0 * len(cells[2:]) if len(cells) > 1 else 14.0
            tw, below = max(tw, fw + 1), max(below, 6.5)
        # 孔的引线从孔轮廓沿径向引出（GB/T 4458.4：指向圆心、箭头止于轮廓），大孔才能把标注引到视图外
        rr = h_.max_dia / 2 * v.scale if d.kind == "callout" and h_ is not None and not h_.circular \
            and v.type in VIEW_AXES and FACE_AXIS.get(h_.face) == FACE_AXIS.get(v.type) and not edge_anchors else 0.0
        best = None
        # The printed diameter symbol, trailing zeros and through suffix can
        # extend past the estimated text box into an earlier leader.
        if ((d.extra or {}).get("through_diameter") or {}).get("count", 0) > 1 and leaders:
            tw += 5
        pool: list = []
        label_obstacles = hard
        if pocket_ordinates and v.type in unused_overall:
            label_obstacles = [b for b in hard if b is not unused_overall[v.type]]
        label_edges = edges_
        if grouped_tap:
            label_edges = list(label_edges)
            x0, _, x1, _ = _view_box(v)
            for other in plan.dims:
                extra = other.extra or {}
                if (other.view == d.view and other.kind == "linear" and extra.get("orient") == "v"
                        and extra.get("sheet_pos") and extra.get("sheet_pts")):
                    x = extra["sheet_pos"][0]
                    edge = x0 if x < x0 else x1
                    for _, y in extra["sheet_pts"]:
                        label_edges.append((min(x, edge)-3, y-2, max(x, edge)+3, y+2))
        if grouped_limits:
            # Keep the full native label clear of the group's centre marks,
            # including the portions that extend beyond each projected rim.
            reach = limits["mm"]*v.scale/2+6
            label_edges = [*label_edges, *((x-reach, y-reach, x+reach, y+reach)
                                          for c in limits["centers"] for x, y in [_uv_sheet(v, bbox, c)])]
            # Include extension lines of adjacent ordinates, not just the
            # ordinate text and the centres of this hole group.
            for other in plan.dims:
                extra = other.extra or {}
                if (other.view == d.view and other.kind == "ordinate" and extra.get("sheet_pos")
                        and extra.get("sheet_pts")):
                    x, y = extra["sheet_pts"][-1]
                    px, py = extra["sheet_pos"]
                    if extra.get("orient") == "h":
                        label_edges.append((x-2, min(y, py), x+2, max(y, py)))
                    else:
                        label_edges.append((min(x, px), y-2, max(x, px), y+2))
        if h_ and any(h.face == h_.face and h.slot and h.drill_point_depth for h in part.holes):
            # SW's depth symbol and the native note descend from the anchor.
            # A leader planned just above the edge can put the text across it.
            below = max(below, 6.)
            x0, y0, x1, y1 = _view_box(v)
            label_edges = [*edges_, (x0 - 1, y0 - 1, x1 + 1, y1 + 1)]
        side_tap = part and any(h.name == d.ref and h.type == "tapped" and not h.through
                                and h.face in ("front", "back", "left", "right") for h in part.holes)
        if side_tap:
            # Two depth symbols extend a blind-tap note. Keep its descending
            # text clear of the frame and outside arrows on narrow side views.
            tw += 4
            below = max(below, 5.5)
            x0, y0, x1, y1 = _view_box(v)
            label_edges = [*edges_, (0, 0, plan.frame_left_mm + 2, H),
                           (x0 - 16, y0 - 9, x1 + 16, y1 + 9)]
        disc_table = bool(plan.hole_table and part and part.profile and part.profile.shape == "circle")
        if (landscape_a4 and not recess_callout) or disc_table:
            # Leave clearance for native note text, which descends from its insertion point.
            label_obstacles = [*hard, *((x0 - 2, y0 - 2, x1 + 2, y1 + 4) for other in vmap.values()
                                        if other is not v for x0, y0, x1, y1 in [_view_box(other)])]
        if grouped_through or toleranced or grouped_tap:
            # Stacked diameter limits and the native leader extend below the planned baseline.
            x0, y0, x1, y1 = _view_box(v)
            margin = 5 if toleranced else 3
            label_edges = [*label_edges, (x0, y0 - margin, x1, y0 + margin),
                           (x0, y1 - margin, x1, y1 + margin)]
            shoulder_edges = (y0, y1)
        if landscape_a4 and grouped_through:
            horizontal = [other.extra["sheet_pos"] for other in plan.dims if other.kind == "ordinate"
                          and other.view == d.view and (other.extra or {}).get("orient") == "h"]
            if horizontal:
                xs, ys = zip(*horizontal)
                label_edges.append((min(xs), min(ys) - 2.5, max(xs), max(ys) + 2.5))
        if (d.extra or {}).get("outside_view") or external:
            x0, y0, x1, y1 = _view_box(v)
            vertical = [text_width(other.text, 3.5) for other in plan.dims
                        if other.view == v.type and other.kind == "ordinate" and other.axis == VIEW_AXES[v.type][1]]
            right_clearance = 9 + max(vertical) if vertical else 0
            # SolidWorks notes can straddle the planned text baseline.
            label_obstacles = [*label_obstacles, (x0 - 1, y0 - 4, x1 + right_clearance, y1 + 5)]
        if external:
            # Native view outlines are larger than the planned model silhouette.
            view_clearances = [(x0 - 6, y0 - 6, x1 + 6, y1 + 7) for other in vmap.values()
                               for x0, y0, x1, y1 in [_view_box(other)]]
            label_obstacles = [*label_obstacles, *view_clearances]
        near_flare = (part is not None and v.type == "top" and (d.extra or {}).get("outside_view")
                      and any(q.get("entry_flare") and q["face"] == "top" for q in part.pockets)
                      and (pk_ is not None or any(f["name"] == d.ref and f["edges"] == "outer_vertical"
                                                  for f in part.finishes)))
        boss_leader = (d.extra or {}).get("boss_count") and (d.extra or {}).get("outside_view")
        single = (d.extra or {}).get("individual_boss")
        if single:
            single["center_mm"] = _uv_sheet(v, bbox, single["center"])
            single["radius_mm"] = single["diameter"] * v.scale / 2
        if boss_leader or single:
            # Also try a shoulder in the narrow lane under a projected dimension.
            shoulder_edges = (_view_box(v)[1], _view_box(v)[3]+2.2)
        paired_boss = grouped_through and part and v.type == "top" and any(
            o.view == d.view and (o.extra or {}).get("individual_boss") for o in plan.dims)
        if paired_boss:
            shoulder_edges = (_view_box(v)[1], _view_box(v)[3]+2.5)
        angled_slot = "slot_angle_deg" in (d.extra or {})
        if angled_slot:
            shoulder_edges = (_view_box(v)[1], _view_box(v)[3] + 10)
        for at_ in anchors:
            if at_ is not None:
                ax, ay = _uv_sheet(v, bbox, at_)
            else:
                ax, ay = cx + v.size_mm[0] / 2, cy + v.size_mm[1] / 2
            best = _best_label(best, at_, ax, ay, tw, W, H, label_obstacles, soft, feat, leaders, below, rr, ord_texts,
                               label_edges, pool, outward=outward.get(at_), above=above, extended=near_flare,
                               pocket_lane=bool(pocket_ordinates), both_shoulders=paired_boss,
                               view_edges=shoulder_edges if grouped_through or grouped_limits or grouped_tap or boss_leader or single or angled_slot else None)
        if (d.extra or {}).get("boss_count") and any(o.view == d.view and (o.extra or {}).get("reverse_rims")
                                                    for o in plan.dims):
            # Preserve a clear strip between the top edge and the upper
            # dimension line, including when a placement retry selects an alternate.
            left, _, right, top = _view_box(v)
            upper = _overall_horizontal_y(plan, v, _view_box(v)[1], True, [])
            clear = [c for c in pool if top + 6 <= c[2] <= upper - 6
                     and left + 2 <= c[4][0] and c[4][2] <= right - 2]
            if clear:
                pool = clear
                best = min(pool, key=lambda candidate: candidate[0])
        if near_flare:
            # On a dense cavity layout a low-cost fallback can put the text
            # across an ordinate extension or inside the next projected view.
            def crosses_text(candidate):
                _, ex, ey, _, box, _, ax, ay = candidate
                return (any(_seg_box((ax, ay), (ex, ey), (x0-1, y0-2, x1+2, y1+2))
                            for x0, y0, x1, y1 in ord_texts)
                        or any(_seg_box(a, b, box) for a, b in leaders))

            clear = [candidate for candidate in pool if candidate[0] < 5000
                     and candidate[4][0] >= plan.frame_left_mm + 2
                     and not any(_box_hit(candidate[4], box) for box in label_obstacles + soft)]
            if clear:
                clear = [c for c in clear if not crosses_text(c)] or clear
                clear = [c for c in clear if (c[2]-cy)*(c[7]-cy) >= 0] or clear
                clear = [c for c in clear if (c[1]-cx)*(c[6]-cx) >= 0] or clear
                pool = clear
                best = min(pool, key=lambda candidate: candidate[0])
        if disc_table:
            # A lower view may otherwise put its pocket note above or across
            # the adjacent thin edge view. Keep the entire leader in its lane.
            lower, upper = 0., H
            for other in vmap.values():
                x0, y0, x1, y1 = _view_box(other)
                if x0 <= cx <= x1:
                    if y1 < cy:
                        lower = max(lower, y1 + 6)
                    if y0 > cy:
                        upper = min(upper, y0 - 16)
            clear = [candidate for candidate in pool if candidate[0] < 5000
                     and lower < candidate[4][1] and candidate[4][3] < upper]
            if clear:
                pool = clear
                best = min(pool, key=lambda candidate: candidate[0])
        if external:
            # Keep the same view clearance during preview-driven retries.
            clear = [candidate for candidate in pool if candidate[0] < 5000
                     and not any(_box_hit(candidate[4], box) for box in view_clearances)]
            if clear:
                pool = clear
                best = min(pool, key=lambda candidate: candidate[0])

        if (v.type == "top" and h_ is not None and not h_.slot
                and any((other.extra or {}).get("recessed_slot") for other in plan.dims)):
            # A small pilot at the centre can otherwise point straight across
            # both rims of an unrelated recess. Include the semicircular ends.
            seats = []
            for seat in part.pockets:
                data = seat["profile"].data
                x, y = _uv_sheet(v, bbox, data["center"])
                a, b = (data["length"], data["width"]) if data["angle"] % 180 == 0 else (data["width"], data["length"])
                dx, dy = a*v.scale/2+1, b*v.scale/2+1
                seats.append((x-dx, y-dy, x+dx, y+dy))
            clear = [c for c in pool if c[0] < 5000 and
                     not any(_seg_box((c[6], c[7]), (c[1], c[2]), box) for box in seats)]
            if clear:
                pool = clear
                best = min(pool, key=lambda c: c[0])

        if (d.extra or {}).get("recessed_slot"):
            # The depth note can clear the section while its slanted leader
            # still cuts through it. Reject that route even on a layout retry.
            others = [(x0-2, y0-2, x1+2, y1+2) for other in vmap.values() if other is not v
                      for x0, y0, x1, y1 in [_view_box(other)]]
            clear = [c for c in pool if c[0] < 5000 and
                     not any(_seg_box((c[6], c[7]), (c[1], c[2]), box) for box in others)]
            if clear:
                pool = clear
                best = min(pool, key=lambda c: c[0])

        if recess_callout and part.pockets and v.type in ("top", "bottom"):
            # Avoid crowding the ordinate stacks at the sides of the view.
            _, low, _, high = _view_box(v)
            vertical = [c for c in pool if c[0] < 1000 and (c[4][3] < low or c[4][1] > high)]
            if vertical:
                pool = vertical
                best = min(pool, key=lambda candidate: candidate[0])
        if pocket_ordinates:
            # SW places rotated ordinate text below its insertion point, and
            # attaches the straight leader to the middle of the note's end.
            digits = []
            for o in plan.dims:
                if o.view != d.view or o.kind != "ordinate" or not (o.extra or {}).get("sheet_pos"):
                    continue
                x, y = o.extra["sheet_pos"]
                width = 2.0 * len(o.text) + 3.
                digits.append((x-3, y-width, x+2, y+2) if o.extra["orient"] == "h"
                              else (x-1, y-2.5, x+width, y+2.5))
            notes = notes_box(plan)
            clear = [c for c in pool if c[0] < 5000 and c[4][0] >= plan.frame_left_mm + 2
                     and not any(_box_hit(c[4], box) for box in label_obstacles)
                     and not (notes and _seg_box((c[6], c[7]), (c[1], c[2]-1.5), notes))
                     and not any(_seg_box((c[6], c[7]), (c[1], c[2]-1.5), box)
                                 or _box_hit(c[4], box) for box in digits)]
            if clear:
                # Prefer a short path out of the nearest half of the view.
                pool = [c for c in clear if (c[2]-cy)*(c[7]-cy) >= 0] or clear
                pool = [c for c in pool if not any(_leaders_cross((c[6], c[7]), (c[1], c[2]-1.5), a, b)
                                                    for a, b in leaders)] or pool
                best = min(pool, key=lambda candidate: candidate[0])

        if ((d.extra or {}).get("through_diameter") or {}).get("count", 0) > 1 and leaders:
            # Keep the entire printed note outside rotated ordinate numbers.
            digits = [(o.extra["sheet_pos"][0]-2, o.extra["sheet_pos"][1]-2*len(o.text)-3,
                       o.extra["sheet_pos"][0]+2, o.extra["sheet_pos"][1]+2)
                      for o in plan.dims if o.kind == "ordinate" and o.view == d.view
                      and (o.extra or {}).get("orient") == "h" and o.extra.get("sheet_pos")]
            clear = [c for c in pool if c[0] < min(1000, best[0]+200) and c[3] > 0
                     and not any(_seg_box((c[6], c[7]), (c[1], c[2]), b) or _box_hit(c[4], b) for b in digits)
                     and not any(_seg_box(a, b, c[4]) for a, b in leaders)]
            if clear:
                best = min(clear, key=lambda c: c[0])

        if single:
            left, low, right, high = _view_box(v)
            clear = [c for c in pool if c[0] < 1000 and
                     (c[4][2] < left-2 or c[4][0] > right+2 or c[4][3] < low-3 or c[2] >= high+6
                      or (left+2 < c[4][0] and c[4][2] < right-2 and low+7 < c[2] < high-7))]
            if clear:
                # Near the upper edge the last ordinate extension is at
                # the height of the boss centre. Keep its note above it.
                pool = [c for c in clear if high-14 < c[7] and high+6 <= c[2] <= high+14
                        and c[4][0] >= plan.frame_left_mm+5 and c[3] > 0] or clear
                best = min(pool, key=lambda c: c[0])

        if paired_boss:
            # The native horizontal diameter can attach at either end of
            # the underline. Check both routes from the actual hole centre.
            left, low, right, high = _view_box(v)
            pads = [(_uv_sheet(v, bbox, b["profile"].data["center"]), b["profile"].data["diameter"]*v.scale/2)
                    for b in part.bosses if b["face"] == "top" and b["profile"].shape == "circle"]
            def clear_path(c):
                if c[5] is None:
                    return False
                center = _uv_sheet(v, bbox, c[5])
                return all(_seg_point_dist(pt, center, (x, c[2])) > radius + 2
                           for pt, radius in pads for x in (c[1], c[4][2]+3))
            clear = [c for c in pool if c[0] < 1000 and c[3] > 0 and c[2] > high+6
                     and c[4][0] >= plan.frame_left_mm+5 and clear_path(c)]
            if clear:
                pool = clear
                best = min(pool, key=lambda c: c[0])

        if grouped_through and landscape_a4 and part and part.bosses and v.type == "top" and ord_texts:
            # Native hole dimensions can attach to either end of the underline.
            # Prefer the open side opposite the rotated X ordinate chain.
            _, _, _, high = _view_box(v)
            clear = [c for c in pool if c[0] < 1000 and c[2] >= high + 6 and c[3] < 0
                     and (c[1]-c[6])*c[3] > 0 and not any(_box_hit(c[4], b) for b in label_obstacles)]
            if clear:
                pool = clear
                best = min(pool, key=lambda c: c[0])

        if (d.extra or {}).get("boss_count", 0) > 1 and part.holes and landscape_a4:
            # A grouped boss note can attach at its printed left edge even when
            # the planned elbow is on the right. Keep both off ordinate digits.
            digits = [(o.extra["sheet_pos"][0]-2, o.extra["sheet_pos"][1]-2*len(o.text)-3,
                       o.extra["sheet_pos"][0]+2, o.extra["sheet_pos"][1]+2)
                      for o in plan.dims if o.kind == "ordinate" and o.view == d.view
                      and (o.extra or {}).get("orient") == "h" and o.extra.get("sheet_pos")]
            if digits:
                clear = [c for c in pool if c[0] < 1000 and c[3] > 0
                         and not any(_leaders_cross((c[6], c[7]), (c[1], c[2]), a, b) for a, b in leaders)
                         and not any(_box_hit(c[4], b) or _seg_box((c[6], c[7]), (c[1], c[2]), b)
                                     for b in digits)]
                if clear:
                    pool = clear
                    best = min(pool, key=lambda c: c[0])

        if (diameter and diameter["count"] == 1 and v.type == "top" and part and part.bosses
                and any((o.extra or {}).get("pin_center")
                        or ((o.extra or {}).get("through_diameter") or {}).get("count", 0) > 1
                        for o in plan.dims if o.view == d.view)):
            # Small native diameter text runs back along the sloping leader.
            # Its symbol can touch the silhouette even when the elbow clears.
            left, low, right, high = _view_box(v)
            if best[2] >= high-1:
                clear = [c for c in pool if high+9 <= c[2] <= high+19 and c[0] < 1000
                         and not any(_box_hit(c[4], b) for b in label_obstacles)
                         and c[4][0] >= plan.frame_left_mm+5]
                if any((o.extra or {}).get("pin_center") for o in plan.dims if o.view == d.view):
                    # On a pin plate there may be no free upper lane between
                    # the two inward leaders. Try the open plate face first.
                    inside = [c for c in pool if c[0] < 500 and low+8 <= c[2] <= high-9
                              and left+6 <= c[4][0] and c[4][2] <= right-6
                              and not any(_seg_cross((c[6], c[7]), (c[1], c[2]), a, b) for a, b in leaders)]
                    # Stay in the central opening between the end feet.
                    # Their ordinate lines run across the upper and lower rim.
                    inside = [c for c in inside if abs(c[2]-cy) <= (high-low)/10
                              and (c[1]-c[6])*(cx-c[6]) > 0]
                    clear = inside or clear
                if clear:
                    pool = clear
                    best = min(pool, key=lambda c: c[0])
        if boss_leader:
            # Native horizontal boss text descends below its planned elbow.
            # Keep retries clear too, including anchors very near the top rim.
            left, low, right, high = _view_box(v)
            safe = [c for c in pool if c[0] < 5000 and
                    (c[4][2] < left-2 or c[4][0] > right+2 or c[4][3] < low-3 or c[2] >= high+6)
                    and not any(_box_hit(c[4], b) for b in label_obstacles)]
            if safe:
                if pin := d.extra.get("pin_center"):
                    px, py = _uv_sheet(v, bbox, pin)
                    # Do not send the arrow back through its own circular rim
                    # or through the neighbouring support cylinder.
                    obstacles = []
                    for b in part.bosses:
                        if b["name"] != d.ref:
                            x, y = _uv_sheet(v, bbox, b["profile"].data["center"])
                            rad = b["profile"].data["diameter"]*v.scale/2+.6
                            obstacles.append((x-rad, y-rad, x+rad, y+rad))
                    safe = [c for c in safe if (c[1]-c[6])*(c[6]-px)+(c[2]-c[7])*(c[7]-py) > 0
                            and not any(_seg_box((c[6], c[7]), (c[1], c[2]-1.5), b) for b in obstacles)] or safe
                    safe = [c for c in safe if (c[1]-c[6])*(cx-px) > 0 and c[2] >= high+6
                            and c[4][0] >= plan.frame_left_mm+5 and c[4][2] <= W-12] or safe
                pool = [c for c in safe if c[4][0] >= plan.frame_left_mm+5 and high+6 <= c[2] <= high+12] or safe
                best = min(pool, key=lambda c: c[0])

        if angled_slot:
            # A long slot label can be clear while its arrow crosses a
            # neighbouring projection. Filter retries as well as the first pick.
            others = [_view_box(o) for o in plan.views if o is not v and o.size_mm]
            clear = [c for c in pool if c[4][0] >= plan.frame_left_mm + 3 and c[0] < 1000
                     and not any(_leader_enters_box(c[6:8], c[1:3], box) for box in others)
                     and not any(_leaders_cross(c[6:8], c[1:3], a, b) for a, b in leaders)]
            if clear:
                # Leave the lower lane for the next slot to the right when
                # long labels would otherwise force its arrow through this one.
                if any(o.view == d.view and "slot_angle_deg" in (o.extra or {})
                       and not o.extra.get("label") and o.at and d.at and o.at[0] > d.at[0]
                       for o in plan.dims):
                    clear = [c for c in clear if c[2] >= _view_box(v)[3] + 28] or clear
                pool = clear
                best = min(pool, key=lambda c: c[0])

        def _lab(c_):
            _, ex, ey, dirn, box, _at, ax, ay = c_
            return {"anchor": (round(ax, 2), round(ay, 2)), "elbow": (round(ex, 2), round(ey, 2)),
                    "text_at": (round(box[0] + 0.5, 2), round(ey + 0.8, 2)),
                    "end": (round(ex + dirn * tw, 2), round(ey, 2)), "dir": dirn,
                    **({"on_edge": True} if rr >= 5 or edge_anchors else {})}
        alts = []
        if d.kind in ("callout", "diameter"):  # 备选（出图检查仍压线压字时按代价顺序试，callout_retry）
            for c_ in sorted(pool, key=lambda t: t[0])[1:]:  # 孔是基准：引出点不换（挂的框格随标注移，见 callout_retry）
                if c_[0] >= 5000 or len(alts) >= 40:
                    break
                if tied and c_[5] != best[5]:
                    continue
                alts.append({**_lab(c_), **({"_at": (round(c_[5][0], 6), round(c_[5][1], 6))} if c_[5] is not None else {})})
        _, ex, ey, dirn, box, at_, ax, ay = best
        if at_ is not None and at_ != d.at:
            d.at = (round(at_[0], 6), round(at_[1], 6))
        hard.append(box)
        ord_texts.append(box)  # 后放的引线不得穿过已放的标注文字
        leaders.append(((ax, ay), (ex, ey)))
        d.extra = {**(d.extra or {}), "label": _lab(best), **({"_alts": alts} if alts else {})}
    _flip_hole_roughness(plan, vmap, bbox, part, hard, feat)


def _best_label(best, at_, ax0, ay0, tw, W, H, hard, soft, feat, leaders, below: float = 0.0, rr: float = 0.0,
                texts: list | None = None, edges: list | None = None, pool: list | None = None, *, outward=None,
                above: float = 0.0, extended: bool = False, pocket_lane: bool = False, both_shoulders: bool = False, view_edges=None):
    """引出标注一个锚点的 8 方向 × 7 档长度候选，与当前最优比较（代价：长度 + 压线/压图/交叉/出图框罚分）。
    rr ≥ 5：锚点为孔心，引线起点取在孔轮廓上（沿引线方向偏 rr）；返回的 ax, ay 为该轮廓点。"""
    lengths = (10, 16, 24, 34, 46, 60, 80) + ((98, 112, 134) if extended else ()) + ((19, 21) if pocket_lane else ())
    if view_edges:
        # Fit a horizontal shoulder between the silhouette and an adjacent
        # view. Fixed length increments can jump over the only open lane.
        low, high = view_edges
        rim = rr if rr >= 5 else 0.
        lengths += tuple(length for offset in (high - ay0 + 4 + below, ay0 - low + 4 + LABEL_H + above)
                         for angle in ((75, 45, 55, 60) if both_shoulders else (75, 45)) if 10 <= (length := offset / math.sin(math.radians(angle)) - rim) <= 80)
    for L in lengths:
        for ang, dd in [(a_, None) for a_ in (45, 135, -45, -135, 25, 155, -25, -155)] + \
                ([(a_, None) for a_ in (5, -5, 10, -10, 18, -18, 32, -32, 170, -170)] if extended else []) + \
                ([(125, 1), (120, 1), (55, 1)] if both_shoulders else []) + [(a_, d_) for a_ in (75, 105, -75, -105) for d_ in (1, -1)]:  # 近竖直引线：文字可朝任一侧
            c_, s_ = math.cos(math.radians(ang)), math.sin(math.radians(ang))
            if outward is not None and c_ * outward[0] + s_ * outward[1] <= 0:
                continue
            ax, ay = (ax0 + rr * c_, ay0 + rr * s_) if rr >= 5 else (ax0, ay0)
            ex, ey = ax + L * c_, ay + L * s_
            dirn = dd or (1 if math.cos(math.radians(ang)) >= 0 else -1)
            x0, x1 = (ex, ex + tw) if dirn > 0 else (ex - tw, ex)
            box = (x0, ey - 0.5 - below, x1, ey + LABEL_H + 0.5 + above)
            cost = L * 1.5
            if box[0] < 8 or box[2] > W - 8 or box[1] < 8 or box[3] > H - 8:
                cost += 5000
            cost += sum(1000 for hb in hard if _box_hit(box, hb) > 0)
            for sb in soft:  # 压视图：260，孔标注尽量排到视图外；骑在视图轮廓线上（部分在内）更差：+600
                a_ = _box_hit(box, sb)
                if a_ > 0:
                    cost += 260 + (600 if a_ < (box[2] - box[0]) * (box[3] - box[1]) - 1e-6 else 0)
            cost += sum(400 for fb in feat if _box_hit(box, fb) > 0)
            cost += 1000 * any(_box_hit(box, eb) > 0 for eb in edges or [])  # 压凸台轮廓线
            cost += sum(300 for l1, l2 in leaders if _seg_cross((ax, ay), (ex, ey), l1, l2))
            cost += sum(1000 for l1, l2 in leaders if _seg_box(l1, l2, box))  # 文字不压先放的引线（同文字相压）
            sx_, sy_ = ax + 1.5 * math.cos(math.radians(ang)), ay + 1.5 * math.sin(math.radians(ang))  # 锚点本身可能落在别的框内
            cost += sum(300 for hb in hard if _seg_box((sx_, sy_), (ex, ey), hb))
            cost += sum(1000 for tb in texts or [] if _seg_box((sx_, sy_), (ex, ey), tb))  # 引线不穿坐标尺寸数字
            if below > 0:  # 文字下方挂框格：引线（自折点向下斜到孔）不穿过框格
                fb_ = (min(ex, ex + dirn * tw) + 0.5, ey - below, max(ex, ex + dirn * tw) - 0.5, ey - 1.0)
                cost += 1000 * _seg_box((sx_, sy_), (ex, ey), fb_)
            cost += sum(400 for fb in feat if _seg_through((sx_, sy_), (ex, ey), fb)  # 引线穿过别的孔/型腔
                        and not (fb[0] <= ax0 <= fb[2] and fb[1] <= ay0 <= fb[3]))
            if pool is not None:
                pool.append((cost, ex, ey, dirn, box, at_, ax, ay))
            if best is None or cost < best[0]:
                best = (cost, ex, ey, dirn, box, at_, ax, ay)
    return best


def precision_sheet(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """精度符号（基准、几何公差框格、表面结构）的图纸坐标（mm），供 CAD 原生符号定位：
    extra["sheet_at"] = 贴在被测/基准要素上的点（用于选中边线作引线附着），
    extra["sheet_pos"] = 符号/框格放置点（与 SVG 预览一致的外法向偏移）。"""
    vmap = {v.type: v for v in plan.views}
    labels = {d.ref: d.extra["label"] for d in plan.dims if d.extra and "label" in d.extra}
    for d in plan.dims:
        if d.kind not in ("datum", "gtol", "roughness") or d.at is None or d.view not in vmap:
            continue
        v = vmap[d.view]
        if (d.kind == "datum" and d.view == "top" and (d.extra or {}).get("normal") == (0, -1)
                and p.base_type == "extrude" and p.profile.shape == "polygon"
                and any(tag["name"] == d.text and tag["target"] == "face:front" for tag in p.datums)):
            # Keep the datum leader outside the horizontal ordinate chain.
            chain = [o.extra["sheet_pos"][0] for o in plan.dims
                     if o.kind == "ordinate" and o.view == d.view and o.axis == "x" and (o.extra or {}).get("sheet_pos")]
            if chain and min(chain) - 6 < _uv_sheet(v, p.bbox, d.at)[0] < max(chain) + 6:
                # A notched outline can have several disjoint collinear edges.
                # Do not move a datum across a gap to a different support.
                outline = p.profile.outline
                ends = [max(a[0], b[0]) for a, b in zip(outline, outline[1:] + outline[:1])
                        if abs(a[1] - d.at[1]) < 1e-6 and abs(b[1] - d.at[1]) < 1e-6
                        and min(a[0], b[0]) <= d.at[0] <= max(a[0], b[0])]
                for step in range(1, 20):
                    candidate = _face_anchor("front", [v], p.bbox, "datum", p, frac=step / 20)
                    if (candidate and len(ends) == 1 and candidate[1][0] < ends[0] - 1e-6
                            and _uv_sheet(v, p.bbox, candidate[1])[0] >= max(chain) + 6):
                        d.at = candidate[1]
                        break
        if (d.extra or {}).get("pocket_floor_point"):
            at = _uv_sheet(v, p.bbox, d.at)
            d.extra.update(sheet_at=at, sheet_pos=_pocket_ra_position(plan, v, d, at))
            continue
        if plan.layout == "shaft":
            cx, cy = v.origin_on_sheet
            L = p.bbox.zmax - p.bbox.zmin
            ax, ay = shaft_sx(v, L, d.at[0]), cy + d.at[1] * v.scale
        elif d.view in VIEW_AXES:
            ax, ay = _uv_sheet(v, p.bbox, d.at)
        else:
            continue
        nx, ny = (d.extra or {}).get("normal", (0, 1))
        if plan.layout == "shaft" and d.kind in ("gtol", "roughness") and (d.kind == "gtol" or (d.extra or {}).get("on_frame")):
            R = max(dd for _, dd in p.shaft_steps) / 2
            lay = shaft_gtol_layout(p, v.scale)
            gk = d.ref[5:] if d.kind == "gtol" else (d.extra or {}).get("on_frame")
            row = cy + R * v.scale + GTOL_ROW + GTOL_ROW_GAP * lay.get(gk, (0, 0))[1]  # 框格行（与 render_shaft 一致）
            if d.kind == "gtol" and (d.extra or {}).get("shoulder") is not None:
                g = shoulder_gtol_geom(p, d.extra["shoulder"], v.scale)
                xf = shaft_sx(v, L, g["z"])
                xl = shaft_sx(v, L, g["z_leader"])
                ym = cy + g["r_at"] * v.scale
                d.extra = {**d.extra, "sheet_at": (round(xf, 2), round(ym, 2)), "sheet_pos": (round(xl, 2), round(row, 2)),
                           "elbow": {"x_face": round(xf, 2), "y": round(ym, 2), "x_leader": round(xl, 2), "dir": g["from"]}}
            elif d.kind == "gtol":
                d.extra = {**(d.extra or {}), "sheet_at": (round(ax, 2), round(ay, 2)), "sheet_pos": (round(ax, 2), round(row, 2))}
                sh_ = getattr(lay.get(gk, (0.0, 0))[0], "sh", 0.0)
                if sh_ > 0:  # 排布选了框格朝左伸：_shaft_gtol_frame_dx 优先按这个平移量放
                    d.extra["lay_dx"] = round(sh_ * v.scale, 2)
            else:  # 标在框格上方：√ 尖端在框格顶边、距左端 2.5
                zl = lay.get(gk, (d.at[0], 0))[0]
                at = (round(shaft_sx(v, L, zl) - 3.5 + 2.5, 2), round(row + 6.0, 2))
                d.extra = {**(d.extra or {}), "sheet_at": at, "sheet_pos": at}
            continue
        reach = {"datum": (d.extra or {}).get("reach", 7.0) + 3.0, "gtol": 12.0 if plan.layout != "shaft" else 18.0, "roughness": 0.0 if (nx, ny) == (0, 1) else (d.extra or {}).get("reach") or ra_reach(nx, d.text)}[d.kind]
        pos = (ax + nx * reach, ay + ny * reach)
        if d.kind == "gtol" and (nx, ny) == (-1, 0) and d.ref.endswith("@face:left") and p.base_type == "extrude":
            from ..render_gdt import _widths

            # A horizontal leader meets the right edge of the frame, not its origin.
            pos = (ax - 10, ay)
            d.extra["frame_left"] = round(pos[0] - sum(_widths(d.extra["cells"])), 2)
        if d.kind == "gtol" and (d.extra or {}).get("attach") == "callout":
            hole = d.ref.split("@hole:")[-1]
            lb = labels.get(hole)
            if lb:  # 框格放在孔标注文字下方（顶边贴标注横线，左端对齐文字）
                pos = (min(lb["elbow"][0], lb["end"][0]), lb["elbow"][1] - 6.0)
                d.extra = {**(d.extra or {}), "callout_label": lb}
        d.extra = {**(d.extra or {}), "sheet_at": (round(ax, 2), round(ay, 2)), "sheet_pos": (round(pos[0], 2), round(pos[1], 2))}


def _pocket_ra_position(plan, view, dim, at):
    """Place a straight floor leader beside the section caption and inside the frame."""
    _, _, _, top = _view_box(view)
    width, height = plan.sheet_size
    x, y = view.origin_on_sheet[0], max(top + 9, at[1] + 14)
    caption = (x - 9, top + 8, x + 9, top + 16)
    obstacles = [caption, *(box for other in plan.views if other is not view and (box := _view_box(other)))]
    for other in plan.dims:
        extra = other.extra or {}
        if other is not dim and "pocket_floor_point" in extra and "sheet_pos" in extra:
            px, py = extra["sheet_pos"]
            obstacles.append((px - 8, py - 1, px + 11, py + 11))
    candidates = [(max(plan.frame_left_mm + 9, min(width - 17, at[0] + dx)), min(height - 17, y + dy))
                  for dy in (0, 4) for dx in (18, -18, 25, -25)]

    def score(pos):
        px, py = pos
        occupied = (px - 8, py - 1, px + 11, py + 11)
        collisions = sum(_box_hit(occupied, box) > 0 or _leader_enters_box(at, pos, box) for box in obstacles)
        return collisions, math.dist(at, pos)

    return tuple(round(value, 2) for value in min(candidates, key=score))
