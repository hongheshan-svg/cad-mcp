"""展开图、总体尺寸、坐标/基线/半径尺寸与局部剖的图纸坐标。"""
from __future__ import annotations

import math
from typing import Any

from ..errors import CadError, SPEC_INVALID
from ..ir.resolve import Box, open_rect_edge_step, open_rect_pocket_axis, ResolvedPart
from .base import Dim, DrawingPlan, MARGIN, _project, vc, VIEW_AXES, _view_box, vrange
from .geometry import _box_hit, ORD_H, ordinate_layout, _seg_box, _seg_cross, text_width, _tw, _uv_sheet
from .holes import _cut_lane
from .plate_features import _polygon_side_span
from .sheet_space import notes_origin


def flat_dim_sheet(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """钣金展开图尺寸的图纸坐标，与 render_svg._draw_flat 一致（F(u, v) = 视图中心 + (u−中点)·比例）：
    展开总宽/总高取外轮廓两条对边上的点（避开折弯线位置），尺寸线在下方及右侧，右侧可为孔距预留一列；
    折弯说明 extra["sheet_pos"] = 文字左下角（无引线）。"""
    fv = next((v for v in plan.views if v.type == "flat_pattern"), None)
    if fv is None or not p.flat_box:
        return
    fu0, fu1, fv0, fv1 = p.flat_box
    cx, cy = fv.origin_on_sheet
    sc = fv.scale

    def F(u, v):
        return cx + (u - (fu0 + fu1) / 2) * sc, cy + (v - (fv0 + fv1) / 2) * sc

    x0, y0 = F(fu0, fv0)
    x1, y1 = F(fu1, fv1)
    bends_u = [F(b["flat_pos"], 0)[0] for b in p.bends if b["flat_axis"] != "v"]  # 竖直折弯线的 x
    bends_v = [F(0, b["flat_pos"])[1] for b in p.bends if b["flat_axis"] == "v"]  # 水平折弯线的 y

    def clear(lo, hi, busy):
        """轮廓边上离折弯线最远的点（折弯线与外轮廓相交处选边不唯一）。"""
        cands = [lo + (hi - lo) * k / 20 for k in range(2, 19)]
        return max(cands, key=lambda c: (min([abs(c - b) for b in busy] or [1e9]), -abs(c - (lo + hi) / 2)))

    bend_taken: list = []  # 已放折弯说明的文字框；展开图上的孔圆（文字不压孔）
    for h in p.holes:
        for u, v_ in (h.flat_uv or []):
            hx, hy = F(u, v_)
            hr = h.drill / 2 * sc + 0.4
            bend_taken.append((hx - hr, hy - hr, hx + hr, hy + hr))
    bend_lines = []  # 折弯线（细点画线，两端伸出轮廓约 4 mm）：别的折弯说明尽量不压它
    for bd_ in p.bends:
        if bd_["flat_axis"] == "v":
            yb_ = F(0, bd_["flat_pos"])[1]
            bend_lines.append((x0 - 5, yb_ - 0.3, x1 + 5, yb_ + 0.3))
        else:
            xb_ = F(bd_["flat_pos"], 0)[0]
            bend_lines.append((xb_ - 0.3, y0 - 5, xb_ + 0.3, y1 + 5))
    W_, H_ = plan.sheet_size
    frame_ = (MARGIN + 1, MARGIN + 1, W_ - MARGIN - 1, H_ - MARGIN - 1)
    width_offset = 22 if any(d.ref == "tray_end_pitch" for d in plan.dims) and x1 + 28 < frame_[2] else 10
    for d in plan.dims:
        if d.view != "flat_pattern":
            continue
        if d.ref == "flat_w":
            y = clear(y0, y1, bends_v)
            d.extra = {**(d.extra or {}), "sheet_pts": [(round(x0, 2), round(y, 2)), (round(x1, 2), round(y, 2))],
                       "sheet_pos": (round((x0 + x1) / 2, 2), round(y0 - 10, 2)), "orient": "h"}
        elif d.ref == "flat_h":
            x = clear(x0, x1, bends_u)
            d.extra = {**(d.extra or {}), "sheet_pts": [(round(x, 2), round(y0, 2)), (round(x, 2), round(y1, 2))],
                       "sheet_pos": (round(x1 + width_offset, 2), round((y0 + y1) / 2, 2)), "orient": "v"}
            if p.tray:
                d.extra["flat_edge_midpoint"] = True
        elif d.ref.startswith("flat_bend"):
            bd = p.bends[d.extra["bend"]]
            same = sorted((b_["flat_pos"], j) for j, b_ in enumerate(p.bends) if b_["flat_axis"] == bd["flat_axis"])
            k = [j for _, j in same].index(d.extra["bend"])  # 基线尺寸由近到远逐层外移
            if bd["flat_axis"] == "v":  # 水平折弯线：竖直尺寸，放展开图左侧
                yb = F(0, bd["flat_pos"])[1]
                x = clear(x0, x1, bends_u)
                xx = x0 - 10 - 8 * k
                d.extra = {**d.extra, "sheet_pts": [(round(x0, 2), round(y0, 2)), (round(x, 2), round(yb, 2))],
                           "sheet_pos": (round(xx, 2), round((y0 + yb) / 2, 2)), "orient": "v"}
            else:  # 竖直折弯线：水平尺寸，放展开图上方
                xb = F(bd["flat_pos"], 0)[0]
                y = clear(y0, y1, bends_v)
                yy = y1 + 10 + 8 * k
                d.extra = {**d.extra, "sheet_pts": [(round(x0, 2), round(y1, 2)), (round(xb, 2), round(y, 2))],
                           "sheet_pos": (round((x0 + xb) / 2, 2), round(yy, 2)), "orient": "h"}
        elif d.kind == "callout" and d.at is not None and d.ref.startswith("bend"):
            bn_ = _bend_note(p, int(d.ref[4:]), d.text, F(*d.at), (x0, y0, x1, y1), bend_taken, bend_lines, frame_)
            d.extra = {**(d.extra or {}), **bn_}
            bend_taken.append(bn_["box"])
        elif d.kind == "callout" and d.at is not None:
            px, py = F(*d.at)
            d.extra = {**(d.extra or {}), "sheet_pos": (round(px - _tw(d.text) / 2, 2), round(py + 1, 2))}
    # 水平折弯线的说明引到右侧时引线穿过展开高度尺寸的数字：数字沿尺寸线移到引线一侧较长的一段中部
    fh_ = next((d for d in plan.dims if d.view == "flat_pattern" and d.ref == "flat_h" and (d.extra or {}).get("sheet_pos")), None)
    if fh_ is not None:
        tw_h = text_width(fh_.text, 3.5)
        ys_ = sorted(sq[0][1] for d in plan.dims if d.view == "flat_pattern" and d.ref.startswith("bend")
                     for sq in (d.extra or {}).get("leader", []) if abs(sq[0][1] - sq[1][1]) < 1e-6 and sq[0][0] > x1)
        ym_ = fh_.extra["sheet_pos"][1]
        if any(abs(y_ - ym_) < tw_h / 2 + 1 for y_ in ys_):
            cuts = [y0] + [y_ for y_ in ys_ if y0 < y_ < y1] + [y1]
            segs_ = sorted(((b_ - a_, (a_ + b_) / 2) for a_, b_ in zip(cuts, cuts[1:])), reverse=True)
            if segs_ and segs_[0][0] >= tw_h + 2:
                yn_ = segs_[0][1]
            else:  # 段内都放不下：数字移到尺寸线下端之外（尺寸线延长），下方是总宽尺寸行之上的空白
                yn_ = y0 - 1.5 - tw_h / 2
            fh_.extra = {**fh_.extra, "sheet_pos": (fh_.extra["sheet_pos"][0], round(yn_, 2))}


def _bend_note(p: ResolvedPart, i: int, text: str, at, box, taken: list | None = None,
               soft: list | None = None, frame: tuple | None = None) -> dict:
    """展开图折弯说明（上折/下折 角度 R）的图纸位置：写在折弯线中部旁；离外轮廓太近换到线的另一侧；
    展开图内放不下时移到轮廓外——水平折弯线移到右侧（越过展开高度尺寸），竖直折弯线沿线引到上方
    （越过折弯定位尺寸行 y1+10+8k），左半边文字向左写、右半边向右写，配细线引出。
    taken = 硬障碍（孔、已放的说明），soft = 别的折弯线（细点画线）：先找都不压的位置；轮廓外的位置出图框
    （frame = 图框内区 x0, y0, x1, y1）时宁可压别的折弯线也留在线旁。
    返回 text_at（文字锚点）、anchor（start/middle/end）、rot（0 / 90 竖写）、leader（细线折线）、
    sheet_pos（文字左下角，供 CAD 注释）。"""
    x0, y0, x1, y1 = box
    bd = p.bends[i]
    tw = text_width(text, 3)
    px, py = at
    lead: list = []
    hard = list(taken or [])
    # 自身折弯线不算障碍（线下方的文字框上沿与线框差 0.1 mm 就会处处“压线”，退回只避孔）
    own = (lambda b: b[1] <= py <= b[3] and b[2] - b[0] > b[3] - b[1]) if bd["flat_axis"] == "v" else \
        (lambda b: b[0] <= px <= b[2] and b[3] - b[1] > b[2] - b[0])
    both = hard + [b for b in (soft or []) if not own(b)]

    def slide(c, lo, hi):  # 文字沿折弯线从中部向两端逐 1 mm 试位置（压孔等再挪）：返回第一个可用的中心
        for k in range(int(max(hi - lo, 0)) + 1):
            for t in ((c + k, c - k) if k else (c,)):
                if lo <= t <= hi:
                    yield t

    def in_frame(bx):
        return frame is None or (frame[0] <= bx[0] and bx[2] <= frame[2] and frame[1] <= bx[1] and bx[3] <= frame[3])
    if bd["flat_axis"] == "v":  # 水平折弯线 y = py
        tx0 = min(max(px, x0 + 2 + tw / 2), x1 - 2 - tw / 2)
        ty = py + 1 if y1 - py > 4.6 else py - 3.2

        def along(obs):
            if tw > (x1 - x0) - 4:
                return None
            return next((t for t in slide(tx0, x0 + 2 + tw / 2, x1 - 2 - tw / 2)
                         if not any(_box_hit((t - tw / 2, ty, t + tw / 2, ty + 3), o) > 0 for o in obs)), None)
        tx = along(both)
        if tx is None and not in_frame((x1 + 18.5, py - 1, x1 + 18.5 + tw, py + 2)):
            tx = along(hard)
        if tx is not None:
            out = {"text_at": (tx, ty), "anchor": "middle", "rot": 0, "sheet_pos": (tx - tw / 2, ty)}
        else:
            lead = [[(x1 + 1, py), (x1 + 18, py)]]
            out = {"text_at": (x1 + 18.5, py - 1), "anchor": "start", "rot": 0, "sheet_pos": (x1 + 18.5, py - 1)}
    else:  # 竖直折弯线 x = px
        ty0 = min(max(py, y0 + 2 + tw / 2), y1 - 2 - tw / 2)
        tx = px - 1 if px - x0 > 4.6 else px + 3.2

        def along(obs):
            if tw > (y1 - y0) - 4:
                return None
            return next((t for t in slide(ty0, y0 + 2 + tw / 2, y1 - 2 - tw / 2)
                         if not any(_box_hit((tx - 3, t - tw / 2, tx, t + tw / 2), o) > 0 for o in obs)), None)
        n_u = sum(1 for b in p.bends if b["flat_axis"] != "v")
        yn = y1 + 10 + 8 * (n_u - 1) + 7 if n_u else y1 + 5
        left = px < (x0 + x1) / 2
        ty = along(both)

        def fits(lf):
            return in_frame((px - 1 - tw if lf else px, yn, px if lf else px + 1 + tw, yn + 4.2))
        if ty is None and not fits(left) and fits(not left):  # 靠图框一侧写不下：引出后反向写
            left = not left
        if ty is None and not fits(left):
            ty = along(hard)
        if ty is not None:
            out = {"text_at": (tx, ty), "anchor": "middle", "rot": 90, "sheet_pos": (tx, ty - tw / 2)}
        else:
            lead = [[(px, y1 + 1), (px, yn)], [(px - 1 - tw, yn), (px, yn)] if left else [(px, yn), (px + 1 + tw, yn)]]
            tx = px - 1 if left else px + 1
            out = {"text_at": (tx, yn + 1.2), "anchor": "end" if left else "start", "rot": 0,
                   "sheet_pos": (tx - tw if left else tx, yn + 1.2)}
    r2 = lambda q: (round(q[0], 2), round(q[1], 2))  # noqa: E731
    sx, sy = out["sheet_pos"]
    bx = (sx - 3, sy, sx, sy + tw) if out["rot"] == 90 else (sx, sy, sx + tw, sy + 3)
    return {**out, "text_at": r2(out["text_at"]), "sheet_pos": r2(out["sheet_pos"]),
            "leader": [[r2(q) for q in seg] for seg in lead], "box": tuple(round(v, 2) for v in bx)}


def _open_groove_dims(plan: DrawingPlan, part: ResolvedPart) -> None:
    views = {view.type: view for view in plan.views}
    box = part.bbox
    for pocket in part.pockets:
        if not {"width_tolerance", "floor_thickness_tolerance"}.intersection(pocket):
            continue
        axis = open_rect_pocket_axis(part.profile, pocket)
        width_axis, end_views = ("x", ("front", "back")) if axis == "y" else ("y", ("right", "left"))
        x0, x1, y0, y1 = pocket["profile"].bbox2d
        u, v = (x0 + x1) / 2, (y0 + y1) / 2
        name, face = pocket["name"], pocket["face"]
        if "width_tolerance" in pocket:
            if pocket.get("end_groove_axis"):
                width_axis = "y" if pocket["end_groove_axis"] == "x" else "x"
            view = views.get(face)
            if view is None:
                raise CadError(SPEC_INVALID, f"{name}: groove width tolerance requires the {face} view")
            horizontal = width_axis == "x"
            shape_points = ((x0, v), (x1, v)) if horizontal else ((u, y0), (u, y1))
            ha, va = VIEW_AXES[face]
            pts = sorted(_uv_sheet(view, box, (vc((x, y, 0), ha), vc((x, y, 0), va))) for x, y in shape_points)
            view_bounds = _view_box(view)
            if horizontal:
                top = view_bounds[3]
                clearance = min((y0_ - top for other in views.values() if other is not view
                                 for x0_, y0_, x1_, _ in [_view_box(other)]
                                 if y0_ >= top and x0_ < pts[1][0] and x1_ > pts[0][0]), default=19)
                # Leave room above the dimension line for the stacked deviations.
                pos = ((pts[0][0] + pts[1][0]) / 2, top + min(8, max(4, clearance - 11)))
            else:
                pos = (view_bounds[0] - 8, (pts[0][1] + pts[1][1]) / 2)
            value = x1 - x0 if horizontal else y1 - y0
            lower, upper = pocket["width_tolerance"]
            witnesses = {}
            if axis or pocket.get("end_groove_axis"):
                if value + lower <= 0:
                    raise CadError(SPEC_INVALID, f"{name}: minimum groove width must be positive")
                z = box.zmin if face == "bottom" else box.zmax
                witnesses["groove_width_points"] = [(x, y, z) for x, y in shape_points]
            low_text = f"{lower:+g}" if lower > 0 else f"{lower:g}"
            plan.dims.append(Dim(face, "linear", width_axis, value, f"{value:g} ({upper:+g}/{low_text})",
                                 f"{name}.width", extra={"sheet_pts": pts, "sheet_pos": pos,
                                                         "orient": "h" if horizontal else "v",
                                                         "deviations": (lower, upper), **witnesses}))
        if "floor_thickness_tolerance" in pocket:
            section_points = None
            # In an end section the groove midpoint can be inside a bore.
            # Pick an uninterrupted strip of wall instead of projecting the
            # nominal groove center onto two edges that do not exist there.
            end_sections = [s for s in plan.sections if s.view in end_views]
            if axis is None or end_sections:
                from ..section import floor_witnesses

                for section in (plan.sections if axis is None else end_sections):
                    if section_points := floor_witnesses(part, pocket, section):
                        view = views[section.view]
                        break
                else:
                    raise CadError(SPEC_INVALID, f"{name}: floor thickness needs a full or stepped section crossing a continuous wall",
                                   hint="在剖视规格中选择穿过槽底及背面实壁的剖切位置")
                pts = [_project(view, part, p) for p in section_points]
                zs = [p[2] for p in section_points]
            else:
                view = next((views[k] for k in end_views if k in views and not views[k].full_section), None)
                if view is None:
                    raise CadError(SPEC_INVALID, f"{name}: groove floor thickness tolerance requires an end view")
                ha, va = VIEW_AXES[view.type]
                zs = (box.zmin, box.zmax - pocket["depth"]) if face == "top" else (box.zmin + pocket["depth"], box.zmax)
                pts = [_uv_sheet(view, box, (vc((u, v, z), ha), vc((0, 0, z), va))) for z in zs]
            pos = (_view_box(view)[2] + (12 if section_points else 14), (pts[0][1] + pts[1][1]) / 2)
            value = zs[1] - zs[0]
            lower, upper = pocket["floor_thickness_tolerance"]
            text = f"{value:g} ±{upper:g}" if lower == -upper else f"{value:g} ({upper:+g}/{lower:g})"
            plan.dims.append(Dim(view.type, "linear", "z", value, text, f"{name}.floor_thickness",
                                 extra={"sheet_pts": pts, "sheet_pos": pos, "orient": "v",
                                        "deviations": (lower, upper),
                                        **({"section_floor_points": section_points} if section_points else {})}))


def _step_pick_height(p, horizontal):
    """Avoid the short line at the bottom of a counterbore on a stepped end."""
    if not (isinstance(p, ResolvedPart) and p.base_type == "extrude" and not p.bosses
            and p.profile.shape == "rect" and len(p.pockets) == 1):
        return None
    pk, = p.pockets
    step = open_rect_edge_step(p.bbox, pk)
    if not step or step[0] == horizontal[-1]:
        return None
    face = "bottom" if pk["face"] == "top" else "top"
    x0, x1, y0, y1 = pk["profile"].bbox2d
    depth = max((h.cbore[1] for h in p.holes if h.cbore and h.face == face and h.through and h.at is None
                 and any(x0 < i.xyz[0] < x1 and y0 < i.xyz[1] < y1 for i in h.instances)), default=0)
    retained = p.thickness - pk["depth"]
    if 0 < depth < retained:
        middle = (depth + retained) / 2
        return middle if face == "bottom" else p.thickness - middle
    return None


def _overall_horizontal_y(plan, view, y0, has_ordinates, normals):
    # Keep the left extension off the horizontal ordinate zero. Allow space
    # for the upper boss / tapped-hole leader and the next projected view.
    if has_ordinates and view.type in ("top", "front"):
        labels = [d.extra or {} for d in plan.dims if d.view == view.type and d.kind == "callout"]
        reverse = (view.type == "top" and any(e.get("reverse_rims") for e in labels)
                   and any(e.get("boss_count") for e in labels))
        lateral = (view.type == "front" and not plan.sections and len(labels) == 1
                   and any(d.view == "top" and (d.extra or {}).get("visible_hole_rim") for d in plan.dims))
        if reverse or lateral:
            left, _, right, top = _view_box(view)
            y = top + (20 if reverse else 40)
            if (y <= plan.sheet_size[1] - 22
                    and all((e.get("label") or {}).get("text_at", (0, 0))[1] <= y - 6 for e in labels)
                    and not any(other is not view and box and box[3] > top and box[1] < y + 12
                                and box[0] < right + 5 and box[2] > left - 5
                                for other in plan.views for box in [_view_box(other)])):
                return y
    # The lower overall extension can strike the zero of the ordinate chain.
    # Keep the overall above a paired end note or a pitch chain with
    # a horizontal section cut through the same row of holes.
    if has_ordinates and view.type == "front" and not normals:
        labels = [d for d in plan.dims if d.view == view.type and d.kind == "callout"]
        paired = (not plan.sections and len(labels) == 1 and labels[0].text.startswith("两侧各")
                  and (labels[0].extra or {}).get("pilot_depth_note"))
        row = (len(labels) == 1 and len(plan.sections) == 1
               and plan.sections[0].parent == view.type and plan.sections[0].view == "side_section"
               and any(d.view == view.type and d.axis == "x" and (d.extra or {}).get("pitch")
                       and d.ref == labels[0].ref + ".pitch" for d in plan.dims))
        if paired or row:
            left, _, right, top = _view_box(view)
            # Keep the dimension and its extension overrun below the
            # inverted drawing-number box in the top-left corner.
            y = min(top + (34 if row else 28), plan.sheet_size[1] - 22)
            if (y >= top + (31 if row else 22)
                    and not any(other is not view and box and box[3] > top and box[0] < right + 5
                                and box[2] > left - 5 for other in plan.views for box in [_view_box(other)])):
                return y
    if has_ordinates and any(s.counterbore_column and s.parent == view.type for s in plan.sections):
        # SW aligns this chain at the datum and can print 56.5 as 56.50.
        # Reserve the vertical label, its offset from the chain, and a clear gap.
        chain = [d for d in plan.dims if d.kind == "ordinate" and d.view == view.type
                 and d.axis == VIEW_AXES[view.type][0]]
        datum = next((d for d in chain if d.value == 0), None)
        position = (datum.extra or {}).get("sheet_pos") if datum else None
        line = position[1] if position else y0 - 14.5
        width = max((text_width(f"{d.value:.2f}", ORD_H) for d in chain), default=0.)
        return min(y0 - 22, line - width - 5)
    if has_ordinates or (0, -1) in normals:
        return y0 - 22
    # Leave space between the overall dimension and the lower section arrow.
    if any(s.pointed_slot_cut and s.parent == view.type for s in plan.sections):
        return y0 - 16
    return y0 - 10


def overall_dim_sheet(plan: "DrawingPlan", p) -> None:
    """零件各视图总体尺寸的图纸坐标（mm），位置规则与 render_svg 一致：
    p 为 ResolvedPart / ResolvedAssembly（只用 bbox）。水平尺寸取视图左右两条竖直轮廓线（高度中点），尺寸线在视图下方；竖直尺寸取上下两条水平轮廓线，尺寸线在视图左侧。"""
    for v in plan.views:
        if v.type not in VIEW_AXES:
            continue
        ha, va = VIEW_AXES[v.type]
        (ulo, uhi), (wlo, whi) = vrange(p.bbox, ha), vrange(p.bbox, va)
        (x0, y0), (x1, y1) = _uv_sheet(v, p.bbox, (ulo, wlo)), _uv_sheet(v, p.bbox, (uhi, whi))
        mid = _uv_sheet(v, p.bbox, ((ulo + uhi) / 2, (wlo + whi) / 2))
        # The centre of a pair of raised pads is air. Pick a real top edge and
        # keep the width picks within the base, even for bosses taller than it.
        boss_u = None
        if (va == "z" and isinstance(p, ResolvedPart) and p.base_type == "extrude"
                and p.profile.shape == "rect" and p.bosses and not p.pockets
                and all(b["face"] == "top" and b["profile"].shape == "circle" for b in p.bosses)):
            centers = []
            for boss in p.bosses:
                if abs(boss["z0"]+boss["height"]-whi) < 1e-6:
                    a, b, c, e = boss["profile"].bbox2d
                    centers.append(vc(((a+b)/2, (c+e)/2, whi), ha))
            if centers:
                boss_u = min(centers, key=lambda u: abs(u-(ulo+uhi)/2))
        ords = [d for d in plan.dims if d.view == v.type]
        has_ord_h = any(d.kind == "ordinate" and d.axis == ha for d in ords)
        norms = [tuple(d.extra["normal"]) for d in ords if d.kind in ("datum", "gtol", "roughness")
                 and d.extra and "normal" in d.extra and not d.extra.get("attach")]
        for d in ords:
            ex_ = d.extra or {}
            if d.kind != "linear" or d.at is not None or ex_.get("install") or ex_.get("pitch") or ex_.get("fit") \
                    or ex_.get("hubkw") or ex_.get("model_edge_points") or "deviations" in ex_:
                continue
            if d.axis == ha:
                y = _overall_horizontal_y(plan, v, y0, has_ord_h, norms)
                height = _step_pick_height(p, ha) if va == "z" else None
                if boss_u is not None and (wlo+whi)/2 >= wlo+p.thickness:
                    height = wlo+p.thickness/2
                pick_y = mid[1] if height is None else _uv_sheet(v, p.bbox, (ulo, height))[1]
                pts = [(round(x0, 2), round(pick_y, 2)), (round(x1, 2), round(pick_y, 2))]
                pos, orient = (round((x0 + x1) / 2, 2), round(y, 2)), "h"
            elif d.axis == va:
                lane = _cut_lane(plan, d.view)
                x = x0 - (22 if (-1, 0) in norms else 10 + lane)
                if lane:
                    d.extra = {**ex_, "pushed": True}
                for frame in ords:
                    if frame.kind == "gtol" and "frame_left" in (frame.extra or {}):
                        x = min(x, frame.extra["frame_left"] - 6)
                        d.extra = {**ex_, "pushed": True}
                grid_lanes = [dim.extra["sheet_pos"][0] for dim in ords if dim.axis == va
                              and dim.extra and dim.extra.get("slot_grid")]
                if grid_lanes:
                    x = min(x, min(grid_lanes) - 8)
                # The stacked deviations occupy about 8.5 mm to the left of
                # a vertical groove dimension in the printed drawing.
                for span in ords:
                    if span.axis == va and (span.extra or {}).get("groove_width_points"):
                        x = min(x, span.extra["sheet_pos"][0] - 12)
                pick_x = mid[0]
                if boss_u is not None:
                    pick_x = _uv_sheet(v, p.bbox, (boss_u, whi))[0]
                if (va == "z" and isinstance(p, ResolvedPart) and p.profile and p.profile.shape == "circle"
                        and (ex_.get("disc_thickness") or any((dim.extra or {}).get("disc_rim") for dim in ords))):
                    pick_x = x0 + (x1 - x0) * .2  # keep clear of the projected center bore
                if va == "z" and isinstance(p, ResolvedPart) and p.base_type == "extrude" and not p.bosses:
                    for pocket in p.pockets:
                        # A cut open on three sides leaves only one stock-height
                        # land. The centre of a section may be inside the relief.
                        across = {"x": "y", "y": "x"}.get(ha[-1])
                        step = open_rect_edge_step(p.bbox, pocket) if p.profile.shape == "rect" else None
                        if open_rect_pocket_axis(p.profile, pocket) != across and not (step and step[0] == across):
                            continue
                        pr = pocket["profile"].bbox2d
                        cut_lo, cut_hi = pr[:2] if ha[-1] == "x" else pr[2:]
                        if ha.startswith("-"):
                            cut_lo, cut_hi = -cut_hi, -cut_lo
                        shoulder = (ulo + cut_lo) / 2 if cut_lo - ulo >= uhi - cut_hi else (cut_hi + uhi) / 2
                        pick_x = _uv_sheet(v, p.bbox, (shoulder, wlo))[0]
                        break
                pts = [(round(pick_x, 2), round(y0, 2)), (round(pick_x, 2), round(y1, 2))]
                pos, orient = (round(x, 2), round((y0 + y1) / 2, 2)), "v"
            else:
                continue
            d.extra = {**(d.extra or {}), "sheet_pts": pts, "sheet_pos": pos, "orient": orient}
            tw = text_width(d.text, 3.5)  # 太窄（板厚等）写不进两界线之间：数字放到界线外（与 render_svg 同规则）
            if orient == "h" and tw > abs(x1 - x0) - 1:
                d.extra["text_x"] = round(max(x0, x1) + 1.5 + tw / 2, 2)
            elif orient == "v" and tw > abs(y1 - y0) - 1:
                d.extra["text_y"] = round(min(y0, y1) - 1.5 - tw / 2, 2)


def local_section_sheet(plan: "DrawingPlan", s) -> dict[str, Any] | None:
    """局部剖的 CAD 原生参数（与 render_svg 的 _draw_local 同一几何）：
    boundary = 局部区域闭合折线（图纸 mm，两条波浪线围成，上下各外扩 1 mm 保证包住轮廓），
    cut_points = 剖切面在零件顶面上的两点（模型坐标）：H 区间 [h0, h1]、深度 D = d。"""
    from ..section import _p3
    v = next((v for v in plan.views if v.type == s.view), None)
    region = (s.geometry or {}).get("region")
    if v is None or v.type not in VIEW_AXES or not region or s.bbox is None or not s.path:
        return None
    ha, va = VIEW_AXES[v.type]
    pts = [_uv_sheet(v, s.bbox, (vc(q, ha), vc(q, va))) for q in region[0]]
    ys = [y for _, y in pts]
    lo, hi = min(ys), max(ys)
    pts = [(x, y - 1 if abs(y - lo) < 1e-6 else y + 1 if abs(y - hi) < 1e-6 else y) for x, y in pts]
    out: list[tuple[float, float]] = []
    for x, y in pts:  # 去掉重复点
        q = (round(x, 2), round(y, 2))
        if not out or out[-1] != q:
            out.append(q)
    if len(out) > 1 and out[0] == out[-1]:
        out.pop()
    h0, h1, d = s.path[0]
    z = s.bbox.zmax
    return {"boundary": out, "cut_points": [_p3(s.view, h0, d, z), _p3(s.view, h1, d, z)]}


def _ordinate_nudge_retry(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """坐标值数字被别的符号引线压住（面上实体段只剩一处、基准/框格引线只能落在那个要素坐标上）：
    数字沿边线挪开 ±1.5…±6 mm（折线引线接回要素），逐个出图检查，严格变好才改。"""
    ods = [d for d in plan.dims if d.kind == "ordinate" and d.at is not None and "sheet_pos" in (d.extra or {})]
    if not ods:
        return
    from ..render_svg import render

    def bad():
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6, []
        allc = list(out["crossings"]) + [t for pr in out["collisions"] for t in pr]
        return 10 * (len(out["crossings"]) + len(out["collisions"])) + len(out.get("dash_crossings") or []), allc
    n0, hit = bad()
    if n0 == 0:
        return
    for d in ods:
        if d.text not in hit:
            continue
        ex0 = dict(d.extra)
        best = (n0, ex0)
        for dx in (1.5, -1.5, 3.0, -3.0, 4.5, -4.5, 6.0, -6.0):
            d.extra = {**ex0, "ord_nudge": dx}
            ordinate_dim_sheet(plan, p)
            n, _ = bad()
            if n < best[0]:
                best = (n, dict(d.extra))
                if n == 0:
                    break
        d.extra = best[1]
        ordinate_dim_sheet(plan, p)
        n0, hit = bad()
        if n0 == 0:
            return


def _nearest_witness(v, p: ResolvedPart, d, ha: str, va: str):
    """同一坐标上有几个普通孔时，从离数字最近的那个引线，免得引线横穿别的孔。"""
    centers = [_uv_sheet(v, p.bbox, at) + (at,) for h in p.holes if h.face == v.type and not h.slot and not h.circular
               for at in [(vc(i.xyz, ha), vc(i.xyz, va)) for i in h.instances]]
    here = _uv_sheet(v, p.bbox, d.at)
    if not any(math.dist(here, c[:2]) < 1e-6 for c in centers):
        return d.at
    k = 0 if d.axis == ha else 1  # 横向坐标的数字在视图下方，纵向的在右侧
    row = [c for c in centers if abs(c[k] - here[k]) < 1e-6]
    return (min(row, key=lambda c: c[1]) if k == 0 else max(row, key=lambda c: c[0]))[2]


def ordinate_dim_sheet(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """坐标尺寸的图纸坐标（mm），与 render_svg 的坐标尺寸带一致，供 CAD 原生坐标尺寸选边：
    extra["sheet_pts"] = [基准轮廓边上一点（横向取左边线、纵向取下边线），被标注要素边上一点（孔取圆周最近点）]，
    extra["sheet_pos"] = 数字位置（横向在视图下方、纵向在视图右侧，挤在一起的沿边线摊开），extra["orient"] = h | v。"""
    for v in plan.views:
        if v.type not in VIEW_AXES:
            continue
        ha, va = VIEW_AXES[v.type]
        (ulo, uhi), (wlo, whi) = vrange(p.bbox, ha), vrange(p.bbox, va)
        (x0, y0), (x1, y1) = _uv_sheet(v, p.bbox, (ulo, wlo)), _uv_sheet(v, p.bbox, (uhi, whi))
        mid = _uv_sheet(v, p.bbox, ((ulo + uhi) / 2, (wlo + whi) / 2))
        lay = ordinate_layout(plan, v, p.bbox)
        # SW places a whole ordinate chain at the datum's position. Clear
        # the lower section arrow and letter together, including the datum.
        section_gap = 8. if any(s.counterbore_column and s.parent == v.type for s in plan.sections) else 0.
        right_cut = any(s.parent == v.type and s.view == "front" and s.kind == "full" for s in plan.sections)
        # The untrimmed lower-left vertex does not exist on a chamfered or rounded rectangle.
        trimmed = (v.type in ("top", "bottom") and p.profile and p.profile.shape == "rect"
                   and (p.profile.data["corner_radius"] or any(f["edges"] == "outer_vertical" for f in p.finishes)))
        # A point-selected vertical edge can remove just the projected datum
        # corner. On a bottom view this can be the stock's right corner.
        cut_corner = (v.type in ("top", "bottom") and p.profile and p.profile.shape == "rect"
                      and any(abs(vc(point, ha) - ulo) < 1e-7 and abs(vc(point, va) - wlo) < 1e-7
                              and p.bbox.zmin < point[2] < p.bbox.zmax
                              for finish in p.finishes if finish["edges"] == "points"
                              for point in finish["edge_points"]))
        trimmed = trimmed or cut_corner
        if v.type in ("top", "bottom") and p.profile and p.profile.shape == "polygon":
            # A missing bounding-box corner can snap to the adjacent ordinate
            # target. Use the datum edge instead, including in a mirrored view.
            trimmed = not any(abs(vc((x, y, 0), ha) - ulo) < 1e-7 and abs(y - wlo) < 1e-7
                              for x, y in p.profile.outline)
        corner = None if trimmed else (round(x0, 2), round(y0, 2))
        for d in plan.dims:
            if d.view != v.type or d.kind != "ordinate" or d.at is None:
                continue
            arc_pick = (d.extra or {}).get("arc_pick")
            if arc_pick is None and d.axis in (ha, va):
                d.at = _nearest_witness(v, p, d, ha, va)
            px, py = _uv_sheet(v, p.bbox, d.at)
            r = next(((h.max_dia if v.type == h.face else h.drill) / 2 * v.scale for h in p.holes for i in h.instances
                      if not h.slot and abs(vc(i.xyz, ha) - d.at[0]) < 1e-6 and abs(vc(i.xyz, va) - d.at[1]) < 1e-6), 0.0)
            if not r and v.type == "top":
                r = next((feature["profile"].data["diameter"] / 2 * v.scale for feature in [*p.pockets, *p.bosses]
                          if feature["face"] in ("top", "bottom") and feature["profile"].shape == "circle"
                          and math.dist(_project(v, p, (*feature["profile"].data["center"], p.bbox.zmax)), (px, py)) < 1e-6),
                         0.0)
            if d.axis == ha:
                pts = [(x0, mid[1]), (px, py + r)]  # 圆周最上点；r=0 时要素点本身就在边上
                line = min(y0 - 6.5, y0 - 4.5 - text_width(d.text, ORD_H) / 2)
                pos, orient = (lay.get(id(d), px), line - section_gap), "h"
            elif d.axis == va:
                pts = [(mid[0], y0), (px + r, py)]
                pos, orient = (x1 + (15 if right_cut else 5), lay.get(id(d), py)), "v"
            else:
                continue
            if arc_pick is not None:
                pts[1] = _uv_sheet(v, p.bbox, arc_pick)
            d.extra = {**(d.extra or {}), "sheet_pts": [(round(a, 2), round(b, 2)) for a, b in pts],
                       "sheet_pos": (round(pos[0], 2), round(pos[1], 2)), "orient": orient,
                       "ordinate_datum_corner": corner, "ordinate_arc": bool(r or arc_pick)}
            if d.value == 0 and (cut_corner or _polygon_side_span(p, v.type, d.axis)):
                d.extra["extent_datum"] = True
            if d.extra.get("slot_center"):
                d.extra["slot_center_on_sheet"] = (round(px, 2), round(py, 2))


def baseline_dim_positions(plan: DrawingPlan) -> dict[str, tuple[float, float]]:
    """Place stacked distance dimensions that express the plan's ordinate offsets."""
    width, height = plan.sheet_size
    frame = (5, 5, width - 5, height - 5)
    reserved = [(width - 185, 5, width - 5, 61)]
    if plan.notes:
        x, y = notes_origin(plan)
        reserved.append((x, y - 2, x + max(text_width(n, 3.5) for n in plan.notes), y + 5 * len(plan.notes)))

    for d in plan.dims:
        ex = d.extra or {}
        if d.kind == "linear" and ex.get("sheet_pts") and ex.get("sheet_pos"):
            points, (x, y) = ex["sheet_pts"], ex["sheet_pos"]
            axis = 0 if ex.get("orient") == "h" else 1
            start, end = sorted(p[axis] for p in points)
            half = text_width(d.text, 3.5) / 2
            if axis == 0:
                cx = ex.get("text_x", x)
                reserved.append((min(start, cx - half), y - 1, max(end, cx + half), y + 4))
            else:
                cy = ex.get("text_y", y)
                reserved.append((x - 4, min(start, cy - half), x + 1, max(end, cy + half)))
        elif ex.get("label"):
            label = ex["label"]
            tx, ty = label["text_at"]
            end = tx + label["dir"] * text_width(d.text, 3.5)
            reserved.append((min(tx, end), ty - 2, max(tx, end), ty + 4))

    positions = {}
    for view in plan.views:
        box = _view_box(view)
        if view.type not in VIEW_AXES or box is None:
            continue
        x0, y0, x1, y1 = box
        obstacles = reserved + [other for v in plan.views if v is not view and (other := _view_box(v))]
        for axis, name in enumerate(VIEW_AXES[view.type]):
            offsets = sorted((d for d in plan.dims if d.view == view.type and d.kind == "ordinate"
                              and d.axis == name and d.value > 0), key=lambda d: d.value)
            # Keep the shorter dimensions nearest the part and leave room for their text.
            space = y0 - frame[1] if axis == 0 else frame[2] - x1
            lanes = iter(6.5 + 9 * i for i in range(max(0, int((space - 12) // 9) + 1)))
            origin = (x0, y0)[axis]
            for d in offsets:
                length = d.value * view.scale
                mid = origin + length / 2
                half = max(length / 2, text_width(d.text, 3.5) / 2 + 1)
                for offset in lanes:
                    if axis == 0:
                        x, y = mid, y0 - offset
                        box = (x - half, y - 7, x + half, y + 1)
                    else:
                        x, y = x1 + offset, mid
                        box = (x - 1, y - half, x + 7, y + half)
                    if (frame[0] <= box[0] and frame[1] <= box[1] and box[2] <= frame[2] and box[3] <= frame[3]
                            and not any(_box_hit(box, other) > 0 for other in obstacles)):
                        positions[d.ref] = (round(x, 2), round(y, 2))
                        obstacles.append(box)
                        reserved.append(box)
                        break
    return positions


def radial_dim_positions(plan: DrawingPlan, bbox: Box,
                         baselines: dict[str, tuple[float, float]]) -> dict[str, tuple[float, float]]:
    """Place inline radial dimensions with text rotated along their straight leaders."""
    width, height = plan.sheet_size
    frame = (5, 5, width - 5, height - 5)
    views = {v.type: v for v in plan.views}
    outlines = {v.type: _view_box(v) for v in plan.views}
    text_boxes = [(width - 185, 5, width - 5, 61)]
    if plan.notes:
        x, y = notes_origin(plan)
        text_boxes.append((x, y - 2, x + max(text_width(n, 3.5) for n in plan.notes), y + 5 * len(plan.notes)))
    lines = []

    def contains(box, p):
        return box[0] <= p[0] <= box[2] and box[1] <= p[1] <= box[3]

    for d in plan.dims:
        ex = d.extra or {}
        pos = baselines.get(d.ref) or ex.get("sheet_pos")
        if pos is None or d.kind not in {"linear", "ordinate"} or d.value <= 0:
            continue
        x, y = pos
        half = text_width(d.text, 6) / 2 + 1
        if ex.get("orient") == "h":
            text_boxes.append((x - half, y - 6, x + half, y + 2))
        else:
            text_boxes.append((x - 2, y - half, x + 6, y + half))

    positions = {}
    for d in plan.dims:
        label = (d.extra or {}).get("label")
        if d.kind not in {"radius", "callout"} or not label or d.view not in VIEW_AXES:
            continue
        outline = outlines[d.view]
        anchor = _uv_sheet(views[d.view], bbox, d.at)
        if d.ref == "corner_radius":
            r = d.value * views[d.view].scale
            anchor = (outline[2] - r, outline[3] - r)
        ax, ay = anchor
        half = text_width(d.text, 6) / 2 + 1
        tx, ty = label["text_at"]
        preferred = (tx + label["dir"] * half, ty)
        if d.ref == "corner_radius":
            preferred = (ax + half + 7, ay + half + 7)
        candidates = [preferred]
        for radius in (half + 10, half + 18, half + 27, half + 37):
            for degrees in (45, 135, 25, 155, 65, 115, -45, -135, 0, 180):
                angle = math.radians(degrees)
                candidates.append((ax + radius * math.cos(angle), ay + radius * math.sin(angle) + 5))
        other_views = [box for t, box in outlines.items() if t != d.view and box is not None]
        for x, y in candidates:
            # The native dimension line sits below the nominal text position.
            dx, dy = x - ax, y - 5 - ay
            length = math.hypot(dx, dy)
            if length < half + 6:
                continue
            ux, uy = dx / length, dy / length
            bx, by = half * abs(ux) + 4 * abs(uy), half * abs(uy) + 4 * abs(ux)
            box = (x - bx, y - 3 - by, x + bx, y - 3 + by)
            end = (x + half * ux, y - 5 + half * uy)
            if not contains(frame, box[:2]) or not contains(frame, box[2:]):
                continue
            if (_box_hit(box, outline) and not (contains(outline, box[:2]) and contains(outline, box[2:]))
                    or any(_box_hit(box, b) or _seg_box(anchor, end, b) for b in [*text_boxes, *other_views])
                    or any(_seg_cross(p, q, anchor, end) or _seg_box(p, q, box) for p, q in lines)):
                continue
            positions[d.ref] = (round(x, 2), round(y, 2))
            text_boxes.append(box)
            lines.append((anchor, end))
            break
    return positions
