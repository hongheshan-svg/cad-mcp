"""零件图标注的出图检查重排（孔基准、孔/面粗糙度、标注换位）。"""
from __future__ import annotations

import math
import re
from collections import Counter

from ..errors import CadError, SPEC_INVALID
from ..ir.drawing import DrawingSpec
from ..ir.resolve import ResolvedPart
from .base import DrawingPlan, vc, VIEW_AXES
from .geometry import leader_segments, ra_reach, text_width, _uv_sheet
from .precision import _face_anchor, OPPOSITE


def _retry_plate_tags(plan, part):
    """Move crossed table labels only within the neighbourhood of their own hole."""
    from collections import Counter
    from ..render_svg import render

    if not plan.hole_table or not part.profile or part.profile.shape != "rect":
        return
    view = next((v for v in plan.views if v.type == plan.hole_table_view), None)
    if not view or view.type not in ("top", "bottom") or view.breaks:
        return
    tags = [d for d in plan.dims if d.kind == "tag" and d.view == view.type and d.at and d.extra]
    if not tags or len(tags) > 128:
        return
    centers = [_uv_sheet(view, part.bbox, tag.at) for tag in tags]
    _, result = render(plan, part)
    checks = ("collisions", "crossings", "dash_crossings", "outside", "frame_clashes")
    attempts = 0
    for i, tag in enumerate(tags):
        if (tag.text not in result["crossings"] and tag.text not in result["dash_crossings"]
                or "label_center" in tag.extra):
            continue
        x, y = centers[i]
        w = .75*len(tag.text)
        radius = tag.extra.get("hole_rim_mm", (0, 0, 0))[2]
        for dx, dy in ((1, -1), (-1, 1), (-1, -1), (1, 1), (0, 1), (0, -1), (1, 0), (-1, 0)):
            # Keep the box centre closer to its own hole than any other tagged hole.
            a = round(x+dx*(w+max(1, radius+.6)), 2)
            b = round(y+dy*(2.35 if dx else max(2.35, radius+1.8)), 2)
            if any(math.dist((a, b), c) <= math.hypot(a-x, b-y)+.2 for j, c in enumerate(centers) if j != i):
                continue
            if attempts >= 96:
                return
            attempts += 1
            tag.extra["label_center"] = (a, round(b-.75, 2))
            _, trial = render(plan, part)
            if (tag.text not in trial["crossings"] and tag.text not in trial["dash_crossings"]
                    and all(not (Counter(trial[k])-Counter(result[k])) for k in checks)):
                result = trial
                break
            del tag.extra["label_center"]


def _overall_limits(plan: DrawingPlan, spec: DrawingSpec) -> DrawingPlan:
    for axis in (*spec.overall_plus_minus_mm, *spec.overall_deviations_mm):
        candidates = [d for d in plan.dims if d.kind == "linear" and d.ref == f"overall_{axis}"]
        if len(candidates) != 1 or not candidates[0].extra or not candidates[0].extra.get("sheet_pts"):
            raise CadError(SPEC_INVALID, f"missing unique overall_{axis} dimension for tolerance")
        dim = candidates[0]
        if limits := spec.overall_deviations_mm.get(axis):
            if dim.value + limits.lower <= 0:
                raise CadError(SPEC_INVALID, "overall lower limit must leave a positive size")
            upper, lower = (f"{v:+.6f}".rstrip("0").rstrip(".") if v else "0"
                            for v in (limits.upper, limits.lower))
            dim.text = f"{dim.value:g} ({upper}/{lower})"
            dim.extra["deviations"] = (limits.lower, limits.upper)
            continue
        magnitude = spec.overall_plus_minus_mm[axis]
        if magnitude >= dim.value or round(magnitude, 6) != magnitude:
            raise CadError(SPEC_INVALID, "overall tolerance must be smaller than nominal with at most six decimal places")
        dim.text = f"{dim.value:g}±{magnitude:g}"
        dim.extra["plus_minus_mm"] = magnitude
        # The first placement used only the nominal number. Recheck narrow
        # spans after adding the symmetric tolerance and its native spacing.
        (x0, y0), (x1, y1) = dim.extra["sheet_pts"]
        width = text_width(f"{dim.value:g} ±{magnitude:g}", 3.5)
        if dim.extra.get("orient") == "v" and width > abs(y1-y0) - 1:
            dim.extra["text_y"] = round(min(y0, y1) - 3 - width/2, 2)
        elif dim.extra.get("orient") == "h" and width > abs(x1-x0) - 1:
            dim.extra["text_x"] = round(max(x0, x1) + 3 + width/2, 2)
    return plan


def _render_bad(plan: "DrawingPlan", p: ResolvedPart) -> int:
    """出图检查：压线压字 + 出图框（图框线 5 mm）的文字数。"""
    from ..render_svg import render
    try:
        _, out = render(plan, p)
    except Exception:  # noqa: BLE001
        return 10 ** 6
    W, H = plan.sheet_size
    sv = getattr(render, "_last", None)
    outside = sum(1 for _, b in (sv.texts if sv is not None else [])
                  if b[0] < 5 or b[2] > W - 5 or b[1] < 5 or b[3] > H - 5)
    return len(out["crossings"]) + len(out["collisions"]) + outside


def callout_retry(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """引出标注在预览出图里仍压线压字（几何粗估没算到的线、小视图挤不下）：按备选（extra["_alts"]，代价顺序）
    逐个出图检查，取冲突最少的；备选用完即删。备选带 "_at" 时引出点一并换（同规格多孔换实例等）。"""
    from ..render_svg import render
    from ..render_gdt import CELL_H, _widths

    def bad(text, d_=None):
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6, True
        hard = list(out["crossings"]) + [t for pair in out["collisions"] for t in pair]
        dash = out.get("dash_crossings") or []
        mine_ = text in hard or text in dash
        if not mine_ and d_ is not None:  # 线穿过它挂着的框格（冲突报"框格"+位置，不报单元格文字）
            for g in hung.get(d_.ref, ()):
                lb_ = g.extra.get("callout_label") or {}
                if not lb_:
                    continue
                x0_, y0_ = min(lb_["elbow"][0], lb_["end"][0]), lb_["elbow"][1]
                x1_ = x0_ + sum(_widths(g.extra["cells"]))
                for fc in out.get("frame_clashes") or []:
                    m_ = re.search(r"@([-\d.]+),([-\d.]+)", str(fc))
                    if m_ and x0_ - 0.5 <= float(m_.group(1)) <= x1_ + 0.5 \
                            and y0_ - CELL_H - 0.5 <= float(m_.group(2)) <= y0_ + 0.5:
                        mine_ = True
        return 10 * len(out["crossings"]) + 10 * len(out["collisions"]) + len(dash), mine_
    def put(d, lb, at_):  # 换标注位置；挂在标注下方的位置度框格跟着移（同 precision_sheet）
        d.extra["label"] = lb
        if at_ is not None:
            d.at = at_
        for g in hung.get(d.ref, ()):
            g.extra = {**g.extra, "callout_label": lb,
                       "sheet_pos": (round(min(lb["elbow"][0], lb["end"][0]), 2), round(lb["elbow"][1] - 6.0, 2))}
    hung: dict[str, list] = {}
    for g in plan.dims:
        if g.kind == "gtol" and (g.extra or {}).get("attach") == "callout":
            hung.setdefault(g.ref.split("@hole:")[-1], []).append(g)
    # 两遍：先挪的标注在别的标注还压着时选的位置，第二遍按其它标注挪好后的情况再选一次
    for d in [d_ for d_ in plan.dims if (d_.extra or {}).get("_alts")] * 2:
        alts = (d.extra or {}).get("_alts")
        if not alts:
            continue
        frames = [c for g in hung.get(d.ref, ()) for c in g.extra.get("cells", []) if c]  # 冲突按框格单元格文字报
        n0, mine = bad(d.text, d)
        for ft in frames:
            mine = mine or bad(ft)[1]
        if not mine and n0 >= 10:  # 冲突里没提到它：它的引线穿过别人的文字时冲突里只有对方——去掉它看冲突是否减少
            k_ = plan.dims.index(d)
            plan.dims.pop(k_)
            n_wo = bad(d.text)[0]
            plan.dims.insert(k_, d)
            mine = n_wo < n0
        if not mine:
            continue
        def llen(lb):
            return math.dist(lb["anchor"], lb["elbow"])
        best = (n0, d.extra["label"], d.at)
        more = None  # 找到不压的位置后再看几个，冲突一样多时取引线短的（代价顺序里靠前的未必最短）
        for lb in alts:
            lb = dict(lb)
            at_ = lb.pop("_at", None)
            put(d, lb, at_)
            n, mine = bad(d.text)
            if n < best[0] or (more is not None and n == best[0] and llen(lb) < llen(best[1]) - 1):
                best = (n, lb, d.at)
            if more is None and not mine and n < n0 and not any(bad(ft)[1] for ft in frames):
                more = 16
            if more is not None:
                more -= 1
                if more < 0:
                    break
        put(d, best[1], best[2])
    for d in plan.dims:
        (d.extra or {}).pop("_alts", None)


def _hole_datum_retry(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """孔轴线基准（三角形贴孔轮廓、沿径向引出方框）压到标注或中心线/分布圆时：沿孔周换角度 × 引线长度，
    用预览出图检查取冲突最少的（压点画线权重低于实线压字；不比原位置好则不动）。"""
    hole_of = {f"datum:{x['name']}": x["target"][len("hole:"):] for x in p.datums if x["target"].startswith("hole:")}
    ds = [d for d in plan.dims if d.kind == "datum" and d.ref in hole_of and d.at is not None
          and d.view in VIEW_AXES and "sheet_at" in (d.extra or {})]
    if not ds:
        return
    from ..render_svg import render
    vmap = {v.type: v for v in plan.views}

    def bad() -> int:
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6
        return 10 * (len(out["crossings"]) + len(out["collisions"])) + len(out.get("dash_crossings") or [])
    for d in ds:
        h = next((x for x in p.holes if x.name == hole_of[d.ref]), None)
        if h is None:
            continue
        v = vmap[d.view]
        ha, va = VIEW_AXES[d.view]
        inst = h.instances[0]
        cu, cw = vc(inst.xyz, ha), vc(inst.xyz, va)
        r = h.max_dia / 2
        disks, rings = [], []  # 图纸坐标：别的孔（实心圆盘，方框不进）；外圆、凸台圆、分布圆（圆周，方框不跨）
        for h2 in p.holes:
            if h2.face == h.face or (h2.through and OPPOSITE.get(h2.face) == h.face):
                pts = [_uv_sheet(v, p.bbox, (vc(i.xyz, ha), vc(i.xyz, va))) for i in h2.instances]
                disks += [(x_, y_, h2.max_dia / 2 * v.scale) for x_, y_ in pts if h2 is not h]
                if getattr(h2, "circular", None) and len(pts) > 1:
                    rings.append((sum(q[0] for q in pts) / len(pts), sum(q[1] for q in pts) / len(pts),
                                  h2.circular["pcd"] / 2 * v.scale))
        for pr in [p.profile] + [bs["profile"] for bs in getattr(p, "bosses", None) or []]:
            if pr is not None and getattr(pr, "shape", "") == "circle" and h.face in ("top", "bottom"):
                ol = pr.outline
                mx, my = sum(q[0] for q in ol) / len(ol), sum(q[1] for q in ol) / len(ol)
                rr = max(math.hypot(q[0] - mx, q[1] - my) for q in ol)
                x_, y_ = _uv_sheet(v, p.bbox, (vc((mx, my, 0), ha), vc((mx, my, 0), va)))
                rings.append((x_, y_, rr * v.scale))

        def geo_bad(ex_) -> int:  # 方框与孔、圆周的几何冲突（出图检查只查文字）
            sp = ex_["sheet_pos"]
            bx = (sp[0] - 3.3, sp[1] - 3.3, sp[0] + 3.3, sp[1] + 3.3)
            n_ = 0
            for cx_, cy_, rr in disks + rings:
                near = math.hypot(max(bx[0] - cx_, 0, cx_ - bx[2]), max(bx[1] - cy_, 0, cy_ - bx[3]))
                far = max(math.hypot(qx - cx_, qy - cy_) for qx in (bx[0], bx[2]) for qy in (bx[1], bx[3]))
                if (cx_, cy_, rr) in disks and near < rr + 0.5:
                    n_ += 1
                elif (cx_, cy_, rr) in rings and near < rr + 0.5 and far > rr - 0.5:
                    n_ += 1
            (px_, py_), (qx_, qy_) = ex_["sheet_at"], sp  # 引线穿过别的孔：难看（压孔中心线、像指那个孔），轻罚
            lk = 0
            for cx_, cy_, rr in disks:
                dx_, dy_ = qx_ - px_, qy_ - py_
                t_ = max(0.0, min(1.0, ((cx_ - px_) * dx_ + (cy_ - py_) * dy_) / ((dx_ * dx_ + dy_ * dy_) or 1e-9)))
                lk += math.hypot(px_ + t_ * dx_ - cx_, py_ + t_ * dy_ - cy_) < rr + 0.3
            return 10 * n_ + 4 * lk

        at0, ex0 = d.at, dict(d.extra)
        best = (bad() + geo_bad(ex0), at0, ex0)
        if best[0] == 0:
            continue
        for ang in (225, 210, 240, 195, 255, 315, 300, 330, 135, 150, 120, 45, 30, 60, 180, 0):
            c, s_ = math.cos(math.radians(ang)), math.sin(math.radians(ang))
            if abs(c) < 0.2 or abs(s_) < 0.2:  # 贴近十字中心线：引线与中心线重合
                continue
            at_ = (cu + r * c, cw + r * s_)
            ax, ay = _uv_sheet(v, p.bbox, at_)
            n_ = (round(c, 4), round(s_, 4))
            for reach in (7.0, 10.0, 13.0, 17.0, 22.0, 27.0, 32.0, 37.0):  # 长的：方框伸到外圆以外（中间各圈都挤）
                d.at = at_
                d.extra = {**ex0, "normal": n_, "reach": reach, "sheet_at": (round(ax, 2), round(ay, 2)),
                           "sheet_pos": (round(ax + c * (reach + 3), 2), round(ay + s_ * (reach + 3), 2))}
                g_ = geo_bad(d.extra)
                if g_ >= best[0]:
                    continue
                n = bad() + g_
                if n < best[0]:
                    best = (n, d.at, dict(d.extra))
                if n == 0:
                    break
            if best[0] == 0:
                break
        _, d.at, d.extra = best


def _hole_ra_retry(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """孔的表面结构（孔左/右侧引出）仍压到别的孔、标注时：左右两侧 × 引出长度逐个用预览出图检查，取冲突最少的
    （不比原位置好则不动）。sheet_at 在孔壁象限点上，sheet_pos 为引出端。"""
    ds = [d for d in plan.dims if d.kind == "roughness" and d.ref.startswith("ra:hole:") and d.at is not None
          and d.view in VIEW_AXES and not (d.extra or {}).get("in_section")
          and tuple((d.extra or {}).get("normal", ())) in ((-1, 0), (1, 0)) and "sheet_at" in (d.extra or {})]
    if not ds:
        return
    from ..render_svg import render
    vmap = {v.type: v for v in plan.views}

    def bad() -> int:
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6
        return 10 * (len(out["crossings"]) + len(out["collisions"])) + len(out.get("dash_crossings") or [])  # 压点画线次之
    for d in ds:
        h = next((h for h in p.holes if h.name == d.ref[len("ra:hole:"):]), None)
        if h is None:
            continue
        v = vmap[d.view]
        at0, ex0 = d.at, dict(d.extra)
        best = (bad(), at0, ex0)
        if best[0] == 0:
            continue
        nx0 = ex0["normal"][0]
        left = at0 if nx0 < 0 else (at0[0] - h.max_dia, at0[1])
        rs = h.max_dia / 2 * v.scale
        for nx, at_ in ((-1, left), (1, (left[0] + h.max_dia, left[1]))):
            r0 = ra_reach(nx, d.text, rs)
            for k in range(8):
                reach = r0 + 3 * k
                ax, ay = _uv_sheet(v, p.bbox, at_)
                d.at = at_
                d.extra = {**ex0, "normal": (nx, 0), "reach": reach, "sheet_at": (round(ax, 2), round(ay, 2)),
                           "sheet_pos": (round(ax + nx * reach, 2), round(ay, 2))}
                n = bad()
                if n < best[0]:
                    best = (n, d.at, dict(d.extra))
                if n == 0:
                    break
            if best[0] == 0:
                break
        if best[0] > 0:  # 左右水平引出都让不开：带箭头的斜引线指孔壁（GB/T 131），符号立在水平折线上
            cu, cw = left[0] + h.max_dia / 2, left[1]
            csx, csy = _uv_sheet(v, p.bbox, (cu, cw))
            base = {k: v_ for k, v_ in ex0.items() if k not in ("sheet_at", "sheet_pos", "reach", "leader_pts", "leader_segs")}
            exts = []  # 同视图线性尺寸的尺寸界线（竖直/水平线段）：符号横线、引线不穿过（出图检查只查线压字）
            for o in plan.dims:
                eo = o.extra or {}
                if o.view != d.view or o.kind != "linear" or not eo.get("sheet_pts") or not eo.get("sheet_pos"):
                    continue
                for qx, qy in eo["sheet_pts"]:
                    if eo.get("orient") == "h":
                        exts.append(("v", qx, min(qy, eo["sheet_pos"][1]), max(qy, eo["sheet_pos"][1])))
                    elif eo.get("orient") == "v":
                        exts.append(("h", qy, min(qx, eo["sheet_pos"][0]), max(qx, eo["sheet_pos"][0])))

            circs = []
            if v.type == "top":
                for h2 in p.holes:
                    if h2 is h or h2.face not in ("top", "bottom"):
                        continue
                    ha2, va2 = VIEW_AXES[v.type]
                    for i2 in h2.instances:
                        q = _uv_sheet(v, p.bbox, (vc(i2.xyz, ha2), vc(i2.xyz, va2)))
                        circs.append((q[0], q[1], h2.max_dia / 2 * v.scale))

            def ext_hits(vx, by, ax, ay, bx):
                hs = 4.2
                x0, x1 = vx + 2 * hs * 0.58, vx + 2 * hs * 0.58 + len(d.text) * 2.0 + 2
                yt = by + 2 * hs
                segs = [((x0 - 1.5, yt), (x1 + 1.5, yt)), ((vx, by), (x0, yt)), ((ax, ay), (bx, by)), ((bx, by), (bx + (6.5 if bx < vx else -6.5), by))]
                n_ = 0
                for qx, qy, rr in circs:  # 引线、折线穿过别的孔（俯视图上孔轴与视向平行）
                    for (p0x, p0y), (p1x, p1y) in segs[2:]:
                        dx_, dy_ = p1x - p0x, p1y - p0y
                        L2 = dx_ * dx_ + dy_ * dy_ or 1e-9
                        t_ = max(0.0, min(1.0, ((qx - p0x) * dx_ + (qy - p0y) * dy_) / L2))
                        n_ += 2 * (math.hypot(p0x + t_ * dx_ - qx, p0y + t_ * dy_ - qy) < rr + 0.8)
                for kd, c, lo, hi in exts:
                    for (p0x, p0y), (p1x, p1y) in segs:
                        if kd == "v" and min(p0x, p1x) < c < max(p0x, p1x) and p1x != p0x:
                            yy = p0y + (c - p0x) / (p1x - p0x) * (p1y - p0y)
                            n_ += lo < yy < hi
                        elif kd == "h" and min(p0y, p1y) < c < max(p0y, p1y) and p1y != p0y:
                            xx = p0x + (c - p0y) / (p1y - p0y) * (p1x - p0x)
                            n_ += lo < xx < hi
                return n_
            for deg in (45, 135, 30, 150, 60, 120, -45, -135, -30, -150):
                t = math.radians(deg)
                at_ = (cu + h.max_dia / 2 * math.cos(t), cw + h.max_dia / 2 * math.sin(t))
                ax, ay = _uv_sheet(v, p.bbox, at_)
                ux, uy = ax - csx, ay - csy
                ln = math.hypot(ux, uy) or 1.0
                ux, uy = ux / ln, uy / ln
                g = 1 if ux >= 0 else -1
                for L in (6.0, 9.0, 12.0, 15.0, 20.0, 25.0, 30.0, 35.0):  # 长引线：符号越过分布圆/外圆
                    bx, by = ax + ux * L, ay + uy * L
                    cx_ = bx + g * 6.5
                    vx = bx + 2.5 if g > 0 else bx - 4.0
                    d.at = at_
                    d.extra = {**base, "normal": (0, 1), "sheet_at": (round(vx, 2), round(by, 2)),
                               "sheet_pos": (round(vx, 2), round(by, 2)),
                               "leader_pts": [(round(ax, 2), round(ay, 2)), (round(bx, 2), round(by, 2)),
                                              (round(cx_, 2), round(by, 2))]}
                    n = bad() + ext_hits(vx, by, ax, ay, bx)
                    if n < best[0]:
                        best = (n, d.at, dict(d.extra))
                        if n == 0:
                            break
                if best[0] == 0:
                    break
        _, d.at, d.extra = best


def _face_ra_slide(plan: "DrawingPlan", p: ResolvedPart) -> None:
    """外表面上的粗糙度/基准/几何公差符号（面积聚成边线处）压到别的标注（框格引线、视图标题、尺寸等）时，沿同一条边线的实体段
    （避开孔口/型腔打断处，见 _face_anchor）滑动：候选比例逐个用预览出图检查，取冲突最少的（不比原位置好则不动）。
    sheet_at 仍在边线上（CAD 选边用），sheet_pos 同步平移。"""
    dtarget = {f"datum:{d_['name'] if isinstance(d_, dict) else d_.name}":
               (d_["target"] if isinstance(d_, dict) else d_.target) for d_ in getattr(p, "datums", None) or []}

    def face_of(d):
        if d.kind == "roughness" and d.ref.startswith("ra:face:"):
            return d.ref[len("ra:face:"):]
        if d.kind == "datum" and dtarget.get(d.ref, "").startswith("face:"):
            return dtarget[d.ref][5:]
        if d.kind == "gtol" and "@face:" in d.ref and not (d.extra or {}).get("attach"):
            return d.ref.split("@face:", 1)[1]
        return None
    ds = [d for d in plan.dims if face_of(d) and d.view in VIEW_AXES
          and d.at is not None and "sheet_at" in (d.extra or {}) and not (d.extra or {}).get("on_frame")]
    if not ds:
        return
    from ..render_svg import render
    vmap = {v.type: v for v in plan.views}

    def bad(text=None) -> int:
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6
        allc = out["crossings"] + out["collisions"]
        dash = out.get("dash_crossings") or []  # 压中心线/点画线：次一等的冲突
        if text is not None and not any(text in (c if isinstance(c, str) else " ".join(map(str, c))) for c in allc + dash):
            return 0
        return 10 * len(allc) + len(dash)
    titled = {sec.view for sec in plan.sections if sec.kind != "local" and sec.label}

    def under_title(d_, ex_) -> bool:  # 符号在剖视图标题（视图上方居中 "A-A"）正下方
        if d_.view not in titled or tuple(ex_.get("normal", ())) != (0, 1):
            return False
        cx_ = vmap[d_.view].origin_on_sheet[0]
        tw_ = text_width(f"{next(sec.label for sec in plan.sections if sec.view == d_.view)}-X", 5)
        x_ = ex_["sheet_at"][0]
        if d_.kind == "roughness":  # 符号横向范围：Ra 文字自尖端向右写
            a_, b_ = x_ - 4.5, x_ + 8.0 + len(d_.text) * 2.0
        elif d_.kind == "gtol":
            a_, b_ = x_ - 4.0, x_ + 4.0
        else:
            a_, b_ = x_ - 4.0, x_ + 4.0
        return a_ < cx_ + tw_ / 2 + 1.5 and cx_ - tw_ / 2 - 1.5 < b_
    for d in ds:
        face = face_of(d)
        v = vmap[d.view]
        at0, ex0 = d.at, dict(d.extra)
        best = (bad() + 5 * under_title(d, ex0), at0, ex0)  # 剖视标题正下方：即使没压上也贴得太近，罚分
        if best[0] == 0:
            continue
        for k in range(1, 20):
            if "leader_pts" in ex0:  # 已改引线（再次调用时）：不沿边滑，直接重选引线
                break
            a = _face_anchor(face, [v], p.bbox, d.kind, p, frac=k / 20)
            if a is None or a[0] != d.view:
                break
            sx, sy = _uv_sheet(v, p.bbox, a[1])
            dx_, dy_ = sx - ex0["sheet_at"][0], sy - ex0["sheet_at"][1]
            d.at = a[1]
            d.extra = {**ex0, "sheet_at": (round(sx, 2), round(sy, 2)),
                       "sheet_pos": (round(ex0["sheet_pos"][0] + dx_, 2), round(ex0["sheet_pos"][1] + dy_, 2))}
            if any(o is not d and o.view == d.view and "sheet_at" in (o.extra or {})
                   and tuple(o.extra.get("normal", ())) == tuple(d.extra.get("normal", ()))
                   and abs(o.extra["sheet_at"][0] - sx) + abs(o.extra["sheet_at"][1] - sy) < 6 for o in plan.dims):
                continue  # 与同边上的别的符号同一点（箭头叠在 Ra 尖端上）
            n = bad() + 5 * under_title(d, d.extra)
            if n < best[0]:
                best = (n, d.at, dict(d.extra))
                if n == 0:
                    break
        if best[0] > 0 and d.kind == "roughness" and tuple(ex0.get("normal", ())) == (0, 1):
            best = _face_ra_leader(plan, d, face, v, p, ex0, best, bad, under_title)
        _, d.at, d.extra = best
        if "leader_pts" in d.extra:
            d.extra = {**d.extra, "leader_segs": leader_segments(d.extra["leader_pts"])}


def _face_ra_leader(plan, d, face, v, p, ex0, best, bad, under_title):
    """朝上的面 Ra 沿边线滑不出空位（窄剖面：实体段都被孔口占了、剩下的贴着标题/框格）：改用带箭头的引线指向该面
    （GB/T 131，符号立在引线的水平折线上）。箭头在实体段上，引线向左/右 60°、45° 伸出 5/8/11 mm，
    折线不够再加长 6/12/18 mm；逐个出图检查。"""
    w_sym = 8.0 + len(d.text) * 2.0
    pts = []
    for k in range(1, 20):
        a = _face_anchor(face, [v], p.bbox, d.kind, p, frac=k / 20)
        if a is None or a[0] != d.view:
            break
        q = _uv_sheet(v, p.bbox, a[1])
        if all(abs(q[0] - o[1][0]) > 1.5 for o in pts):
            pts.append((a[1], q))
    base = {k: v_ for k, v_ in ex0.items() if k not in ("sheet_at", "sheet_pos", "reach", "leader_pts", "leader_segs")}
    for at_m, (ax, ay), sh in [(a_, q_, s_) for s_ in (0.0, 6.0, 12.0, 18.0) for a_, q_ in pts]:
        # sh：折线加长（符号沿折线外移）：向左引出时 Ra 文字向右写，会伸回去压到同一面上的框格
        for k_ in (0.577, 1.0):
            for e in (5.0, 8.0, 11.0):
                for g in (-1, 1):
                    ye = ay + e
                    bx = ax + g * e * k_
                    cx_ = bx + g * (6.5 + sh)
                    vx = (bx + 2.5 if g > 0 else bx - 4.0) + g * sh
                    d.at = at_m
                    d.extra = {**base, "normal": (0, 1), "sheet_at": (round(vx, 2), round(ye, 2)),
                               "sheet_pos": (round(vx, 2), round(ye, 2)),
                               "leader_pts": [(round(ax, 2), round(ay, 2)), (round(bx, 2), round(ye, 2)),
                                              (round(cx_, 2), round(ye, 2))]}
                    n = bad() + 5 * under_title(d, d.extra)
                    if n < best[0]:
                        best = (n, d.at, dict(d.extra))
                        if n == 0:
                            return best
    return best
