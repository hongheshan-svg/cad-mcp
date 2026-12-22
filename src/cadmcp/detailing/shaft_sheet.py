"""轴类主视图尺寸排布入口。"""
from __future__ import annotations

import dataclasses

from ..ir.resolve import ResolvedPart
from .base import Dim, MARGIN
from .geometry import text_width
from .shaft_common import bore_radius_at, dia_text_center, shaft_sx, _step_bounds, TRACK_DY
from .shaft_dodge import (
    _shaft_dia_lift, _shaft_gear_lines, _shaft_gtol_leader_dodge, _shaft_label_rows, _shaft_leader_dodge_nums,
    _shaft_num_dodge, _shaft_num_dodge_datum, _shaft_num_dodge_leaders, _shaft_ra_on_dim, _shaft_section_dim_sheet,
    _shaft_short_num_frame, _shaft_short_text_side, _shaft_top_num_clear, _xh_callout_flip,)
from .shaft_frame_retries import (
    _cut_off_leaders, _detail_shift_retry, _detail_title_retry, _shaft_elbow_frame_retry, _shaft_frame_clear_leader,
    _shaft_frame_leader_retry, _shaft_frame_retry,)
from .shaft_leaders import _gear_flank_leader, _shaft_dia_leader
from .shaft_placement import bore_dia_overflow, bore_dia_place, shaft_dia_text_ym, shaft_dia_z
from .shaft_retries import (
    _detail_label_retry, _shaft_bore_ra_retry, _shaft_cut_retry, _shaft_label_retry, _shaft_num_collision_retry,
    _shaft_step_ra_leader,)


def shaft_dim_sheet(plan: "DrawingPlan", p: ResolvedPart, finish: bool = True) -> None:
    """轴类主视图尺寸的图纸坐标（mm，与 render_shaft 的 SVG 一致：P(z, r) = (cx - Ltot*sc/2 + z*sc, cy + r*sc)），
    供 CAD 原生标注选边：extra["sheet_pts"] = 两个被标注点（线性尺寸 = 两条垂直边线上的点；
    直径 = 上下两条轮廓线上的点），extra["sheet_pos"] = 尺寸线/文字放置点，extra["orient"] = h | v。"""
    from ..render_shaft import _profile
    main = next((v for v in plan.views if v.type == "front"), None)
    if main is None:
        return
    sc = main.scale
    Ltot = p.bbox.zmax - p.bbox.zmin
    cx, cy = main.origin_on_sheet
    X = lambda z: shaft_sx(main, Ltot, z)  # noqa: E731
    c = p.shaft_chamfer
    segs = _profile(p)
    R = max(d for _, d in p.shaft_steps) / 2
    y_top, y_bot = cy + R * sc, cy - R * sc

    def radius_at(z):
        for a, b, r in segs:
            if a - 1e-9 <= z <= b + 1e-9:
                return r
        return 0.0

    def edge_pt(z, keyway_end):
        """z 处垂直边线上的一点：键槽端部取圆弧最远点（轴线高度），轴肩/端面取偏离轴线的点避开键槽。"""
        if keyway_end:
            return (round(X(z), 2), round(cy, 2))
        rs = [r for r in (radius_at(z - 1e-6), radius_at(z + 1e-6)) if r > 0]
        r = min(rs)
        off = min(0.85 * r, max(r - c - 0.5, 0.3 * r))
        bores_end = [b for b in p.shaft_bores if any(abs(z - b[k]) < 1e-6 and 1e-6 < z < Ltot - 1e-6 for k in ("z0", "z1"))]
        if bores_end and all(abs(z - zz) > 1e-6 for zz in _step_bounds(p)):  # 盲孔孔底（剖视中只在孔径内有线）
            return (round(X(z), 2), round(cy - bores_end[0]["d"] / 4 * sc, 2))
        rb = max(bore_radius_at(p, z - 1e-6), bore_radius_at(p, z + 1e-6))
        if rb > 0:  # 剖视：端面/轴肩线只在孔壁与外轮廓之间
            if len(rs) == 2 and max(rs) - min(rs) > 1e-6:
                # An exposed shoulder spans the two outer radii; the region
                # below the smaller one lies inside the continuous material.
                off = (max(rb, min(rs)) + max(rs)) / 2
            else:
                off = (min(rb, r) + r) / 2 if r > rb else rb
        return (round(X(z), 2), round(cy - off * sc, 2))

    kw_ends = {round(f[k], 6) for f in p.shaft_features if f["kind"] == "keyway" for k in ("z0", "z1")}
    for d in plan.dims:
        if d.view != "front" or d.at is None:
            continue
        if d.kind == "linear" and d.axis == "z":
            za, zb = d.at
            if d.ref == "overall_z":
                y = y_bot - 26
            elif d.ref.startswith("step"):
                y = y_bot - 15
            else:
                y = y_top + 14 - TRACK_DY * (d.extra or {}).get("track", 0)
            kw = not d.ref.startswith(("step", "overall"))
            xh = {round(h["z"], 6): h for h in p.cross_holes} if d.ref.startswith("XH") else {}
            def xh_pt(h, pick=False):  # 横孔：view 向取孔圆顶点；竖直孔量到孔轴线，原生选边取左孔壁线上一点（pick_pts）
                if h["dir"] == "vertical":  # TODO(实机核对) 原生选孔壁后需改量到孔轴线
                    return (round(X(h["z"] - (h["hole"] / 2 if pick else 0.0)), 2), round(cy + h["D"] / 2 * 0.6 * sc, 2))
                return (round(X(h["z"]), 2), round(cy + h["hole"] / 2 * sc, 2))
            pts = [xh_pt(xh[round(z, 6)]) if round(z, 6) in xh
                   else edge_pt(z, kw and round(z, 6) in kw_ends) for z in (za, zb)]
            pick = [xh_pt(xh[round(z, 6)], True) if round(z, 6) in xh
                    else edge_pt(z, kw and round(z, 6) in kw_ends) for z in (za, zb)]
            d.extra = {**(d.extra or {}), "sheet_pts": pts, "sheet_pos": (round((pts[0][0] + pts[1][0]) / 2, 2), round(y, 2)),
                       "orient": "h", **({"pick_pts": pick} if pick != pts else {})}
        elif d.kind == "diameter" and d.ref.startswith("bore"):
            k = int(d.ref[4:].split("_")[0])
            zb_ = bore_dia_place(p, k, sc)
            for a, b in main.breaks:
                if a - 2 / sc <= zb_ <= b + 2 / sc:
                    hole = p.shaft_bores[k]
                    zb_ = (b + hole["z1"]) / 2 if hole["z1"] - b > 4 / sc else (hole["z0"] + a) / 2
            x = X(zb_)
            r = d.at[1] / 2
            d.extra = {**(d.extra or {}), "sheet_pts": [(round(x, 2), round(cy - r * sc, 2)), (round(x, 2), round(cy + r * sc, 2))],
                       "sheet_pos": (round(x, 2), round(dia_text_center(cy, text_width(d.text, 3.5)), 2)),
                       "orient": "v"}  # 尺寸线就在 x（避开键槽/横孔选定）；文字在轴线上方，同预览
            ov_ = bore_dia_overflow(p, k, sc, d.text)
            if ov_:  # 孔里写不下：文字整段写到外轮廓之外（不压孔壁剖面线与外轮廓），尺寸线穿过孔壁延长
                tw_ = text_width(d.text, 3.5)
                za_, zc_ = zb_ - 5.0 / sc, zb_ + 1.0 / sc  # 竖写文字在线左侧约 4.5 mm 宽：取这段里最粗的外轮廓
                r_out = max(dd for (_, dd), (z0_, z1_) in zip(p.shaft_steps, (p.step_z(j) for j in range(len(p.shaft_steps))))
                            if z0_ < zc_ and za_ < z1_) / 2
                oa = cy + r_out * sc + 1.0 if ov_ == "up" else cy - r_out * sc - 1.0 - tw_
                d.extra.update({"over_at": round(oa, 2), "sheet_pos": (round(x, 2), round(oa + tw_ / 2, 2))})
        elif d.kind == "diameter" and d.ref.startswith("step"):
            i = int(d.ref[4:].split("_")[0])
            x = X(shaft_dia_z(p, i, sc))
            r = d.at[1] / 2
            d.extra = {**(d.extra or {}), "sheet_pts": [(round(x, 2), round(cy - r * sc, 2)), (round(x, 2), round(cy + r * sc, 2))],
                       "sheet_pos": (round(x, 2), round(shaft_dia_text_ym(p, i, sc, cy, d.text), 2)),
                       "orient": "v"}  # 尺寸线就在 x（避开键槽/横孔选定）；文字在轴线上方或居中断开轴线（伸出轮廓时由 _shaft_dia_lift 等改写），同预览
            if main.breaks and not main.full_section and "shaft_diameter_deviations" in d.extra:
                d.extra["sheet_pos"] = (round(x, 2), round(cy + r * sc + 2, 2))
        elif d.kind == "callout" and d.ref.startswith(("ch:", "eh:")):
            # 中心孔：从端面轴线处向外下方引出，文字沿水平线向外（左端向左、右端向右）；保留/不允许保留符号在文字前
            z, _ = d.at
            ax, ay = X(z), cy
            sgn = -1 if d.ref.endswith(":start") else 1
            sym = 4.0 if (d.extra or {}).get("keep") in ("required", "forbidden") else 0.0
            w = text_width(d.text, 3.0) + sym + 1
            ex_, ey_ = ax + sgn * 5, cy - R * sc - 5
            end = (ex_ + sgn * w, ey_)
            sx = min(ex_, end[0]) + 0.5  # 符号在文字之前（左侧）
            d.extra = {**(d.extra or {}), "label": {"anchor": (round(ax, 2), round(ay, 2)), "elbow": (round(ex_, 2), round(ey_, 2)),
                                                     "text_at": (round(sx + sym, 2), round(ey_ + 0.8, 2)),
                                                     "end": (round(end[0], 2), round(end[1], 2)), "dir": sgn,
                                                     "sym_at": (round(sx, 2), round(ey_, 2))}}
        elif d.kind == "callout" and d.ref.startswith("xh:"):
            # 横孔：箭头在孔圆周右上 45°，引线斜向上到轮廓上方，文字向右（同环槽标注行）
            h = next(h for h in p.cross_holes if h["name"] == d.ref[3:])
            rh = h["hole"] / 2 * sc
            ax, ay = X(h["z"]) + rh * 0.7071, cy + rh * 0.7071
            if h["dir"] == "vertical":  # 竖直孔：箭头在孔口（上轮廓处孔壁）
                ax, ay = X(h["z"]) + rh, cy + h["D"] / 2 * sc
            ty = y_top + 18
            ex_ = ax + (ty - ay)
            w = text_width(d.text, 3.5) + 1
            d.extra = {**(d.extra or {}), "label": {"anchor": (round(ax, 2), round(ay, 2)), "elbow": (round(ex_, 2), round(ty, 2)),
                                                     "text_at": (round(ex_ + 0.5, 2), round(ty + 0.8, 2)),
                                                     "end": (round(ex_ + w, 2), round(ty, 2)), "dir": 1}}
        elif d.kind == "callout" and d.ref in ({"chamfer"} | {f["name"] for f in p.shaft_features}):
            # 位置同 render_shaft：引线从轮廓点斜向上到主视图上方的水平线
            z, r = d.at
            ax, ay = X(z), cy + r * sc
            ty = y_top + 4 + (4 if d.ref == "chamfer" else 14)
            w = text_width(d.text, 3) + 1
            tx = ax - 4 - w if d.ref == "chamfer" else ax + 6
            dir_ = 1
            if tx + w > plan.sheet_size[0] - MARGIN - 2:  # 右端伸出图框 → 改向左引出（引线竖直向上，不斜穿尺寸行）
                tx, dir_ = ax - w, -1
            elif tx < MARGIN + 2:
                tx = ax + 6
            d.extra = {**(d.extra or {}), "label": {"anchor": (round(ax, 2), round(ay, 2)),
                                                     "elbow": (round(tx + (w if dir_ < 0 else 0), 2), round(ty, 2)),
                                                     "text_at": (round(tx + 0.5, 2), round(ty + 0.8, 2)),
                                                     "end": (round(tx if dir_ < 0 else tx + w, 2), round(ty, 2)), "dir": dir_}}
    _shaft_label_rows(plan, p)
    _xh_callout_flip(plan, p)
    _shaft_section_dim_sheet(plan, p)
    _shaft_num_dodge(plan, p, X, y_top, y_bot, sc)
    _shaft_short_num_frame(plan)
    _shaft_num_dodge_leaders(plan)
    _shaft_leader_dodge_nums(plan)
    _shaft_dia_lift(plan, p)
    _shaft_gtol_leader_dodge(plan, p)  # 短轴段：框格竖引线在框格宽度内平移，让开向上伸出的直径文字
    _shaft_leader_dodge_nums(plan)  # 直径线让位挪过数字后，引线再避一次
    _shaft_short_text_side(plan, p)  # 余下放不下的短尺寸数字：在规划层定侧（预览与 CAD 共用 text_x）
    _shaft_num_dodge_datum(plan)  # 基准方框落进下方链式尺寸行（短轴段放不开）：数字偏到方框一侧或界线外
    _shaft_top_num_clear(plan)  # 上方尺寸数字被竖线（外层界线、框格引线、伸出的直径线）穿过：界线之间挪到空处
    _shaft_ra_on_dim(plan)  # 标在孔径尺寸线上的 Ra：接在（已定位的）尺寸文字之后
    _shaft_gear_lines(plan, p)  # 齿轮段分度线/齿根线（非模型几何），在尺寸文字处断开
    _gear_flank_leader(plan, p)  # 齿面 Ra 无处可放（两侧延长线被挡、段内放不下）：改用引线指向分度线
    if finish:
        _shaft_finish_dims(plan, p)


def shaft_dim_coords(plan: "DrawingPlan", p: ResolvedPart, d: Dim) -> None:
    """只给一个尺寸 d 算图纸坐标（sheet_pts/sheet_pos…，写进 d.extra）。在规划的深拷贝上跑：
    shaft_dim_sheet 的排布各步会就地改视图、引出标注等，浅拷贝（dataclasses.replace）会改到原规划。"""
    import copy
    import dataclasses
    pl2 = copy.deepcopy(dataclasses.replace(plan, dims=[]))
    pl2.dims = [d]
    shaft_dim_sheet(pl2, p, finish=False)


def _shaft_finish_dims(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """轴类主视图标注的收尾（要反复出图检查的部分）：仍有压线压字时先全局求解（候选位置 + 冲突图 + CP-SAT），
    求解后仍有的再由下面各逐个重试兜底。换图幅/下移视图的试排方案不做收尾（见 plan_shaft_drawing），只对用到的做一次。"""
    from ..shaft_solve import shaft_global_solve
    shaft_global_solve(plan, p)  # 仍有压线压字：主视图各标注一起求解（候选位置 + 冲突图 + CP-SAT）；下面逐个重试兜底
    _shaft_step_ra_leader(plan, p)  # 轴段 Ra 立在面上仍压线（短段：文字撞右邻粗段）：改用引线
    _shaft_label_retry(plan, p)  # 引出标注（环槽、倒角、横孔）与框格等同行相压：换行/换朝向
    _shaft_dia_leader(plan, p)  # 短轴承位直径文字怎么挪都被框格引线压：直径尺寸引出标注（用户确认）
    if any((d.extra or {}).get("dia_leader") for d in plan.dims):
        _shaft_label_retry(plan, p)  # 直径/孔径改引出后（强制引出不一定干净）压了引出标注：再换行/换朝向
    _shaft_frame_retry(plan, p)  # 直径改引出后（框格平移当时按竖写文字让位）：仍被压的框格沿行再平移
    _shaft_elbow_frame_retry(plan, p)  # 轴肩端面框格仍压字（竖段、框格压抬高的直径文字）：换竖段位置、框格行上抬
    _cut_off_leaders(plan, p)  # 框格竖引线与键槽剖切符号粗短画重合：剖切位置挪开
    _detail_title_retry(plan, p)  # 局部放大图图名（罗马数字/比例）被伸出的直径线等压：图名左右略移
    _detail_shift_retry(plan, p)  # 局部放大图内尺寸伸进邻近断面图的尺寸带：放大图横向平移重算
    _detail_label_retry(plan, p)  # 局部放大图标号（排布时上方尺寸行还没定道）仍压线压字：换引出方向/长度
    _shaft_bore_ra_retry(plan, p)  # 内孔 Ra 从下孔壁向下引出仍压基准方框/剖切符号：沿孔长、换引线长度
    _shaft_cut_retry(plan, p)  # 键槽剖切符号字母仍压表面 Ra 等：在键槽平直段内挪剖切位置
    _shaft_frame_leader_retry(plan, p)  # 框格竖引线仍穿过尺寸数字等：框格不动，引线在框格宽度内平移
    _shaft_frame_clear_leader(plan, p)  # 直径引出线仍穿过框格/框格上的 Ra：框格在竖引线允许范围内平移让开
    _shaft_num_collision_retry(plan, p)  # 同一行尺寸数字仍互相压：逐个在本段内/界线外试位
    # 逐个重试后仍有冲突（多半是重试不管的：点画线压字等）：再整体求解一次。头一次求解时图上还有求解器修不了、
    # 后面重试才修好的冲突，整张不干净就没采用，连带已经找对的位置也撤了
    shaft_global_solve(plan, p)
