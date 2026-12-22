"""精度标注：基准、粗糙度、形位公差在面上的落点。"""
from __future__ import annotations

import math

from ..ir.resolve import Box, ResolvedPart
from .base import Dim, hole_view, vc, VIEW_AXES, ViewPlan, vrange
from .shaft_common import _lay_x0, _shaft_dia_label, unbreak_z
from .shaft_placement import (
    _bore_anchor, shaft_bottom_obstacles, shaft_datum_frac, shaft_dia_overflow, shaft_dia_z, shaft_gtol_fracs,
    shaft_gtol_layout, shaft_top_obstacles, shoulder_gtol_geom,)


# ---------------- 精度标注（基准、几何公差、粗糙度） ----------------
FACE_N3 = {"top": (0, 0, 1), "bottom": (0, 0, -1), "front": (0, -1, 0), "back": (0, 1, 0),
           "left": (-1, 0, 0), "right": (1, 0, 0)}
_SLOT = {"datum": 0.22, "roughness": 0.5, "gtol": 0.78}  # 同一面上三类符号沿边错开
OPPOSITE = {"top": "bottom", "bottom": "top", "front": "back", "back": "front", "left": "right", "right": "left"}


def _face_gaps(face: str, p: ResolvedPart | None, axis: str, depth: str | None = None) -> list[tuple[float, float]]:
    """面上被孔口/型腔打断的区间（沿 axis，模型坐标）：符号引线不得指到空处。通孔也打断对面。
    depth = 视图深度方向的模型轴：给了就只算被过零件中心的剖切面切到的孔（全剖视图上真正打断边线的）。"""
    if p is None:
        return []
    out = []
    dc = None
    if depth is not None:
        lo_, hi_ = vrange(p.bbox, depth)
        dc = (lo_ + hi_) / 2
    for h in p.holes:
        if h.face == face or (h.through and OPPOSITE.get(h.face) == face):
            r = h.max_dia / 2 if h.face == face else h.drill / 2
            for i in h.instances:  # 剖视图：偏离剖切面的孔只剖到一段弦，面上断开的是弦宽而不是整个孔径
                e = 0.0 if dc is None else abs(vc(i.xyz, depth) - dc)
                if e < r:
                    hw = math.sqrt(r * r - e * e)
                    out.append((vc(i.xyz, axis) - hw, vc(i.xyz, axis) + hw))
    for pk in p.pockets:
        if (pk["face"] == face or (pk.get("through") and OPPOSITE.get(pk["face"]) == face)) \
                and pk["face"] in ("top", "bottom") and axis[-1] in "xy":
            vals = [vc((x, y, 0), axis) for x, y in pk["profile"].outline]
            out.append((min(vals), max(vals)))
    for bs in getattr(p, "bosses", None) or []:  # 凸台（止口）占住的那段顶面：face:top 指底座顶面，不指凸台顶
        if bs["face"] == face and axis[-1] in "xy":
            vals = [vc((x, y, 0), axis) for x, y in bs["profile"].outline]
            out.append((min(vals), max(vals)))
    return out


def _face_anchor(face: str, views: list[ViewPlan], b: Box, kind: str, p: ResolvedPart | None = None,
                 frac: float | None = None):
    """面在哪个视图里积聚成边线：返回 (视图, 边上一点(u,w), 视图内外法向)。
    边上的点按符号类型错开（_SLOT），并避开孔口/型腔打断处（离空处 ≥2 mm）。"""
    n3 = FACE_N3[face]
    order = sorted((v for v in views if v.type in VIEW_AXES), key=lambda v: v.type != "front")

    def edge_len(v):  # 面在该视图中积聚成的边线长（图纸 mm）；面不积聚成边线时 None
        ha, va = VIEW_AXES[v.type]
        comp = [(-1 if ax[0] == "-" else 1) * n3["xyz".index(ax[-1])] for ax in (ha, va)]
        if comp == [0, 0]:
            return None
        (u0, u1), (w0, w1) = vrange(b, ha), vrange(b, va)
        return ((u1 - u0) if comp[0] == 0 else (w1 - w0)) * v.scale
    lens = [(edge_len(v), v) for v in order]
    lens = [(L, v) for L, v in lens if L is not None]
    if lens and lens[0][0] < 15 and max(L for L, _ in lens) >= 15:  # 首选视图里边线太短（薄板侧面）：换边线长的视图
        order = [max(lens, key=lambda t: t[0])[1]] + [v for v in order if v is not max(lens, key=lambda t: t[0])[1]]
    for v in order:
        ha, va = VIEW_AXES[v.type]
        comp = []
        for ax in (ha, va):
            c = n3["xyz".index(ax[-1])]
            comp.append(-c if ax[0] == "-" else c)
        if comp == [0, 0]:
            continue
        (u0, u1), (w0, w1) = vrange(b, ha), vrange(b, va)
        f = _SLOT[kind] if frac is None else frac
        ti = 0 if comp[0] == 0 else 1  # 沿边方向
        lo, hi = (u0, u1) if ti == 0 else (w0, w1)
        m_ = 2.0 / v.scale  # 离外轮廓角点（总体尺寸的尺寸界线）至少 2 mm；太短（< 1 mm）的实体段不放符号

        def solid(gaps):  # 实体段 = 边线减去空处（各留 2 mm）
            segs = [(lo, hi)]
            for a, b_ in sorted(gaps):
                nxt = []
                for s0, s1 in segs:
                    if b_ + 2 <= s0 or a - 2 >= s1:
                        nxt.append((s0, s1))
                        continue
                    if a - 2 > s0:
                        nxt.append((s0, a - 2))
                    if b_ + 2 < s1:
                        nxt.append((b_ + 2, s1))
                segs = nxt
            ok = [(max(s0, lo + m_), min(s1, hi - m_)) for s0, s1 in segs]
            return segs, [(s0, s1) for s0, s1 in ok if (s1 - s0) * v.scale >= 1.0]
        gaps = _face_gaps(face, p, (ha, va)[ti])
        segs, segs2 = solid(gaps)
        if gaps and not segs2:  # 孔口盖满了整条边（分布孔投影重叠）：只算剖切面切到的孔
            dep = next((a_ for a_ in "xyz" if a_ not in (ha[-1], va[-1])), None)
            gaps = _face_gaps(face, p, (ha, va)[ti], depth=dep)
            segs, segs2 = solid(gaps)
        # 按 f 在实体段总长上取点：各类符号保持顺序且彼此错开
        if gaps and segs2:
            segs = segs2
        total = sum(s1 - s0 for s0, s1 in segs)
        t_ = lo + f * (hi - lo)
        if gaps and total > 0:
            d = f * total
            for s0, s1 in segs:
                if d <= s1 - s0:
                    t_ = s0 + d
                    break
                d -= s1 - s0
        u = u1 if comp[0] > 0 else u0 if comp[0] < 0 else t_
        w = w1 if comp[1] > 0 else w0 if comp[1] < 0 else t_
        tops = [bs["z0"] for bs in (getattr(p, "bosses", None) or []) if bs["face"] == face == "top"]
        if tops:  # 顶面有凸台：符号指到底座顶面（凸台以外的那一圈）
            if comp[0]:
                u = vc((0.0, 0.0, min(tops)), ha)
            else:
                w = vc((0.0, 0.0, min(tops)), va)
        return v.type, (u, w), (comp[0], comp[1])
    return None


def _precision_dims(p: ResolvedPart, views: list[ViewPlan], vtypes: set[str], shaft: bool) -> list[Dim]:
    dims: list[Dim] = []

    gkey = None  # 当前几何公差（type@target），轴类框格联合排布用

    def anchor(target: str, kind: str):
        k, _, ref = target.partition(":")
        if k == "face":
            return _face_anchor(ref, views, p.bbox, kind, p)
        if k == "hole":
            h = next(x for x in p.holes if x.name == ref)
            view = hole_view(h.face, vtypes) or views[0].type
            ha, va = VIEW_AXES.get(view, ("x", "y"))
            inst = h.instances[0]
            u, w = vc(inst.xyz, ha), vc(inst.xyz, va)
            if kind == "roughness":
                return view, (u - h.max_dia / 2, w), (-1, 0)
            if kind == "datum":  # 孔的基准符号贴在左下 45° 的轮廓上，沿径向引出：避开孔的十字中心线
                k = 0.7071
                return view, (u - h.max_dia / 2 * k, w - h.max_dia / 2 * k), (-k, -k)
            return view, (u, w), (0, -1)  # 框格附在孔标注下方
        if k == "pocket":  # 型腔底面：主视图（全剖）底面线上，符号立在型腔内，靠左 1/4
            pk = next(x for x in p.pockets if x["name"] == ref)
            u0, u1, _, _ = pk["profile"].bbox2d
            surface = pk["at"] if pk["at"] is not None else p.bbox.zmax
            return "front", (u0 + 0.25 * (u1 - u0), surface - pk["depth"]), (0, 1)
        if k == "bore":
            return _bore_anchor(p, int(ref), kind, views[0].scale if views else 1.0)
        if k == "keyway":  # 键槽中心平面：槽宽尺寸线上（轴键槽在断面图，见 _shaft_section_dim_sheet；轮毂键槽在左视图）
            hub = any(b.get("kw") and b["kw"]["name"] == ref for b in p.shaft_bores)
            return ("left" if hub else "section"), None, ((1, 0) if hub else (-1, 0)), {"keyway": ref}
        if k == "shoulder":  # 轴肩端面：锚点 = 端面上半段中点；框格位置见 shoulder_gtol_geom
            g = shoulder_gtol_geom(p, int(ref), views[0].scale if views else 1.0)
            return "front", (g["z"], g["r_at"]), (-g["from"], 0), {"shoulder": int(ref)}
        i = int(ref)
        z0, z1 = p.step_z(i)
        d = p.shaft_steps[i][1]
        frac = {"datum": 0.5, "roughness": 0.7, "gtol": 0.3}[kind]
        if kind == "gtol":
            frac = shaft_gtol_fracs(p, views[0].scale if views else 1.0).get(gkey, 0.3)
        if kind == "datum":  # 基准为轴线：三角形与该段直径尺寸线对齐，画在轴下方（见 shaft_datum_frac）
            frac = shaft_datum_frac(p, i, views[0].scale if views else 1.0)
        elif kind == "roughness":  # 环槽等的引线从槽口斜向右上：符号（文字在右）避开，离槽越远越好
            grooves = [(f["z0"] + f["z1"]) / 2 for f in p.shaft_features if f["kind"] == "groove"
                       and z0 - 1 <= (f["z0"] + f["z1"]) / 2 <= z1 + 1]
            if grooves:
                frac = max((0.7, 0.5, 0.3, 0.2), key=lambda t: round(min(abs(z0 + t * (z1 - z0) - c) for c in grooves), 3))
            # 直径文字长于轴段直径时沿尺寸界线伸出轮廓（render_shaft._vdim）：Ra 符号（横线向右约 21 mm）避开这些位置
            # 上方的竖线（伸出的直径文字、尺寸界线、框格引线）会穿过符号文字：上下两侧都试，取冲突最少的位置
            sc = views[0].scale if views else 1.0
            top = shaft_top_obstacles(p, sc)
            bot = shaft_bottom_obstacles(p, sc)
            R = max(dd for _, dd in p.shaft_steps) / 2
            bottom_ok = (R - d / 2) * sc + 15 - 1.5 >= 19  # 引线 8 + 竖线 9 + 文字
            fr0 = frac

            def clash(t, obs):
                z = z0 + t * (z1 - z0)
                return sum(z - 3 / sc <= c <= z + 22 / sc for c in obs)
            cands = [(clash(t, top), 0, 0.0 if t == fr0 else 1.0, t, 1) for t in (fr0, 0.5, 0.3, 0.2, 0.1, 0.85)]
            if bottom_ok:
                cands += [(clash(t, bot), 1, 0.0 if t == fr0 else 1.0, t, -1) for t in (fr0, 0.5, 0.3, 0.2, 0.1, 0.85)]
            best = min(cands)
            _, _, _, frac, side = best
            g_here = [g for g in p.geotols if g["target"] == f"step:{i}"]
            if best[0] > 0 and g_here:  # 上下都无干净位置：标在该要素几何公差框格的上方（GB/T 131）
                g = g_here[0]
                gk_ = f"{g['type']}@{g['target']}"
                lay_ = shaft_gtol_layout(p, sc)
                if gk_ in lay_:  # 框格上方一行在 Ra 范围内已被别的框格占了（框格太挤）：不立在框格上，走下面的兜底
                    zg, rg = lay_[gk_]
                    from ..render_gdt import _widths
                    taken = False
                    for g2 in p.geotols:
                        k2 = f"{g2['type']}@{g2['target']}"
                        if k2 != gk_ and k2 in lay_ and lay_[k2][1] == rg + 1:
                            a2 = _lay_x0(lay_[k2][0], sc)
                            b2 = a2 + sum(_widths([g2["symbol"], g2["zone"], *g2["datums"]])) / sc
                            taken |= _lay_x0(zg, sc) + 3.5 / sc - 1.5 / sc < b2 and a2 < _lay_x0(zg, sc) + 3.5 / sc + 25 / sc
                    g_here = [] if taken else g_here
                if g_here:
                    fr = shaft_gtol_fracs(p, sc).get(gk_, 0.3)
                    return "front", (z0 + fr * (z1 - z0), d / 2), (0, 1), {"on_frame": gk_}
            if best[0] > 0 and shaft_dia_overflow(p, i, sc, _shaft_dia_label(p, i)) == "up":
                # 上下都无干净位置、直径文字伸出轮廓上方：Ra 标在直径尺寸线的延长线上（GB/T 131，同内孔，转 90° 接在文字后）
                return "front", (shaft_dia_z(p, i, sc), d / 2), (0, 1), {"on_dim": f"step{i}_dia"}
            if side < 0:
                return "front", (unbreak_z(p, z0 + frac * (z1 - z0)), -(d / 2)), (0, -1)
        return "front", (unbreak_z(p, z0 + frac * (z1 - z0)), (d / 2) if kind != "datum" else -(d / 2)), (0, 1 if kind != "datum" else -1)

    for d in p.datums:
        a = anchor(d["target"], "datum")
        if a:
            dims.append(Dim(a[0], "datum", None, None, d["name"], f"datum:{d['name']}", a[1],
                            {"normal": a[2], **(a[3] if len(a) > 3 else {})}))
    for g in p.geotols:
        gkey = f"{g['type']}@{g['target']}"
        a = anchor(g["target"], "gtol")
        if a:
            dims.append(Dim(a[0], "gtol", None, g["value"], g["text"], f"gtol:{g['type']}@{g['target']}", a[1],
                            {"normal": a[2], "cells": [g["symbol"], g["zone"], *g["datums"]],
                             **({"attach": "callout"} if g["kind"] == "hole" else {}),
                             **(a[3] if len(a) > 3 else {})}))
    for r in p.roughness:
        a = anchor(r["target"], "roughness")
        if a:
            dims.append(Dim(a[0], "roughness", None, r["ra"], f"Ra {r['ra']:g}", f"ra:{r['target']}", a[1],
                            {"normal": a[2], **(a[3] if len(a) > 3 else {})}))
    return dims
