"""轴类零件图出图规划。"""
from __future__ import annotations

import math
from datetime import date

from ..errors import CadError, SPEC_INVALID
from ..expr import evaluate
from ..ir.drawing import DrawingSpec, sheet_dimensions
from ..ir.resolve import ResolvedPart
from .base import Dim, DrawingPlan, ISO_FACTOR, MARGIN, _tbh, title_h, ViewPlan
from .geometry import text_width, view_overlaps
from .hubs import _flange_hole_dims, hub_keyway_dims
from .labels import precision_sheet
from .notes import _notes_and_title, tol_text
from .precision import _precision_dims
from .shaft_common import (
    BREAK_GAP, circlip_crowded, cross_hole_zone, detail_geom, _dia_text, GTOL_ROW_GAP, hub_keyway_symmetry_extra,
    ROMAN, shaft_breaks, _shaft_dia_label, shaft_open_step, shaft_sx, shaft_view_width, split_std_ref,)
from .shaft_frame_retries import _detail_plan, _shaft_gtol_frame_dx
from .shaft_leaders import _gear_flank_leader
from .shaft_placement import (
    _bore_spline_callout, _flank_ext_cands, _gear_flank_ext_sheet, gear_flank_ra_z, shaft_cut_z, shaft_dia_overflow,
    shaft_dia_z, shaft_gtol_crowded, shaft_gtol_layout, _shaft_has_table, shaft_short_seat_crowded,)
from .shaft_retries import _detail_label_retry, _shaft_label_retry
from .shaft_sheet import shaft_dim_sheet, _shaft_finish_dims
from .sheet_space import center_views, _gear_table_place, notes_x
from .views import _choose, GAP, PaperMM


def _plan_shaft_drawing(spec: DrawingSpec, p: ResolvedPart, today: date | None = None) -> DrawingPlan:
    """轴类零件图（见 _plan_shaft）。放大比例下主视图下方的尺寸带或断面图伸进标题栏上方的技术要求：降一档比例重排。"""
    def _plan_shaft_nf(*a_, **k_):  # 试排方案只做布局；用到压线压字检查或收尾里设的标记时才收尾（_shaft_finish）
        return _plan_shaft(*a_, finish=False, **k_)
    F = lambda pl: _shaft_finish(pl, p)  # noqa: E731
    plan = _plan_shaft_nf(spec, p, today)
    need = getattr(plan, "_lift_need", 0.0)
    if need > 0:  # 伸出轮廓的直径文字（偏差写全）上方没地方：视图整体下移再排（不压技术要求才用）
        extra, p2 = 0.0, None
        for _ in range(8):  # 下移后排布会变（尺寸行、标注跟着重排），缺口可能还剩一点：累加再试
            extra += need
            p2 = _plan_shaft_nf(spec, p, today, top_extra=extra)
            need = getattr(p2, "_lift_need", 0.0)
            if need <= 0 or _shaft_hits_notes(p2):
                break
        if not _shaft_hits_notes(p2) and getattr(p2, "_lift_need", 0.0) <= 0:
            plan = p2
        elif spec.sheet in (None, "auto") and plan.sheet == "A4":  # A4 竖放上下都没地方：换 A3 再排
            s3 = spec.model_copy(update={"sheet": "A3"})
            p3 = _plan_shaft_nf(s3, p, today)
            n3, ex3 = getattr(p3, "_lift_need", 0.0), 0.0
            for _ in range(8):  # 同上：缺口累加再试
                if n3 <= 0 or _shaft_hits_notes(p3):
                    break
                ex3 += n3
                p3 = _plan_shaft_nf(s3, p, today, top_extra=ex3)
                n3 = getattr(p3, "_lift_need", 0.0)
            if not _shaft_hits_notes(p3) and getattr(p3, "_lift_need", 0.0) <= 0:
                plan = p3
    for s_ in (2.0, 1.0):
        if plan.scale <= s_ or not _shaft_hits_notes(plan):
            break
        plan = _plan_shaft_nf(spec, p, today, max_scale=s_)
    if getattr(plan, "_lift_need", 0.0) > 0:  # 伸出的直径文字下移视图、换 A3 都抬不过上方尺寸行：降一档比例（不压技术要求才用）
        for s_ in (2.0, 1.0):
            if plan.scale <= s_:
                continue
            p9 = _plan_shaft_nf(spec, p, today, max_scale=s_)
            if getattr(p9, "_lift_need", 0.0) <= 0 and not _shaft_hits_notes(p9):
                plan = p9
                break
    if _shaft_hits_notes(plan) and any(v.type in ("section", "detail") for v in plan.views):
        # 大直径的断面图伸进技术要求：主视图下方尺寸带（两道约 31 mm）与断面行之间的留白收紧再排
        for g_ in (40.0, 37.0, 34.0, 31.0):
            p4 = _plan_shaft_nf(spec, p, today, max_scale=plan.scale, sec_gap=g_)
            low = min([(d.extra or {})["sheet_pos"][1] for d in p4.dims if d.view == "front" and d.kind == "linear"
                       and isinstance((d.extra or {}).get("sheet_pos"), (tuple, list))], default=1e9)
            # 断面标题在圆心上方 r + 12（字高 4），放大图标题在框顶 + 8.5（字高 3.5），同 render_shaft
            title_top = max(v.origin_on_sheet[1] + v.size_mm[1] / 2 + (16.5 if v.type == "section" else 12.5)
                            for v in p4.views if v.type in ("section", "detail"))
            if title_top > low - 1.5 or getattr(p4, "_lift_need", 0.0) > 0:
                break  # 再收紧断面标题就碰主视图下方尺寸
            if not _shaft_hits_notes(p4):
                plan = p4
                break
    if getattr(F(plan), "_xh_bad", False) and spec.sheet in (None, "auto") and plan.sheet == "A4":  # 引出标注无处可放
        p6 = F(_plan_shaft_nf(spec.model_copy(update={"sheet": "A3"}), p, today, max_scale=plan.scale))
        if not _shaft_hits_notes(p6) and getattr(p6, "_lift_need", 0.0) <= 0:
            if not getattr(p6, "_xh_bad", False):
                plan = p6
            else:  # A3 上同样有标注找不到理想位置（标记偏保守）：按出图检查，严格变好才换
                from ..render_svg import render

                def bad_(pl):
                    try:
                        _, o = render(pl, p)
                    except Exception:  # noqa: BLE001
                        return 10 ** 6
                    return len(o["crossings"]) + len(o["collisions"])
                b4 = bad_(plan)
                if b4 and bad_(p6) < b4:
                    plan = p6
    if getattr(F(plan), "_lab_bad", False) and any(v.type in ("section", "detail") for v in plan.views):
        # 引出标注（挡圈槽等长标注）上下都挤（轴下方紧挨着断面行）：断面行下移再排
        s7 = spec.model_copy(update={"sheet": plan.sheet})
        for g_ in (52.0, 60.0):
            p7 = F(_plan_shaft_nf(s7, p, today, max_scale=plan.scale, sec_gap=g_))
            if not getattr(p7, "_lab_bad", False) and not _shaft_hits_notes(p7) and getattr(p7, "_lift_need", 0.0) <= 0:
                plan = p7
                break
    nxt = {"A4": "A3", "A3": "A2"}
    if _shaft_hits_notes(plan) and spec.sheet in (None, "auto") and plan.sheet in nxt:  # 仍压技术要求：换大一号图纸
        s5 = spec.model_copy(update={"sheet": nxt[plan.sheet]})
        p5 = _plan_shaft_nf(s5, p, today, max_scale=plan.scale)
        n5, ex5 = getattr(p5, "_lift_need", 0.0), 0.0
        for _ in range(8):  # 伸出的直径文字上方仍差一点：视图下移累加再排（同 A3）
            if n5 <= 0 or _shaft_hits_notes(p5):
                break
            ex5 += n5
            p5 = _plan_shaft_nf(s5, p, today, max_scale=plan.scale, top_extra=ex5)
            n5 = getattr(p5, "_lift_need", 0.0)
        if not _shaft_hits_notes(p5) and getattr(p5, "_lift_need", 0.0) <= 0:
            plan = p5
    if spec.sheet in (None, "auto") and plan.sheet in nxt:
        # 断面图一行排不下（A4 竖放三个带对称度框格的断面：框格出图框、压邻图标注），或主视图上方标注挤满、
        # 引出标注无处可引（A4 竖放顶上没地方）：出图检查仍压，换大一号图纸（严格变好才换）
        from ..render_svg import render

        def bad(pl):
            try:
                _, o = render(pl, p)
            except Exception:  # noqa: BLE001
                return 10 ** 6
            return len(o["crossings"]) + len(o["collisions"]) + len(view_overlaps(pl))  # 含视图伸出图框
        b0 = bad(F(plan))
        if b0:
            s8 = spec.model_copy(update={"sheet": nxt[plan.sheet]})
            p8 = _plan_shaft_nf(s8, p, today, max_scale=plan.scale)
            n8, ex8 = getattr(p8, "_lift_need", 0.0), 0.0
            for _ in range(8):  # 伸出的直径文字上方仍差一点：视图下移累加再排（同上）
                if n8 <= 0 or _shaft_hits_notes(p8):
                    break
                ex8 += n8
                p8 = _plan_shaft_nf(s8, p, today, max_scale=plan.scale, top_extra=ex8)
                n8 = getattr(p8, "_lift_need", 0.0)
            if not _shaft_hits_notes(p8) and getattr(p8, "_lift_need", 0.0) <= 0 and bad(F(p8)) < b0:
                plan = p8
    return F(plan)


def _shaft_hits_notes(plan: "DrawingPlan") -> bool:
    """主视图尺寸（含总长）或其它视图的下沿低于技术要求块顶部、且横向与之重叠。"""
    nx = notes_x(plan)
    tw = max((text_width(n, 3.5) for n in plan.notes), default=0.0)
    top = 5 + _tbh(plan) + 14 + 5 * len(plan.notes)
    lows = []
    for d in plan.dims:
        sp = (d.extra or {}).get("sheet_pos")
        if d.view == "front" and d.kind == "linear" and isinstance(sp, (tuple, list)) and len(sp) == 2:
            fv = plan.views[0]
            lows.append((fv.origin_on_sheet[0] - fv.size_mm[0] / 2, fv.origin_on_sheet[0] + fv.size_mm[0] / 2, sp[1] - 1))
    for v in plan.views:
        lows.append((v.origin_on_sheet[0] - v.size_mm[0] / 2, v.origin_on_sheet[0] + v.size_mm[0] / 2,
                     v.origin_on_sheet[1] - v.size_mm[1] / 2 - 4))
    for d in plan.dims:  # 断面上的竖直尺寸（d−t）：小断面文字写不进尺寸线时整段写到下端外（连尺寸界线）
        ex = d.extra or {}
        pts = ex.get("sheet_pts")
        if d.view == "section" and ex.get("orient") == "v" and isinstance(pts, (list, tuple)) and len(pts) == 2:
            ya, yb = sorted(q[1] for q in pts)
            tw_ = text_width(d.text, 3.5)
            if tw_ > yb - ya - 2:
                x_ = ex.get("sheet_pos", pts[0])[0]
                lows.append((x_ - 6, x_ + 2, ya - tw_ - 3))
    W = plan.sheet_size[0]
    tb_x0, tb_top = W - 5 - 180, 5 + _tbh(plan) + 1  # 标题栏（右下角 180 × 56）：A4 竖放时横贯底部，技术要求旁的视图也可能伸进去
    return any(y < top and a < nx + tw and nx < b for a, b, y in lows) or \
        any(y < tb_top and a < W - 5 and tb_x0 < b for a, b, y in lows)


def _plan_shaft(spec: DrawingSpec, p: ResolvedPart, today: date | None = None,
                max_scale: float | None = None, top_extra: float = 0.0, sec_gap: float = 44.0,
                finish: bool = True, center: bool = True) -> DrawingPlan:
    """轴类按工程师习惯：主视图轴线水平、键槽朝前；每个键槽一个移出断面图（A-A、B-B…）放在主视图下方。
    尺寸：各轴段长度（链式）+ 总长、各段直径（带公差带）、键槽长度与定位、断面上的键宽和 d-t1、环槽标注、端部倒角。"""
    b = p.bbox
    Ltot = b.zmax - b.zmin
    D = b.xmax - b.xmin
    hidden_bore = (spec.sections == "none" and len(p.shaft_bores) == 1 and p.shaft_bores[0]["through"]
                   and not (p.shaft_bores[0].get("kw") or p.shaft_bores[0].get("spl") or p.flange_holes
                            or p.cross_holes))
    end_request = next((v for v in spec.views if v.type == "left"), None) if hidden_bore else None
    if any("bore_profile" in f for f in p.shaft_features):
        end_request = next((v for v in spec.views if v.type == "right"), None)
    iso_request = next((v for v in spec.views if v.type == "iso"), None) if hidden_bore else None
    kws = sorted((f for f in p.shaft_features if f["kind"] == "keyway"), key=lambda f: f["z0"])  # 断面字母从左到右
    diamonds = [f for f in p.shaft_features if f["kind"] == "opposed_flats" and "side" in f]
    kws = sorted(kws + diamonds, key=lambda f: f["z0"])  # 菱形销工作段同样用移出断面表达截面
    mag = {f["name"]: 2.0 if f["d"] < 20 else 1.0 for f in diamonds}  # 小菱形截面放大一倍
    sec_d = max((f["d"] * mag.get(f["name"], 1.0) for f in kws), default=0.0)
    brk = shaft_breaks(p) if spec.broken_view else []
    break_gap = BREAK_GAP
    if spec.broken_view and spec.shaft_break is not None:
        start, end, break_gap = spec.shaft_break.start_mm, spec.shaft_break.end_mm, spec.shaft_break.gap_mm
        if not (all(map(math.isfinite, (start, end, break_gap))) and end > start
                and any(a <= start < end <= b for a, b in brk)):
            raise CadError(SPEC_INVALID, "轴类断开区间必须在可断开的等截面轴段内")
        brk = [(start, end)]
    Lv = Ltot - sum(b_ - a_ for a_, b_ in brk) + len(brk) * break_gap  # 间隙按 1:1 估
    # 右端中心孔标注向右伸出（文字约 40 mm，图纸尺寸，按 1:1 预留）；左端用左侧留白
    ch_r = max([text_width(f"GB/T 4459.5-{h['code']}", 3.0) + 12 for h in p.center_holes if h["end"] == "end"]
               + [text_width(h["callout"], 3.0) + 12 for h in p.end_holes if h["side"] == "end"], default=0.0)
    # 左端中心孔/螺孔标注向左伸出（引线拐点离端面 5 mm、保留符号 4 mm）：文字终点离图框线（x = 5）不足 2 mm 时
    # 视图右移、列宽加上（默认左侧留白 MARGIN + GAP + 8 够写约 42 mm）
    ch_l = max([text_width(f"GB/T 4459.5-{h['code']}", 3.0) + (4.0 if h["keep"] in ("required", "forbidden") else 0.0) + 13
                for h in p.center_holes if h["end"] == "start"]
               + [text_width(h["callout"], 3.0) + 13 for h in p.end_holes if h["side"] == "start"], default=0.0)
    ex_l = max(0.0, ch_l - (MARGIN + GAP + 8))
    from .shaft_placement import _TAB_RESERVE
    has_tab = _shaft_has_table(p) and _TAB_RESERVE
    col_w = [Lv + max(92 if has_tab else 0, ch_r) + ex_l]  # 齿轮轴：右上角参数表宽 80 + 间隙（按 1:1 预留）
    hub_kws = [b for b in p.shaft_bores if b.get("kw") or b.get("spl")]
    if hub_kws or p.flange_holes:  # 内键槽/法兰均布孔：主视图右侧加左视图（第一角：从左端看的视图放在右边）
        col_w.append(D + 30 + (30 if p.flange_holes else 0))  # 均布孔/分布圆引线标注向右伸出
    elif end_request:
        col_w.append(D + 16)
    # 主视图上方：几何公差框格一行（轮廓上方 22–28 mm，比默认余量多约 3 mm）；
    # 同段还有粗糙度时可能标在框格上方（再高 ~12 mm，真出现时才整体下移，见下文）
    g_steps = {g["target"] for g in p.geotols if g["target"].startswith("step:")}
    extra_top = 3.0 if g_steps else 0.0
    dets = [f for f in p.shaft_features if f["kind"] == "groove" and f["type"] == "grinding"]  # 小结构 → 局部放大图
    row_h = [D + extra_top + (12.0 if g_steps & {r["target"] for r in p.roughness} else 0.0)] + \
        ([max(sec_d, 30.0 if dets else 0.0)] if kws else [PaperMM(30.0)] if dets else [])  # 放大图行：图纸约 30 mm
    min_feat = min((f["width"] for f in p.shaft_features if "width" in f), default=0.0)
    # 光阶梯轴的长度尺寸要选中轴肩短边。按半径差评估纸面长度，
    # 避免总长刚超过小件阈值就退到 1:1，短边与相邻轮廓无法区分。
    if not (p.shaft_features or p.shaft_bores or p.shaft_chamfer or p.shaft_end_tapers):
        min_feat = min((abs(a[1]-b_[1])/2 for a, b_ in zip(p.shaft_steps, p.shaft_steps[1:])
                        if a[1] != b_[1]), default=min_feat)
    tight = any(f.get("offset", 0) > 0 and f["offset"] < text_width(f"{f['offset']:g}", 3.5) + 1.5
                for f in p.shaft_features if f["kind"] == "groove")
    prefer_five = False
    if len(p.shaft_steps) == 2 and not (p.shaft_features or p.shaft_bores or p.shaft_chamfer or p.shaft_end_tapers):
        # 轴肩够选边也可能放不下带小数的段长文字，给两端界线留出间隙。
        tight = any(length < text_width(f"{length:g}", 3.5) + 1.5 for length, _ in p.shaft_steps)
        # 小径在 2:1 下仍须容纳直径符号、两位小数和两端箭头，避免轮廓穿字。
        prefer_five = tight and any(2*d < text_width(f"Ø{d:.2f}", 3.5) + 5 for _, d in p.shaft_steps)
    tight = tight or shaft_gtol_crowded(p, 1.0)  # 框格在 1:1 下排不开（短轴段上多个框格）：同样先试 2:1
    tight = tight or shaft_short_seat_crowded(p, 1.0)  # 短轴承位上框格引线 + 伸出的直径文字挤不开
    sheet, scale = _choose(b, col_w, row_h, spec.sheet, min_feat, "part", max_scale=max_scale,
                           enlarge=tight and (spec.sheet in (None, "auto", "A4", "A3")),
                           prefer_five=prefer_five,
                           orientation=spec.orientation, requested_scale=spec.scale)
    if len(row_h) == 1 and any(circlip_crowded(f, scale) for f in p.shaft_features):
        row_h = row_h + [PaperMM(30.0)]  # 要加挡圈槽局部放大图：主视图下方加一行再选图幅/比例
        sheet, scale = _choose(b, col_w, row_h, spec.sheet, min_feat, "part", max_scale=max_scale,
                               enlarge=tight and (spec.sheet in (None, "auto", "A4", "A3")),
                               orientation=spec.orientation, requested_scale=spec.scale)
    if len(row_h) > 1 or kws:  # 主视图挤不下的挡圈槽 → 局部放大图（槽宽、槽深、定位尺寸注在放大图内）
        dets = dets + [f for f in p.shaft_features if circlip_crowded(f, scale)]
    # 直径带极限偏差的文字一律写全（车间按数值加工检验，不让人查表）：放不进该段时伸出轮廓，不改为只注公差带代号
    p._dia_code_only = set()
    W, H = sheet_dimensions(sheet, spec.orientation)
    x0 = MARGIN + GAP + 8 + ex_l
    cy_main = H - MARGIN - GAP / 2 - D * scale / 2 - 8 - extra_top
    front = ViewPlan("front", scale, (Ltot * scale, D * scale), (0.0, cy_main), breaks=brk, break_gap_mm=break_gap)
    wv = shaft_view_width(front, Ltot)
    front.size_mm = (wv, D * scale)
    # A short plain sleeve has no row of auxiliary views. Center the section
    # in the drawing field left of the 180 mm notes and title column.
    if (W >= 400 and Ltot < D and len(p.shaft_steps) == len(p.shaft_bores) == 1
            and p.shaft_bores[0]["through"] and not hidden_bore and not brk
            and not (p.shaft_features or p.flange_holes or p.cross_holes or p.center_holes
                     or p.end_holes or p.datums or p.geotols or hub_kws or end_request or iso_request
                     or p.shaft_bores[0].get("kw") or p.shaft_bores[0].get("spl"))):
        left = max(25., spec.part_left_reserve_mm)
        centered = (left + W - 5 - 180 - wv) / 2
        if centered >= left + 25:
            x0 = max(x0, centered)
    front.origin_on_sheet = (x0 + wv / 2, cy_main)
    views = [front]
    if hub_kws or p.flange_holes:
        views.append(ViewPlan("left", scale, (D * scale, D * scale), (x0 + wv + GAP + 4 + D * scale / 2, cy_main)))
    elif end_request:
        end_scale = scale if end_request.scale == "sheet" else evaluate(end_request.scale, {})
        if end_scale <= 0:
            raise CadError(SPEC_INVALID, "左视图比例必须大于零")
        if not math.isclose(end_scale, scale, rel_tol=1e-6):
            raise CadError(SPEC_INVALID, "主视图和端视图的比例必须相同",
                           hint="views 里不要单独写 scale，要换比例请改图纸的 scale；看不清的局部用局部放大图")
        end_size = D * end_scale
        end_x = min(W - MARGIN - end_size / 2, x0 + wv + GAP + 12 + end_size / 2)
        if (spec.projection == "third_angle") != (end_request.type == "right"):
            end_x = x0 + end_size / 2
            front.origin_on_sheet = (x0 + end_size + GAP + 12 + wv / 2, cy_main)
        views.append(ViewPlan(end_request.type, end_scale, (end_size, end_size), (end_x, cy_main)))
    if iso_request:
        iso_scale = scale * ISO_FACTOR if iso_request.scale == "sheet" else evaluate(iso_request.scale, {})
        if iso_scale <= 0:
            raise CadError(SPEC_INVALID, "轴测图比例必须大于零")
        # Shaft axis follows a 30-degree isometric slope, foreshortened by sqrt(2/3).
        iw = (Ltot / math.sqrt(2) + D) * iso_scale
        ih = (Ltot / math.sqrt(6) + D) * iso_scale
        views.append(ViewPlan("iso", iso_scale / ISO_FACTOR, (iw, ih),
                              (W - MARGIN - 8 - iw / 2, 57 + ih / 2)))
    dgeo = [detail_geom(f, scale) for f in dets]
    row_half = max([sec_d * scale / 2] + [ds_ * rm_ for ds_, rm_ in dgeo])
    cy_sec = cy_main - D * scale / 2 - sec_gap - row_half - 6
    # 剖切字母不得与基准字母重复（GB/T 4458.6），并跳过 I、O
    used = {d["name"] for d in p.datums} | {"I", "O"}
    letters = [c for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if c not in used]
    for i, f in enumerate(kws):
        label = f"{letters[i]}-{letters[i]}"
        zc = shaft_cut_z(p, f, scale) if f["kind"] == "keyway" else (f["z0"] + f["z1"]) / 2
        sc_ = scale * mag.get(f["name"], 1.0)
        views.append(ViewPlan("section", sc_, (f["d"] * sc_, f["d"] * sc_), (shaft_sx(front, Ltot, zc), cy_sec),
                              label=label, target=f["name"], cut_z=round(zc, 4)))
    # 相邻键槽近、断面图互相重叠：从左到右推开（中心距 ≥ 两半宽 + 16 mm 尺寸带），整串以原位置均值为中心
    secs0 = sorted((v for v in views if v.type == "section"), key=lambda v: v.origin_on_sheet[0])
    from ..render_gdt import _widths
    from ..standards import tol_text as _tt

    def _kw(v):
        return next(f for f in kws if f["name"] == v.target)

    def w_over(v):  # 槽宽数字写不进两界线之间时写在右界线外：伸出断面右缘多少（图纸 mm）
        f = _kw(v)
        tw_ = text_width(_tt(f["width"], "N9") if spec.fit_deviations else f"{f['width']:g}N9", 3.5)
        if tw_ <= f["width"] * scale - 1:
            return 0.0
        return max(0.0, f["width"] / 2 * scale + 1.5 + tw_ - f["d"] / 2 * scale)

    def frame_left(v):  # 键槽对称度框格在断面左侧（_shaft_section_dim_sheet）：伸出断面左缘多少
        g = next((g for g in p.geotols if g["target"] == f"keyway:{v.target}"), None)
        return 0.0 if g is None else 3.0 + sum(_widths([g["symbol"], g["zone"], *g["datums"]]))

    def left_room(v):  # 最左断面左缘到图纸左边的最小距离：尺寸带 12 mm，或左侧对称度框格伸出量 + 2 mm
        return MARGIN + max(12.0, frame_left(v) + 2.0)

    def t_band_hits(a, b):  # a 右侧的槽深尺寸（竖直尺寸线 + 两端水平界线，y 从外圆底到槽底）与 b 左侧对称度框格行（外圆顶 + 2..8）上下重叠
        fa, fb = _kw(a), _kw(b)
        return frame_left(b) > 0 and fb["d"] / 2 * scale + 2.0 < (fa["d"] / 2 - fa["depth"]) * scale + 1.5

    def sec_need(a, b):  # 左断面 a、右断面 b 的最小中心距：两半宽 + max(16 mm 尺寸带, a 槽宽文字伸出 + b 框格伸出 + 3)；
        # a 的槽深尺寸带（右缘外约 12 mm，含竖写数字）与 b 的框格同高时，框格整个让到尺寸带外
        return (a.size_mm[0] + b.size_mm[0]) / 2 + max(16.0, w_over(a) + frame_left(b) + 3.0,
                                                        (12.0 + frame_left(b) + 1.0) if t_band_hits(a, b) else 0.0)
    if len(secs0) > 1:
        xs0 = [v.origin_on_sheet[0] for v in secs0]
        ps = [xs0[0]]
        for k in range(1, len(secs0)):
            need = sec_need(secs0[k - 1], secs0[k])
            ps.append(max(xs0[k], ps[-1] + need))
        sh_ = sum(ps) / len(ps) - sum(xs0) / len(xs0)
        sh_ = min(sh_, ps[0] - secs0[0].size_mm[0] / 2 - left_room(secs0[0]))  # 左端不出图框（留尺寸带/对称度框格）
        for v, x_ in zip(secs0, ps):
            v.origin_on_sheet = (round(x_ - max(sh_, 0.0), 2), v.origin_on_sheet[1])
    if secs0:  # 最右断面 + 右侧深度尺寸带（16 mm）出图框：整串左移（左端不出框），深度尺寸仍注在右侧不与邻图相压
        r_over = secs0[-1].origin_on_sheet[0] + secs0[-1].size_mm[0] / 2 + 16 - (W - MARGIN - 2)
        l_room = secs0[0].origin_on_sheet[0] - secs0[0].size_mm[0] / 2 - left_room(secs0[0])
        mv_ = min(r_over, l_room) if r_over > 0 else 0.0
        if mv_ > 0:
            for v in secs0:
                v.origin_on_sheet = (round(v.origin_on_sheet[0] - mv_, 2), v.origin_on_sheet[1])
        elif l_room < 0:  # 最左断面在键槽正下方就已伸出左图框（左侧对称度框格）：往右推，右边的断面保持最小中心距
            xs1 = [secs0[0].origin_on_sheet[0] - l_room]
            for a_, b_ in zip(secs0, secs0[1:]):
                xs1.append(max(b_.origin_on_sheet[0], xs1[-1] + sec_need(a_, b_)))
            if xs1[-1] + secs0[-1].size_mm[0] / 2 + 16 <= W - MARGIN - 2:  # 右端（连深度尺寸带）仍在图框内才推
                for v, x_ in zip(secs0, xs1):
                    v.origin_on_sheet = (round(x_, 2), v.origin_on_sheet[1])
    # 断面图伸进右侧技术要求/标题栏一列且低于该栏顶部：左移让开（移出剖切位置的断面图带 X-X 标注，GB/T 17452 允许）
    n_notes_ = len(_notes_and_title(spec, p, sheet, scale, today)[0])
    col_x_, col_top_ = W - 5 - 180, 5 + title_h(W, len(spec.revisions)) + 14 + 5 * n_notes_ + 6 + 16
    secs_ = sorted((v for v in views if v.type == "section"), key=lambda v: -v.origin_on_sheet[0])
    for v in secs_:
        cx_, cy_ = v.origin_on_sheet
        w_, h_ = v.size_mm
        if cx_ + w_ / 2 + 16 <= col_x_ or cy_ - h_ / 2 - 10 >= col_top_ + 4:
            continue
        x_new = col_x_ - 16 - w_ / 2
        secs_lr = sorted((o for o in views if o.type == "section"), key=lambda o: o.origin_on_sheet[0])

        def spaced(xs):  # 按 x 排序后相邻断面中心距都满足 sec_need
            od = sorted(secs_lr, key=lambda o: xs[id(o)])
            return all(xs[id(b)] - xs[id(a)] >= sec_need(a, b) - 1e-6 for a, b in zip(od, od[1:]))
        xs_ = {id(o): o.origin_on_sheet[0] for o in secs_lr}
        xs_[id(v)] = x_new
        if x_new - w_ / 2 > MARGIN + 4 and spaced(xs_):
            v.origin_on_sheet = (round(x_new, 2), cy_)
            continue
        dl_ = cx_ - x_new  # 单独左移会挤到左边的断面：它左边的断面一起左移（左端不出图框、留尺寸带）
        xs_ = {id(o): o.origin_on_sheet[0] - (dl_ if o.origin_on_sheet[0] <= cx_ else 0.0) for o in secs_lr}
        lm_ = min(xs_[id(o)] - o.size_mm[0] / 2 - frame_left(o) for o in secs_lr)
        if lm_ > MARGIN + 4 and spaced(xs_):
            for o in secs_lr:
                o.origin_on_sheet = (round(xs_[id(o)], 2), o.origin_on_sheet[1])
    # 键槽对称度框格在断面左侧、外圆顶之上（_shaft_section_dim_sheet）：框格右端最多移到槽左壁 − 5 mm，
    # 最左断面贴着图框左边时框格仍会出框 → 整串断面右移（间距不变），使其中心 ≥ 图框线 + 2 + 框格宽 + 5 + 半槽宽；
    # 右端出图框、或伸进右侧技术要求/标题栏一列且低于该栏顶部时不移
    from ..render_gdt import _widths as _wd_
    secs_l = sorted((v for v in views if v.type == "section"), key=lambda v: v.origin_on_sheet[0])
    if secs_l:
        v0 = secs_l[0]
        f_ = next((k for k in kws if k["name"] == v0.target), None)
        g_ = next((g for g in p.geotols if f_ is not None and g["target"] == f"keyway:{f_['name']}"), None)
        if g_ is not None:
            x_min = MARGIN + 2 + sum(_wd_([g_["symbol"], g_["zone"], *g_["datums"]])) + 5 + f_["width"] / 2 * scale
            dlt = x_min - v0.origin_on_sheet[0]
            if dlt > 0 and all(v.origin_on_sheet[0] + dlt + v.size_mm[0] / 2 + 16 <= W - MARGIN - 2
                               and (v.origin_on_sheet[0] + dlt + v.size_mm[0] / 2 + 16 <= col_x_
                                    or v.origin_on_sheet[1] - v.size_mm[1] / 2 - 10 >= col_top_ + 4) for v in secs_l):
                for v in secs_l:
                    v.origin_on_sheet = (round(v.origin_on_sheet[0] + dlt, 2), v.origin_on_sheet[1])
            elif dlt > 0:  # 整串右移出框/进技术要求一列：最左断面右移，后面的按需要的间距依次推（富余的不动）；
                # 技术要求一列按实际文字顶（“其余”Ra 在最右侧另一行，不在这一带）判断
                ps_ = [x_min]
                for a_, b_ in zip(secs_l, secs_l[1:]):
                    ps_.append(max(b_.origin_on_sheet[0], ps_[-1] + sec_need(a_, b_)))
                if all(x_ + v.size_mm[0] / 2 + 16 <= W - MARGIN - 2
                       and (x_ + v.size_mm[0] / 2 + 16 <= col_x_
                            or v.origin_on_sheet[1] - v.size_mm[1] / 2 - 4 >= col_top_ - 16 + 2
                            and x_ + v.size_mm[0] / 2 + 16 <= W - 60)
                       for v, x_ in zip(secs_l, ps_)):
                    for v, x_ in zip(secs_l, ps_):
                        v.origin_on_sheet = (round(x_, 2), v.origin_on_sheet[1])
    # 局部放大图（GB/T 4458.1）：放在被放大部位下方的一行，避开断面图；罗马数字从左到右
    taken = [(v.origin_on_sheet[0] - v.size_mm[0] / 2 - (frame_left(v) if v.type == "section" else 0.0),  # 断面左侧对称度框格
              v.origin_on_sheet[0] + v.size_mm[0] / 2) for v in views[1:]]
    for k, (f, (ds_, rm_)) in enumerate(sorted(zip(dets, dgeo), key=lambda t: t[0]["z0"])):
        zc = (f["z0"] + f["z1"]) / 2
        x0_ = shaft_sx(front, Ltot, zc)

        def place_(w, use_col=True):
            # 放大图（波浪线边界到圆心下 w/2）低于右侧栏（标题栏、技术要求）顶部：该栏也算占用，同断面图
            low_ = use_col and cy_sec - w / 2 - 2 < col_top_ + 4
            tk_ = taken + ([(col_x_ - 4, W)] if low_ else [])

            def slide(sg):  # 向右（sg=1）或向左（−1）让开已放的断面/放大图
                x_ = x0_
                for _ in range(len(tk_) + 1):
                    hit = [(a_, b_) for a_, b_ in tk_ if x_ - w / 2 - GAP / 2 < b_ and x_ + w / 2 + GAP / 2 > a_]
                    if not hit:
                        break
                    x_ = (max(b_ for _, b_ in hit) + GAP / 2 + w / 2 + 1) if sg > 0 \
                        else (min(a_ for a_, _ in hit) - GAP / 2 - w / 2 - 1)
                return x_
            # 右移出图框（含上方标号/比例、右侧 12 mm 尺寸带）则改向左；两边都不行取出界少的
            opts = [slide(1), slide(-1)]
            xc_ = min(max(x0_, MARGIN + 12 + w / 2), W - MARGIN - 12 - w / 2)  # 部位贴近图框：夹回框内
            if not any(xc_ - w / 2 - GAP / 2 < b_ and xc_ + w / 2 + GAP / 2 > a_ for a_, b_ in tk_):
                opts.append(xc_)
            over = lambda x_: max(0.0, x_ + w / 2 + 12 - (W - MARGIN), (MARGIN + 12) - (x_ - w / 2),  # noqa: E731
                                  x_ + w / 2 - (col_x_ - 4) if low_ else 0.0)
            x_ = min(opts, key=lambda x_: (over(x_) > 0, over(x_), abs(x_ - x0_)))
            return x_, over(x_)
        def vov_(w_):  # 放大图（含波浪边界的起伏）伸出下图框：断面行中心 − w/2 低于 MARGIN
            return max(0.0, MARGIN - (cy_sec - w_ / 2))
        x, ov_ = place_(2 * rm_ * ds_)
        vv_ = vov_(2 * rm_ * ds_)
        for ds2 in (5.0, 4.0, 2.5, 2.0):  # 放不下：放大图比例逐档降低（GB/T 14690 优选放大比例）
            if (ov_ <= 0 and vv_ <= 0) or ds2 >= ds_:
                continue
            x2, ov2 = place_(2 * rm_ * ds2)
            vv2 = vov_(2 * rm_ * ds2)
            if (ov2 > 0, ov2 + vv2) < (ov_ > 0, ov_ + vv_):
                ds_, x, ov_, vv_ = ds2, x2, ov2, vv2
        w = 2 * rm_ * ds_
        y_det = cy_sec + vv_  # 降到最小比例仍伸出下图框：整体上抬
        if ov_ > 0 and cy_sec - w / 2 - 2 < col_top_ + 4:  # 旁边让不开右侧栏（A4 竖放栏几乎占满宽度）
            fx_, fy_ = front.origin_on_sheet
            xr_ = fx_ + front.size_mm[0] / 2 + 20 + w / 2  # 先放主视图右侧（主视图高度，尺寸带外）
            if xr_ + w / 2 + 12 <= W - MARGIN and not any(xr_ - w / 2 - GAP / 2 < b_ and xr_ + w / 2 + GAP / 2 > a_
                                                          for a_, b_ in taken):
                x, y_det = xr_, fy_
            else:  # 再不行原位抬到栏顶之上
                x2, ov2 = place_(w, use_col=False)
                if ov2 <= 0:
                    # 上限：图名（罗马数字 + 比例，约 11 mm）在主视图下方总长尺寸行（轮廓下沿 − 26）之下 3 mm
                    y_cap = fy_ - max(dd for _, dd in p.shaft_steps) / 2 * front.scale - 26 - 3 - 11 - w / 2
                    x, y_det = x2, max(cy_sec, min(col_top_ + 6 + w / 2, y_cap))
        taken.append((x - w / 2, x + w / 2))
        views.append(ViewPlan("detail", ds_, (w, w), (x, y_det), label=ROMAN[k], target=f["name"],
                              detail={"zc": zc, "yc": f["d"] / 2, "rm": rm_}))
    dims: list[Dim] = []
    if spec.dimensions != "none":
        z = 0.0
        open_i = shaft_open_step(p)
        for i, (L, d) in enumerate(p.shaft_steps):
            tol = p.shaft_tolerances[i] if p.shaft_tolerances else None
            th = next((f for f in p.shaft_features if f["kind"] in ("thread", "spline") and f["step"] == i), None)
            gr = next((f for f in p.shaft_features if f["kind"] == "gear" and f["step"] == i), None)
            if gr is not None:  # 齿轮段：直径 = 齿顶圆，按齿顶圆公差带注偏差
                tol = p.gear["tip_tolerance"]
            # 螺纹段：螺纹代号注在大径上替代 Φ（GB/T 4459.1）
            show_deviations = spec.fit_deviations and i not in getattr(p, "_dia_code_only", ())
            deviations = p.shaft_diameter_deviations.get(i)
            metadata = {"fit": {"code": tol, "show_deviations": show_deviations}} if tol and not th else {}
            if deviations is not None:
                metadata["shaft_diameter_deviations"] = deviations
            dims.append(Dim("front", "diameter", None, d, _shaft_dia_label(p, i, show_deviations),
                            f"step{i}_dia", (z + L / 2, d), metadata or None))
            if len(p.shaft_steps) > 1:  # 各段长 + 总长会成封闭尺寸链：开口环注成参考尺寸（加括号，GB/T 4458.4）
                ref_ = i == open_i
                dims.append(Dim("front", "linear", "z", L, f"({L:g})" if ref_ else f"{L:g}", f"step{i}_len", (z, z + L),
                                {"reference": True} if ref_ else None))
            z += L
        dims.append(Dim("front", "linear", "z", Ltot, f"{Ltot:g}", "overall_z", (0.0, Ltot)))
        for k, b in enumerate(p.shaft_bores):  # 内孔：直径（带公差带与偏差）；盲孔注孔深（从孔口端面起）
            if not (b.get("kw") or b.get("spl")):  # 带键槽/内花键的孔：剖切面过键槽、主视图无上孔壁 → 直径改在左视图引线标注（见下）
                dims.append(Dim("front", "diameter", None, b["d"], _dia_text(b["d"], b["tol"], spec.fit_deviations),
                                f"bore{k}_dia", ((b["z0"] + b["z1"]) / 2, b["d"]),
                                {"fit": {"code": b["tol"], "show_deviations": spec.fit_deviations}} if b["tol"] else None))
            if not b["through"]:
                opening = b["z0"] if b["side"] == "start" else b["z1"]
                dims.append(Dim("front", "linear", "z", b["z1"] - b["z0"], f"{b['z1'] - b['z0']:g}", f"{b['name']}_depth",
                                (b["z0"], b["z1"]), {"bore_rims": [b["z0"], b["z1"], b["d"] / 2, opening]}))
        if p.shaft_chamfer:
            dims.append(Dim("front", "callout", None, p.shaft_chamfer, f"2×C{p.shaft_chamfer:g}", "chamfer",
                            (p.shaft_chamfer / 2, (p.shaft_steps[0][1] - p.shaft_chamfer) / 2)))
        for h in p.end_holes:  # 轴端螺孔：GB/T 4459.1 简化标注（螺纹代号↓螺纹深 孔↓底孔深），从端面轴线处引出
            dims.append(Dim("front", "callout", None, h["d"], h["callout"], f"eh:{h['side']}",
                            (0.0 if h["side"] == "start" else Ltot, 0.0)))
        for h in p.cross_holes:  # 径向横孔：主视图上是圆，引线标注 + 孔心到轴段起点的定位尺寸
            text = h["callout"]
            if not h["thread"]:
                text = _dia_text(h["d"], h["tol"] or None, spec.fit_deviations) + text[len(f"Φ{h['d']:g}{h['tol']}"):]
            dims.append(Dim("front", "callout", None, h["d"], text, f"xh:{h['name']}", (h["z"], 0.0)))
            if h["at_assembly"]:  # 配作孔：位置由装配确定，零件图不注定位尺寸
                continue
            sz0 = p.step_z(h["step"])[0]
            if h["step"] == len(p.shaft_steps) - 1 and len(p.shaft_steps) > 1:  # 轴端段：从轴端面定位
                dims.append(Dim("front", "linear", "z", Ltot - h["z"], f"{Ltot - h['z']:g}", f"{h['name']}_pos", (h["z"], Ltot)))
            else:
                dims.append(Dim("front", "linear", "z", h["z"] - sz0, f"{h['z'] - sz0:g}", f"{h['name']}_pos", (sz0, h["z"])))
        for h in p.center_holes:  # 中心孔：GB/T 4459.5 简化标注，从端面轴线处引出
            dims.append(Dim("front", "callout", None, h["d"], f"GB/T 4459.5-{h['code']}", f"ch:{h['end']}",
                            (0.0 if h["end"] == "start" else Ltot, 0.0), {"keep": h["keep"]}))
        for f in p.shaft_features:
            if f["kind"] == "opposed_flats" and "side" in f:  # 菱形截面尺寸注在断面图：刃带弦宽、侧尖宽、圆弧直径、斜削面夹角
                tag, at = f["name"], (f["d"], f["across"])
                dims += [Dim("section", "linear", "x", f["across"], f"{f['across']:g}", f"{tag}_b", at),
                         Dim("section", "linear", "x", f["side"], f"{f['side']:g}", f"{tag}_B", at),
                         Dim("section", "linear", "y", f["d"], next(
                             (d.text for d in dims if d.ref == f"step{f['step']}_dia"), f"Φ{f['d']:g}"), f"{tag}_d", at),
                         Dim("section", "angle", None, f["angle"], f"{f['angle']:g}°", f"{tag}_a", at)]
                continue
            if f["kind"] == "opposed_flats":
                continue  # Size and location are carried by the generated machining note.
            sz0 = p.step_z(f["step"])[0]
            if f["kind"] == "gear":  # 齿面粗糙度注在分度线延长线上（齿段外，见 gear_flank_ra_z）
                ra = p.gear["flank_ra"]
                zt, zend = gear_flank_ra_z(p, f, f"Ra {ra:g}", scale)
                forced = abs(zend - zt) > 1e-9 and not _flank_ext_cands(p, f, f"Ra {ra:g}", scale)  # 两侧都被挡、硬放右侧
                dims.append(Dim("front", "roughness", None, ra, f"Ra {ra:g}", f"ra:flank:{f['name']}",
                                (zt, f["pd"] / 2), {"normal": (0, 1), **({"ext_z": zend} if abs(zend - zt) > 1e-9 else {}),
                                                    **({"forced": True} if forced else {})}))
                continue
            if f["kind"] in ("thread", "spline"):  # 未满整段：注螺纹长度 / 花键工作长度（自轴段端面起）
                if not f["full"]:
                    dims.append(Dim("front", "linear", "z", f["length"], f"{f['length']:g}", f"{f['name']}_len",
                                    (f["z0"], f["z1"])))
                continue
            if f["kind"] == "keyway":
                dims.append(Dim("front", "linear", "z", f["length"], f"{f['length']:g}", f"{f['name']}_len",
                                (f["z0"], f["z1"])))
                if f["step"] == len(p.shaft_steps) - 1 and len(p.shaft_steps) > 1:
                    # 轴端键槽从轴端面定位（工艺基准在端面；尺寸界线也远离相邻轴段上的符号）
                    if Ltot - f["z1"] > 1e-6:
                        dims.append(Dim("front", "linear", "z", Ltot - f["z1"], f"{Ltot - f['z1']:g}", f"{f['name']}_pos",
                                        (f["z1"], Ltot)))
                elif abs(f["z0"] - sz0) > 1e-6:
                    dims.append(Dim("front", "linear", "z", f["z0"] - sz0, f"{f['z0'] - sz0:g}", f"{f['name']}_pos",
                                    (sz0, f["z0"])))
                dims.append(Dim("section", "linear", "y", f["width"], (tol_text(f["width"], "N9") if spec.fit_deviations else f"{f['width']:g}N9"), f"{f['name']}_w",
                                (f["d"], f["width"])))
                # 槽深 d − t1：GB/T 1095 轴槽深 t1 偏差同轮毂槽 t2（b ≤ 6 为 +0.1，否则 +0.2），d − t1 取 0/−（用户确认）
                from ..gear_drawing import hub_t2_tol
                dt_ = f"{f['d'] - f['depth']:g}"
                if spec.fit_deviations:
                    dt_ += f"(0/-{hub_t2_tol(f['width']):g})"
                dims.append(Dim("section", "linear", "x", f["d"] - f["depth"], dt_,
                                f"{f['name']}_t", (f["d"], f["depth"])))
            else:
                if f in dets and f["type"] == "circlip":  # 挡圈槽：主视图只留标准号引出，尺寸见局部放大图
                    main_, sub_ = split_std_ref(f["callout"])
                    dims.append(Dim("front", "callout", None, None, main_, f["name"],
                                    ((f["z0"] + f["z1"]) / 2, f["d"] / 2), {"sub": sub_} if sub_ else None))
                    continue
                if f in dets:  # 越程槽：形状与尺寸见局部放大图；紧靠轴肩时位置不必再注
                    sz1 = p.step_z(f["step"])[1]
                    if f["z0"] - sz0 > 1e-6 and sz1 - f["z1"] > 1e-6:
                        dims.append(Dim("front", "linear", "z", f["z0"] - sz0, f"{f['z0'] - sz0:g}", f"{f['name']}_pos",
                                        (sz0, f["z0"])))
                    continue
                main_, sub_ = split_std_ref(f["callout"])  # 标准号写在折线下方第二行（用户确认）
                dims.append(Dim("front", "callout", None, None, main_, f["name"], ((f["z0"] + f["z1"]) / 2, f["d"] / 2),
                                {"sub": sub_} if sub_ else None))
                if f["z0"] - sz0 > 1e-6:
                    dims.append(Dim("front", "linear", "z", f["z0"] - sz0, f"{f['z0'] - sz0:g}", f"{f['name']}_pos",
                                    (sz0, f["z0"])))
    top = [d for d in dims if d.view == "front" and d.kind == "linear" and d.axis == "z"
           and not d.ref.startswith(("step", "overall"))]
    def _ovl(a_, b_):
        return min(a_.at) < max(b_.at) - 1e-6 and min(b_.at) < max(a_.at) - 1e-6
    for d in top:  # 横孔定位/孔深尺寸与上方其它尺寸重叠：放到轮廓与尺寸行之间的低一道；低一道也重叠时再低一道（不共线）
        if d.ref.startswith(("XH", "BORE")) and any(o is not d and _ovl(d, o) and not (o.extra or {}).get("track") for o in top):
            tr_ = 1
            while tr_ < 2 and any(o is not d and _ovl(d, o) and (o.extra or {}).get("track") == tr_ for o in top):
                tr_ += 1
            d.extra = {**(d.extra or {}), "track": tr_}

    def _tspan(o):  # 同一行尺寸数字的轴向占位（模型 z）：放得下居中，放不下按整段
        a_, b_ = sorted(o.at)
        tw_ = text_width(o.text, 3.5) / scale
        return ((a_ + b_) / 2 - tw_ / 2, (a_ + b_) / 2 + tw_ / 2) if tw_ <= b_ - a_ - 1 / scale else (a_, b_)
    for d in top:  # 很短的定位尺寸：数字须移到界线外，而左右两侧都被同行数字占着 → 放到低一道
        a, b = sorted(d.at)
        tw = text_width(d.text, 3.5) / scale
        if (d.extra or {}).get("track") or tw <= b - a - 1 / scale:
            continue
        row = [_tspan(o) for o in top if o is not d and not (o.extra or {}).get("track")]
        row += [(z_ - 0.3 / scale, z_ + 0.3 / scale) for o in top if o is not d and not (o.extra or {}).get("track")
                for z_ in o.at]  # 尺寸界线
        row += [(shaft_dia_z(p, j_, scale) - 4.5 / scale, shaft_dia_z(p, j_, scale) + 4.5 / scale)
                for j_ in range(len(p.shaft_steps))
                if shaft_dia_overflow(p, j_, scale, _shaft_dia_label(p, j_)) == "up"]  # 向上伸出的直径线
        hit_r = any(lo < b + (1.5 + tw + 1) / scale and hi > b + 0.5 / scale for lo, hi in row)
        hit_l = any(lo < a - 0.5 / scale and hi > a - (1.5 + tw + 1) / scale for lo, hi in row)
        low = [o for o in top if (o.extra or {}).get("track") == 1]
        if hit_r and hit_l and not any(min(o.at) < b + (2 + tw) / scale and a - (2 + tw) / scale < max(o.at) for o in low):
            d.extra = {**(d.extra or {}), "track": 1}
    if spec.dimensions != "none":
        dims += _precision_dims(p, views, {"front"}, True)
        nrow = max((r for _, r in shaft_gtol_layout(p, scale).values()), default=0)
        if nrow:  # 框格排到第二/三行：视图整体下移让出上方空间
            for v in views:
                v.origin_on_sheet = (v.origin_on_sheet[0], v.origin_on_sheet[1] - GTOL_ROW_GAP * nrow)
        if top_extra:  # 伸出轮廓的长直径文字须越过上方尺寸行：视图整体下移
            for v in views:
                v.origin_on_sheet = (v.origin_on_sheet[0], v.origin_on_sheet[1] - top_extra)
        if any(d.kind == "roughness" and (d.extra or {}).get("on_frame") for d in dims):
            for v in views:  # 粗糙度标在框格上方：所有视图整体下移让出上方空间（尺寸都是模型坐标，不受影响）
                v.origin_on_sheet = (v.origin_on_sheet[0], v.origin_on_sheet[1] - 12.0)
    # 上下留白均匀：上方已按最紧排（留 GAP/2），下方空余一半让给上方。
    # 下沿外扩：主视图/端视图 32 mm（分段尺寸 + 总长 + 基准符号），断面/放大图 10 mm；与右侧标题栏/技术要求栏横向重叠的
    # 视图不得低于该栏顶部。
    n_notes = len(_notes_and_title(spec, p, sheet, scale, today)[0])
    col_x, col_top = W - 5 - 180, 5 + title_h(W, len(spec.revisions)) + 14 + 5 * n_notes + 6 + 16
    if center:
        center_views(views, (W, H), col_top + 4, max(5., spec.part_left_reserve_mm))
    free = min(v.origin_on_sheet[1] - v.size_mm[1] / 2 - (32 if v.type in ("front", "left") else 10)
               - ((col_top + 4) if v.origin_on_sheet[0] + v.size_mm[0] / 2 + 16 > col_x else MARGIN + 2) for v in views)
    m = round((free - GAP / 2) / 2, 1)
    if m > 2:
        for v in views:
            v.origin_on_sheet = (v.origin_on_sheet[0], v.origin_on_sheet[1] - m)
    for lh in p.heat.get("local", []):  # 局部淬火：主视图轮廓下方 1.2 mm 的粗点画线（GB/T 4457.4），两端让开 0.5 mm
        r_ = p.shaft_steps[lh["step"]][1] / 2
        y_ = front.origin_on_sheet[1] - r_ * scale - 1.2
        xa_, xb_ = shaft_sx(front, Ltot, lh["z0"]) + 0.5, shaft_sx(front, Ltot, lh["z1"]) - 0.5
        dims.append(Dim("front", "chain", None, None, "", f"heat:{lh['step']}", None,
                        {"sheet_pts": [(round(xa_, 2), round(y_, 2)), (round(xb_, 2), round(y_, 2))]}))
    front._detail_peers = [v for v in views if v.type == "detail"]
    front._sheet_wh = (W, H)  # 放大图标号不出图框（_detail_plan）
    for v in views:  # 局部放大图：视图位置已定后算主视图圆圈/编号与放大图内尺寸的图纸坐标
        if v.type == "detail":
            dims += _detail_plan(p, front, v, Ltot, spec.dimensions != "none", dims)
    if p.flange_holes and spec.dimensions != "none":
        dims += _flange_hole_dims(p, next(v for v in views if v.type == "left"), D)
    if hub_kws and spec.dimensions != "none":  # 视图位置已定（含上方让位下移）后再算端视图尺寸的图纸坐标
        lv = next(v for v in views if v.type == "left")
        ex_, ey_ = lv.origin_on_sheet
        for b in hub_kws:
            if b.get("spl"):  # 内花键：端视图画全部齿形（GB/T 4459.3 的局部视图），标记从小径上的键顶引出
                dims.append(_bore_spline_callout(p, b, ex_, ey_, scale, D))
                continue
            k = b["kw"]
            hk = hub_keyway_dims("left", ex_, ey_, scale, b["d"] / 2, k["width"],
                                 k["top"], k["name"], lambda t: t if spec.fit_deviations else t.split("(")[0],
                                 rings=tuple(d_ / 2 * scale for _, d_ in p.shaft_steps)
                                 + tuple(b_["d"] / 2 * scale for b_ in p.shaft_bores)
                                 + tuple(g_[k_] / 2 * scale for g_ in p.shaft_features if g_["kind"] == "gear"
                                         for k_ in ("df", "pd") if g_.get(k_))  # 齿根圆、分度圆
                                 + tuple((d_ - 2 * p.shaft_chamfer) / 2 * scale for _, d_ in p.shaft_steps
                                         if p.shaft_chamfer)  # 倒角圆
                                 + tuple(g_["d2"] / 2 * scale for g_ in p.shaft_features if g_.get("d2")))  # 槽底圆
            dims += hk
            for g in dims:  # 轮毂键槽对称度：箭头从右侧与槽宽尺寸线对齐，框格在端视图外圆右侧
                if g.kind == "gtol" and (g.extra or {}).get("keyway") == k["name"]:
                    g.extra = {**g.extra, **hub_keyway_symmetry_extra(hk, ex_, ey_, D / 2 * scale)}
            # 孔径：左下 45° 引线，箭头在孔壁上（同齿轮轴孔）
            kb = p.shaft_bores.index(b)
            rb, kk = b["d"] / 2, 0.7071
            anchor = (ex_ - rb * scale * kk, ey_ - rb * scale * kk)
            rr = D / 2 * scale + 6
            elbow = (ex_ - rr * kk, ey_ - rr * kk)
            text = _dia_text(b["d"], b["tol"], spec.fit_deviations)
            tw = text_width(text, 3.5)
            dims.append(Dim("left", "callout", None, b["d"], text, f"bore{kb}_dia", None, {"label": {
                "anchor": (round(anchor[0], 2), round(anchor[1], 2)), "elbow": (round(elbow[0], 2), round(elbow[1], 2)),
                "end": (round(elbow[0] - tw - 1, 2), round(elbow[1], 2)),
                "text_at": (round(elbow[0] - tw - 0.5, 2), round(elbow[1] + 0.8, 2)), "on_edge": True, "dir": -1}}))
    if not (p.shaft_bores or p.flange_holes):  # 实心轴竖直横孔：主视图局部剖（剖到轴线平面）
        f0 = views[0]
        for h in p.cross_holes:
            if h["dir"] != "vertical":
                continue
            za, zb, y0, y1 = cross_hole_zone(p, h, scale)
            xa, xb = shaft_sx(f0, Ltot, za), shaft_sx(f0, Ltot, zb)
            cy_ = f0.origin_on_sheet[1]
            ya, yb = cy_ + (y0 - (1 if h["through"] else 0)) * scale, cy_ + (y1 + 1) * scale
            f0.local_sections.append({"name": h["name"], "zone": (za, zb, y0, y1), "depth": round(h["D"] / 2, 3),
                                      "boundary": [(round(xa, 2), round(ya, 2)), (round(xb, 2), round(ya, 2)),
                                                   (round(xb, 2), round(yb, 2)), (round(xa, 2), round(yb, 2))]})
    if (p.shaft_bores or p.flange_holes) and not hidden_bore:  # 空心轴/套类/盘盖：主视图过轴线原位全剖
        f0 = views[0]
        cx_, cy_ = f0.origin_on_sheet
        w_, h_ = f0.size_mm
        f0.full_section = {"boundary": [(round(cx_ - w_ / 2 - 3, 2), round(cy_ - h_ / 2 - 3, 2)),
                                        (round(cx_ + w_ / 2 + 3, 2), round(cy_ - h_ / 2 - 3, 2)),
                                        (round(cx_ + w_ / 2 + 3, 2), round(cy_ + h_ / 2 + 3, 2)),
                                        (round(cx_ - w_ / 2 - 3, 2), round(cy_ + h_ / 2 + 3, 2))],
                           "depth": round(D / 2, 3), "cut_points": [[0.0, 0.0, 0.0], [0.0, 0.0, round(Ltot, 3)]]}
    notes, tb = _notes_and_title(spec, p, sheet, scale, today)
    plan = DrawingPlan(p.name, "part", sheet, (W, H), scale, spec.projection, views, dims, notes, tb,
                       parameterized_notes=any("[[=" in line for line in spec.notes),
                       layout="shaft", revisions=list(spec.revisions))
    plan._sec_z = [v.cut_z for v in views if v.type == "section" and v.cut_z is not None]  # 键槽断面的剖切位置（主视图轮廓上下的短粗线 + 字母）
    precision_sheet(plan, p)
    _gear_flank_ext_sheet(plan)
    _shaft_gtol_frame_dx(plan, p)
    if spec.dimensions != "none":
        shaft_dim_sheet(plan, p, finish=False)
    table_fits = True
    if p.gear:  # 齿轮轴：参数表（右上角）
        from ..gear_drawing import param_table
        plan.gear_table = param_table(plan, p)
        table_fits = _gear_table_place(plan)
    elif any(f["kind"] == "spline" for f in p.shaft_features) or any(b.get("spl") for b in p.shaft_bores):  # 花键轴/内花键：花键参数表（同齿轮参数表位置，偏差写全）
        from ..gear_drawing import spline_table
        plan.gear_table = spline_table(plan, p)
        table_fits = _gear_table_place(plan)
    if center and not table_fits:  # 居中后参数表没地方放：视图靠左，不为居中换大图幅
        return _plan_shaft(spec, p, today, max_scale, top_extra, sec_gap, finish, center=False)
    plan._fin = spec.dimensions == "none"  # 收尾（求解 + 逐个重试）还没做
    if finish:
        _shaft_finish(plan, p)
    return plan


def _shaft_finish(plan: "DrawingPlan", p: ResolvedPart) -> "DrawingPlan":
    """轴类零件图收尾（只做一次）：主视图标注求解与逐个重试；齿轮轴参数表放好后再查齿面 Ra、引出标注、放大图标号。"""
    if getattr(plan, "_fin", True):
        return plan
    plan._fin = True
    _shaft_finish_dims(plan, p)
    if p.gear:
        _gear_flank_leader(plan, p)  # 参数表挪位后再查一次：齿面 Ra 的延长线位置可能被表压住
        _shaft_label_retry(plan, p)  # 引出标注（横孔、环槽…）的折线文字也可能被表压住
        _detail_label_retry(plan, p)  # 局部放大图标号（右上角附近的轴段）被表压住：换引出方向
    return plan
