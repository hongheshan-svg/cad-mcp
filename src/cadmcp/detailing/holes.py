"""孔标注：节距尺寸、孔表、剖面内孔粗糙度、剖切规划。"""
from __future__ import annotations

import math
import re
from typing import Any

from ..errors import CadError, SPEC_INVALID
from ..ir.drawing import DrawingSpec
from ..ir.resolve import ResolvedPart
from .base import Dim, DrawingPlan, HOLE_FACE_VIEWS, hole_view, vc, VIEW_AXES, _view_box, ViewPlan, vrange
from .notes import with_deviations
from .geometry import leader_segments, _seg_box, text_width, _uv_sheet
from .sheet_space import HOLE_TABLE_MIN, HOLE_TABLE_ORD


def _regular_row(h, ha: str, va: str):
    """一组孔是否为等距一排（≥3 个、同一行/列、节距相等）：返回 (排列方向轴, 个数, 节距, 首孔) 或 None。"""
    if len(h.instances) < 3 or h.slot:
        return None
    for along, across in ((ha, va), (va, ha)):
        if len({round(vc(i.xyz, across), 3) for i in h.instances}) != 1:
            continue
        ins = sorted(h.instances, key=lambda i: vc(i.xyz, along))
        gaps = [round(vc(b.xyz, along) - vc(a.xyz, along), 3) for a, b in zip(ins, ins[1:])]
        if gaps[0] > 0 and all(abs(g - gaps[0]) < 1e-3 for g in gaps):
            return along, len(ins), gaps[0], ins[0]
    return None


# SW places the letter about 13 mm outside the top view, in the normal
# 10 mm overall dimension lane. Shift both vertical chains together.
_CUT_LANE_MM = 10.


def _cut_lane(plan, view):
    return _CUT_LANE_MM if view == "top" and any(
        s.parent == view and s.view == "front" and s.kind != "local" for s in plan.sections) else 0.


def pitch_dim_sheet(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """等距孔节距尺寸的图纸坐标：尺寸界线引自首、末孔（孔圆周上远离尺寸线的点，CAD 选到圆按圆心标注），
    横排标在视图上方，竖排标在视图左侧总体尺寸之外。"""
    vmap = {v.type: v for v in plan.views}
    for d in plan.dims:
        if not (d.extra or {}).get("pitch") or d.view not in vmap:
            continue
        v = vmap[d.view]
        h = next(h for h in p.holes if h.name == d.ref[:-len(".pitch")])
        ha, va = VIEW_AXES[d.view]
        ins = sorted(h.instances, key=lambda i: vc(i.xyz, d.axis))
        a_, b_ = (_uv_sheet(v, p.bbox, (vc(i.xyz, ha), vc(i.xyz, va))) for i in (ins[0], ins[-1]))
        # On the exit face the larger recess is a hidden circle. Its projected
        # edge may coincide with the outside wall or an open shoulder.
        reverse_recess = h.through and (h.cbore or h.csink) and d.view == HOLE_FACE_VIEWS[h.face][-1]
        r = (h.drill if reverse_recess else h.max_dia) / 2 * v.scale
        cx, cy = v.origin_on_sheet
        w, hh = v.size_mm
        if d.axis == ha:
            pts = [(round(a_[0], 2), round(a_[1] + r, 2)), (round(b_[0], 2), round(b_[1] + r, 2))]
            pos, orient = (round((a_[0] + b_[0]) / 2, 2), round(cy + hh / 2 + 8, 2)), "h"
        else:
            pts = [(round(a_[0] - r, 2), round(a_[1], 2)), (round(b_[0] - r, 2), round(b_[1], 2))]
            pos, orient = (round(cx - w / 2 - 22 - _cut_lane(plan, v.type), 2), round((a_[1] + b_[1]) / 2, 2)), "v"
        d.extra = {**d.extra, "sheet_pts": pts, "sheet_pos": pos, "orient": orient}


def _space_disc_tags(tags, rims, center, radius, hidden):
    """Keep identifiers off nearby holes, disc axes and each other in sheet mm."""
    boxes = []
    cx, cy = center
    for tag, (x, y, r) in zip(tags, rims, strict=True):
        w, h = .8 * len(tag.text), 1.6
        angle = math.atan2(y - cy, x - cx)
        central = math.hypot(x - cx, y - cy) < .001
        choices = []
        if central and math.hypot(2*w+.2, 2*h+.2) < r-.1:
            choices.append((cx+w+.2, cy+h+.2))
        for extra in (0., 1., 2.):
            for turn in (0, 30, -30, 60, -60, 90, -90, 120, -120, 150, -150, 180):
                dx, dy = math.cos(angle + math.radians(turn)), math.sin(angle + math.radians(turn))
                distance = r + .6 + w * abs(dx) + h * abs(dy) + extra
                choices.append((x + dx * distance, y + dy * distance))
        for a, b in choices:
            if not central and (abs(a-cx) < w+.3 or abs(b-cy) < h+.3):
                continue
            if math.hypot(abs(a-cx)+w, abs(b-cy)+h) > radius-.4:
                continue
            if any(abs(a-u) < w+width+.4 and abs(b-v) < 2*h+.4 for u, v, width in boxes):
                continue
            if any(math.hypot(max(abs(a-u)-w, 0), max(abs(b-v)-h, 0)) < size+.35
                   for u, v, size in rims + hidden if not (central and (u, v) == (x, y))):
                continue
            tag.extra["label_center"] = (round(a, 2), round(b, 2))
            boxes.append((a, b, w))
            break


def _hole_table(dims: list[Dim], p: ResolvedPart, views: list[ViewPlan], spec: DrawingSpec,
                table_view: str | None, slot_ordinates: set[str]):
    """孔表：每组孔一个字母、每孔一个编号（A1…），坐标相对视图左下角基准；该视图的坐标尺寸与孔标注由孔表代替。
    直接修改 dims；返回 (行, 视图)。"""
    if spec.hole_table is False:
        return [], ""
    vtypes = {v.type for v in views}
    by_view: dict[str, list] = {}
    for h in p.holes:
        v = table_view if h.name in spec.hole_table_opposite_groups else hole_view(h.face, vtypes)
        if v in VIEW_AXES and not h.slot:
            by_view.setdefault(v, []).append(h)
    if not by_view:
        return [], ""
    view = table_view or max(by_view, key=lambda v: sum(len(h.instances) for h in by_view[v]))
    holes = by_view[view]
    ha0, va0 = VIEW_AXES[view]
    # 等距一排的孔组已用 n×p 节距尺寸表达，不计入孔表触发条件
    n = sum(len(h.instances) for h in holes if h.circular or _regular_row(h, ha0, va0) is None)
    ords = [d for d in dims if d.view == view and d.kind == "ordinate"]
    many_ord = max((sum(1 for d in ords if d.axis == ax) for ax in VIEW_AXES[view]), default=0) > HOLE_TABLE_ORD
    if spec.hole_table == "auto" and n < HOLE_TABLE_MIN and not many_ord:
        return [], ""
    ha, va = VIEW_AXES[view]
    b = p.bbox
    o = (vrange(b, ha)[0], vrange(b, va)[0])
    vp = next(v for v in views if v.type == view)
    rows: list[dict[str, Any]] = []
    tags: list[Dim] = []
    rims = []
    names = {h.name for h in holes}
    # A leader on another view (e.g. chamfer C1) must never double as a
    # hole tag. Keep the group prefix alphabetic so AA1 cannot alias A11.
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ"
    reserved = {m[1] for d in dims if (m := re.fullmatch(r"([A-Z]+)[0-9]+", d.text or ""))}
    group = 0
    for h in holes:
        while True:
            group += 1
            index, letter = group, ""
            while index:
                index, digit = divmod(index - 1, len(alphabet))
                letter = alphabet[digit] + letter
            if letter not in reserved:
                break
        insts = sorted(h.instances, key=lambda i: (round(vc(i.xyz, ha), 3), round(vc(i.xyz, va), 3)))
        size = re.sub(r"^\d+×", "", h.callout).replace(" 均布", "")
        if spec.fit_deviations:
            size = with_deviations(size)
        # A table replaces the individual leaders, including their machining side.
        if (h.cbore or h.csink) and view == HOLE_FACE_VIEWS[h.face][-1]:
            size += "（背面）"
        for k, inst in enumerate(insts, 1):
            u, w = vc(inst.xyz, ha), vc(inst.xyz, va)
            tag = f"{letter}{k}"
            rows.append({"tag": tag, "x": round(u - o[0], 2), "y": round(w - o[1], 2), "size": size,
                         "group": h.name, "index": inst.index + 1})
            sx, sy = _uv_sheet(vp, b, (u, w))
            rims.append((sx, sy, h.max_dia / 2 * vp.scale))
            off = h.max_dia / 2 * vp.scale * 0.75
            tags.append(Dim(view, "tag", None, None, tag, f"tag:{tag}", (u, w),
                            {"sheet_at": (round(sx + off + 0.6, 2), round(sy + off + 0.4, 2))}))
    # Slot centers are absent from the table. Keep their ordinate chains
    # and zero datums even when a shared coordinate uses a round hole pick.
    slot_axes = {d.axis for d in ords if d.ref in slot_ordinates}
    replaced = {d.ref for d in ords if d.ref not in slot_ordinates
                and not (d.value == 0 and d.axis in slot_axes)}
    dims[:] = [d for d in dims if not (d.view == view and (d.ref in replaced or d.ref in names
                                                        or d.ref.rsplit(".", 1)[0] in names and d.ref.endswith((".pcd", ".pitch"))))]
    if p.profile and p.profile.shape == "circle" and view in ("top", "bottom"):
        hidden = [(*_uv_sheet(vp, b, (vc(i.xyz, ha), vc(i.xyz, va))), h.max_dia / 2 * vp.scale)
                  for h in p.holes if h.name not in names and h.face in ("top", "bottom") for i in h.instances]
        _space_disc_tags(tags, rims, vp.origin_on_sheet, p.profile.data["diameter"] / 2 * vp.scale, hidden)
    if p.profile and p.profile.shape == "rect" and view in ("top", "bottom") and not vp.breaks:
        # Move tags clear of the centre marks on complete, sparse two-row
        # grids. Include room for the extra digit in A10 through A99.
        columns = sorted({round(x, 3) for x, _, _ in rims})
        levels = sorted({round(y, 3) for _, y, _ in rims})
        left, bottom, right, top = _view_box(vp)
        extra = 2 if len(rims) >= 10 else 0
        clear_grid = (4 <= len(rims) <= 99 and len(holes) == len(p.holes) == 1
                      and len(levels) == 2 and 2*len(columns) == len(rims)
                      and len({(round(x, 3), round(y, 3)) for x, y, _ in rims}) == len(rims)
                      and all(bx-ax >= 2*(rims[0][2]+10+extra) for ax, bx in zip(columns, columns[1:]))
                      and levels[1] - levels[0] >= 2*rims[0][2] + 8
                      and all(left < x < right and bottom+5 <= y <= top-5 for x, y, _ in rims))
        for dim, rim in zip(tags, rims, strict=True):
            dim.extra["hole_rim_mm"] = rim
            if clear_grid:
                x, y, radius = rim
                # Reserve the full rightward text width on the inner side as well.
                start = x + radius + 4.5 if x + radius + 10 + extra <= right else x - radius - 8 - extra
                dim.extra["sheet_at"] = (round(start, 2), round(y + 3.5, 2))
    dims += tags
    dims.append(Dim(view, "origin", None, None, "X0 Y0", f"origin:{view}", o,
                    {"sheet_at": tuple(round(c, 2) for c in _uv_sheet(vp, b, o))}))
    return rows, view


def retain_hole_table_tags(plan: DrawingPlan, original: dict[tuple[str, int], str]) -> None:
    """Keep manufacturing hole IDs when positions cross the original sort order."""
    from ..errors import CAPABILITY_UNSUPPORTED, CadError

    rows = {(row["group"], row["index"]): row for row in plan.hole_table}
    if original.keys() != rows.keys() or len(original) != len(set(original.values())):
        raise CadError(CAPABILITY_UNSUPPORTED, "the revised hole table must cover the original set of holes")
    renamed = {rows[key]["tag"]: label for key, label in original.items()}
    for key, label in original.items():
        rows[key]["tag"] = label
    plan.hole_table[:] = [rows[key] for key in original]
    for dim in plan.dims:
        if dim.kind == "tag" and dim.view == plan.hole_table_view:
            dim.text = renamed[dim.text]
            dim.ref = f"tag:{dim.text}"


def _hole_ra_to_section(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """孔壁表面结构：孔被全剖/阶梯剖视图剖开且孔径够放符号时，改标在剖视图的孔壁上
    （符号在孔腔内、尖端触孔壁，GB/T 131 常规注法），不再挤在孔所在面视图的孔旁。"""
    from ..section import AX, FRAME, hole_profile
    vscale = {v.type: v.scale for v in plan.views}
    for sec in plan.sections:
        if sec.kind not in ("full", "step") or sec.view not in VIEW_AXES:
            continue
        hi_, di_ = AX[FRAME[sec.view][0]], AX[FRAME[sec.view][1]]
        ha, va = VIEW_AXES[sec.view]
        for d in plan.dims:
            if d.kind != "roughness" or not d.ref.startswith("ra:hole:"):
                continue
            h = next((x for x in p.holes if x.name == d.ref[len("ra:hole:"):]), None)
            if h is None or h.slot or h.face not in ("top", "bottom"):
                continue
            r = h.drill / 2
            cut = [(abs(i.xyz[di_] - d_), i, d_) for i in h.instances for h0, h1, d_ in sec.path
                   if h0 - 1e-6 <= i.xyz[hi_] <= h1 + 1e-6 and abs(i.xyz[di_] - d_) < r * 0.5]
            if not cut:
                continue
            dist, inst, dcut = min(cut, key=lambda c: c[0])
            half = math.sqrt(r * r - dist * dist)
            # 孔腔半宽（孔壁 → 孔轴线）要放得下 √ 与 Ra 文字（引线 ≥ 3.5）：否则文字跨孔轴线（点画线），留在孔所在面的视图
            if half * vscale.get(sec.view, 1.0) - 8.0 - len(d.text) * 2.0 < 3.5:
                continue
            prof = hole_profile(h)
            depths = [dd for dd, rr in prof if abs(rr - r) < 1e-6]
            lo_d, hi_d = (min(depths), max(depths)) if depths else (0.0, h.depth)
            for pk in p.pockets:  # 孔穿进对面的型腔：孔壁只到型腔底
                if pk["face"] != h.face and pk["face"] in ("top", "bottom") and not pk.get("through"):
                    u0, u1, v0, v1 = pk["profile"].bbox2d
                    if u0 <= inst.xyz[0] <= u1 and v0 <= inst.xyz[1] <= v1:
                        hi_d = min(hi_d, (p.bbox.zmax - p.bbox.zmin) - pk["depth"])
            if (hi_d - lo_d) * vscale.get(sec.view, 1.0) < 12:  # 孔壁太矮放不下符号（√ 高 8.4 + 文字）
                continue
            zmid_depth = (lo_d + hi_d) / 2
            walls = []
            for sgn in (-1, 1):
                q = list(inst.xyz)
                q[hi_] += sgn * half
                q[di_] = dcut
                q[2] += -inst.normal[2] * zmid_depth
                walls.append((vc(tuple(q), ha), vc(tuple(q), va)))
            u, w = min(walls)
            d.view, d.at = sec.view, (round(u, 6), round(w, 6))
            d.extra = {**(d.extra or {}), "normal": (1, 0), "in_section": sec.label}
            # 孔轴线（细点画线）在孔腔正中：引线缩短到 Ra 文字末端（尖端 + 引线 + 7 + 字宽）不越过轴线
            d.extra["reach"] = round(min(8.0, half * vscale.get(sec.view, 1.0) - 8.0 - len(d.text) * 2.0), 2)


def _hole_ra_section_leader(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """孔壁 Ra 留在孔所在面的视图（剖视图孔腔放不下符号）但出图检查仍压线压字（端视图挤：分布圆、剖切符号…）时，
    改在剖视图上用带箭头的引线指孔壁（GB/T 131：符号立在引线的水平折线上）：引线从孔壁 60° 穿过孔腔伸出端面，
    折线在端面外。候选（孔壁左/右 × 深度 1/2、1/3、2/3 × 上/下端面 × 伸出 4/7/10 mm）逐个出图检查，取冲突最少的
    （不比原位置好则不动）。结果同齿面引线 Ra：extra["leader_pts"/"leader_segs"]，sheet_at = 符号尖端。"""
    from ..render_svg import render
    from ..section import AX, FRAME, hole_profile
    vmap = {v.type: v for v in plan.views}

    def bad(text=None) -> int:
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6
        allc = out["crossings"] + out["collisions"]
        dash = out.get("dash_crossings") or []
        if text is not None and not any(text in (c if isinstance(c, str) else " ".join(map(str, c))) for c in allc + dash):
            return 0
        return 10 * len(allc) + len(dash)
    for d in plan.dims:
        if d.kind != "roughness" or not d.ref.startswith("ra:hole:") or (d.extra or {}).get("in_section"):
            continue
        h = next((x for x in p.holes if x.name == d.ref[len("ra:hole:"):]), None)
        if h is None or h.slot or h.face not in ("top", "bottom"):
            continue
        sec = next((s_ for s_ in plan.sections if s_.kind in ("full", "step") and s_.view in vmap
                    and s_.view in VIEW_AXES), None)
        if sec is None:
            continue
        # 端视图上孔壁 Ra 水平引出、符号落到视图轮廓之外：引线沿孔的中心线穿过外形和剖切符号（出图检查不计线线重合），也改
        fv_ = vmap.get(d.view)
        sp_ = (d.extra or {}).get("sheet_pos")
        long_ = fv_ is not None and abs((d.extra or {}).get("normal", (0, 1))[0]) == 1 and sp_ is not None \
            and (not (fv_.origin_on_sheet[0] - fv_.size_mm[0] / 2 - 1 < sp_[0] < fv_.origin_on_sheet[0] + fv_.size_mm[0] / 2 + 1)
                 or (d.extra or {}).get("reach", 0.0) > 15.0)  # 或引线沿中心线拉得很长（穿过型腔虚线等）
        if bad(d.text) == 0 and not long_:
            continue
        v = vmap[sec.view]
        sc = v.scale
        hi_, di_ = AX[FRAME[sec.view][0]], AX[FRAME[sec.view][1]]
        ha, va = VIEW_AXES[sec.view]
        r = h.drill / 2
        cut = [(abs(i.xyz[di_] - d_), i, d_) for i in h.instances for h0, h1, d_ in sec.path
               if h0 - 1e-6 <= i.xyz[hi_] <= h1 + 1e-6 and abs(i.xyz[di_] - d_) < r * 0.5]
        if not cut:
            continue
        dist, inst, dcut = min(cut, key=lambda c: c[0])
        half = math.sqrt(r * r - dist * dist)
        depths = [dd for dd, rr in hole_profile(h) if abs(rr - r) < 1e-6]
        lo_d, hi_d = (min(depths), max(depths)) if depths else (0.0, h.depth)
        T_ = p.bbox.zmax - p.bbox.zmin
        for pk in p.pockets:  # 孔口/孔底一侧的型腔罩住孔：孔壁只在型腔以外的深度上（深度从孔口端面量）
            pr = pk["profile"]
            if pk["face"] not in ("top", "bottom") or pr.shape not in ("rect", "circle"):
                continue
            u0, u1, w0, w1 = pr.bbox2d
            if not (u0 <= inst.xyz[0] - r and inst.xyz[0] + r <= u1 and w0 <= inst.xyz[1] - r and inst.xyz[1] + r <= w1):
                continue
            dep = T_ if pk.get("through") else pk["depth"]
            if pk["face"] == h.face:
                lo_d = max(lo_d, dep)
            else:
                hi_d = min(hi_d, T_ - dep)
        if (hi_d - lo_d) * sc < 4:
            continue

        def sheet(sgn, depth):
            q = list(inst.xyz)
            q[hi_] += sgn * half
            q[di_] = dcut
            q[2] += -inst.normal[2] * depth
            return _uv_sheet(v, p.bbox, (vc(tuple(q), ha), vc(tuple(q), va))), (vc(tuple(q), ha), vc(tuple(q), va))
        y_top = _uv_sheet(v, p.bbox, (0.0, vrange(p.bbox, va)[1]))[1]
        y_bot = _uv_sheet(v, p.bbox, (0.0, vrange(p.bbox, va)[0]))[1]
        orig = (d.view, d.at, dict(d.extra))
        best = (bad() + (5 if long_ else 0), orig)
        w_sym = 8.0 + len(d.text) * 2.0
        tcx, tcy = v.origin_on_sheet[0], v.origin_on_sheet[1] + v.size_mm[1] / 2 + 5  # 剖视标题 "A-A"（预览/CAD 同位）
        ttw = text_width(f"{sec.label}-{sec.label}", 5) / 2
        tbox = (tcx - ttw - 1.5, tcy - 1.5, tcx + ttw + 1.5, tcy + 5 + 1.5)
        cands = []
        busy = [tbox]  # 视图的尺寸文字/尺寸线（规划层图纸坐标）：符号外框不压
        for o in plan.dims:
            ex_ = o.extra or {}
            if o.view == sec.view and o.kind == "linear" and "sheet_pos" in ex_ and "sheet_pts" in ex_:
                (xa_, ya_), (xb_, yb_) = ex_["sheet_pts"]
                px_, py_ = ex_["sheet_pos"]
                if ex_.get("orient") == "h":
                    busy.append((min(xa_, xb_) - 1, py_ - 1, max(xa_, xb_) + 1, py_ + 5))
                else:
                    busy.append((px_ - 5, min(ya_, yb_) - 1, px_ + 1, max(ya_, yb_) + 1))
        # k_ = 引线水平/竖直比（60°、45°、30° 斜线）：标题正压在孔上方时，平一些的引线在孔腔里横走过标题
        for k_, t, sgn in [(k_, t, sgn) for k_ in (0.577, 1.0, 1.732) for t in (0.5, 0.35, 0.65, 0.8) for sgn in (-1, 1)]:
            (ax, ay), at_m = sheet(sgn, lo_d + t * (hi_d - lo_d))
            xo = _uv_sheet(v, p.bbox, (vc(tuple(inst.xyz), ha), 0.0))[0]
            g = 1 if xo > ax else -1  # 引线朝孔腔一侧（孔轴线方向），从上端面伸出（下方是总体尺寸带）
            if (y_top - ay) * k_ > 2 * half * sc - 0.6:  # 出端面前引线就撞上对面孔壁
                continue
            for e in (4.0, 7.0, 10.0, 13.0):
                ye = y_top + e
                bx = ax + g * (ye - ay) * k_
                cx_ = bx + g * 6.5  # 水平折线只托住 √（同齿面引线 Ra）
                vx = bx + 2.5 if g > 0 else bx - 4.0
                sb = (vx - 4.5, ye, vx + w_sym, ye + 9.5)  # 符号外框
                if any(sb[0] < b_[2] and b_[0] < sb[2] and sb[1] < b_[3] and b_[1] < sb[3] for b_ in busy):
                    continue  # 贴着/压着剖视标题、尺寸
                if any(_seg_box((ax, ay), (bx, ye), b_) for b_ in busy):
                    continue  # 引线穿过标题/尺寸文字
                cands.append((at_m, {"leader_pts": [(round(ax, 2), round(ay, 2)), (round(bx, 2), round(ye, 2)),
                                                    (round(cx_, 2), round(ye, 2))],
                                     "sheet_at": (round(vx, 2), round(ye, 2)), "sheet_pos": (round(vx, 2), round(ye, 2))}))
        base = {k: v_ for k, v_ in orig[2].items() if k not in ("sheet_at", "sheet_pos", "reach", "ext_pts", "on_dim",
                                                               "leader_pts", "leader_segs", "rot")}
        for at_m, c in cands:
            d.view, d.at = sec.view, (round(at_m[0], 6), round(at_m[1], 6))
            d.extra = {**base, **c, "normal": (0, 1), "in_section": sec.label}
            n = bad()
            if n < best[0]:
                best = (n, (d.view, d.at, dict(d.extra)))
                if n == 0:
                    break
        d.view, d.at, d.extra = best[1]
        if "leader_pts" in d.extra:
            d.extra = {**d.extra, "leader_segs": leader_segments(d.extra["leader_pts"])}


def _plan_sections(plan: "DrawingPlan", spec: DrawingSpec, p: ResolvedPart) -> None:
    """剖视图：auto 时有内部结构就把主视图画成全剖/阶梯剖；逐个指定时按指定。剖视图替代原视图位置并标 X-X。"""
    from .. import section as sx
    if p.base_type != "extrude" or p.profile is None:
        return
    vt = {v.type for v in plan.views}
    if isinstance(spec.sections, list) and any(sp.view == "top" for sp in spec.sections):
        if len(spec.sections) != 1 or not {"front", "top"} <= vt or plan.hole_table:
            raise CadError(SPEC_INVALID, "独立侧孔剖视需要主视图和俯视图，不能与其他剖视或孔表共用")
        front = next(v for v in plan.views if v.type == "front")
        x = front.origin_on_sheet[0]
        w, h = (p.bbox.xmax - p.bbox.xmin) * front.scale, (p.bbox.ymax - p.bbox.ymin) * front.scale
        boxes = filter(None, map(_view_box, plan.views))
        low = min(y0 for x0, y0, x1, _ in boxes if x0 < x + w / 2 + 10 and x1 > x - w / 2 - 10)
        center = (x, low - 55 - h / 2)
        if center[1] - h / 2 < 25 or x + w / 2 > plan.sheet_size[0] - 200:
            raise CadError(SPEC_INVALID, "俯向全剖与图框或标题栏间距不足，请放大图幅或降低比例")
        sp = spec.sections[0]
        reserved = {tag["name"].upper() for tag in p.datums}
        label = sp.label if sp.label is not None else next((c for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if c not in reserved), "")
        try:
            plan.sections = [sx.side_hole_section(p, sp, label, front, center)]
        except ValueError as exc:
            raise CadError(SPEC_INVALID, str(exc)) from exc
        return
    if spec.sections == "none":
        plan.section_skipped = sx.needs_section(p)
        return
    secs = []
    if spec.sections == "auto":
        if {"front", "top"} <= vt:
            s = sx.auto_section(p)
            if "left" in vt and s and s.kind == "local":
                s = sx.counterbore_column_section(p) or s
            if s:
                secs.append(s)
    else:
        for i, sp in enumerate(spec.sections):
            if sp.view not in vt or ("top" not in vt and sp.kind != "local"):
                raise CadError(SPEC_INVALID, f"section {i}: drawing needs views {sp.view!r} and 'top'",
                               hint="剖切线画在俯视图上，剖视图替代主视图/左视图；在 views 中加入它们")
            try:
                secs.append(sx.explicit_section(p, sp, sp.label or "ABCDEFGH"[i]))
            except ValueError as e:
                raise CadError(SPEC_INVALID, f"section {i}: {e}", hint='例：{"kind": "local", "through": ["M8"]}') from e
    n_local = 0
    for s in secs:
        # A left section projected from the top is aligned to the top row
        # and has Z horizontal. Use an intact front parent to keep Z vertical
        # and the cut in the same row as the planned left view.
        if (s.view == "left" and s.kind == "full" and "front" in vt
                and not any(other.view == "front" for other in secs)):
            s.parent = "front"
        if s.kind == "local":  # 局部剖不用字母
            n_local += 1
            s.label = f"局部{n_local}"
            s.wave_amp = 1.0 / next(v.scale for v in plan.views if v.type == s.view)
        s.geometry = sx.geometry(p, s)
        s.pointed_slot_cut = (s.kind == "full" and s.view == "left" and s.parent == "front"
                              and bool(s.geometry.get("pointed_slots")))
        s.cut_points = sx.cut_line(p, s, next((v.scale for v in plan.views if v.type == s.parent), 1.0))
        s.bbox = p.bbox
        for v in plan.views:
            if v.type == s.view and s.kind != "local":
                v.label = f"{s.label}-{s.label}"
                if s.counterbore_column or s.pointed_slot_cut:
                    s.center = v.origin_on_sheet
    plan.sections = secs


def _pocket_ra_to_section(plan: "DrawingPlan", part: ResolvedPart) -> None:
    from ..section import floor_surface_point

    sections = [section for section in plan.sections if section.kind in {"full", "step"}]
    if not sections:
        return
    pockets = {pocket["name"]: pocket for pocket in part.pockets}
    for dim in plan.dims:
        if dim.kind != "roughness" or not dim.ref.startswith("ra:pocket:"):
            continue
        pocket = pockets[dim.ref.removeprefix("ra:pocket:")]
        for section in sections:
            if point := floor_surface_point(part, pocket, section):
                break
        else:
            raise CadError(SPEC_INVALID, f"{dim.ref}: the drawing sections do not expose this pocket floor",
                           hint="将剖切线移到实际切开该槽底的位置")
        dim.view = section.view
        dim.at = tuple(vc(point, axis) for axis in VIEW_AXES[section.view])
        dim.extra = {**(dim.extra or {}), "in_section": section.label, "pocket_floor_point": point}
