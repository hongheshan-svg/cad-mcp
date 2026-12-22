"""轴类主视图标注的全局排布：为 layout_solve 生成候选（CAD 无关；候选只改规划数据，预览与 CAD 共用）。

候选种类（每种都是现有逐个重试函数里的试位规则，集中到一起一次求解）：
- 水平尺寸数字：两界线之间每 1 mm、界线外左右各两档；
- 竖写直径数字（不伸出轮廓的）：沿尺寸线每 1 mm；
- 直框格竖引线（落在轮廓上、框格不动）：本轴段与框格宽度内每 1 mm；
- 键槽断面剖切符号：字母换到短粗线另一侧/上下挪，剖切位置在键槽平直段内每 1 mm（图纸）；
- 键槽定位尺寸：改从本轴段另一侧轴肩定位（数字写在新尺寸的界线外）。"""
from __future__ import annotations

import dataclasses

from .layout_solve import Item, Variant, solve


def _hdim_items(plan, p, fv) -> list[Item]:
    from .detailing import text_width
    out = []
    for d in plan.dims:
        ex = d.extra or {}
        if not (d.view == "front" and d.kind == "linear" and ex.get("orient") == "h" and "sheet_pts" in ex
                and "sheet_pos" in ex):
            continue
        xa, xb = sorted(q[0] for q in ex["sheet_pts"])
        tw = text_width(d.text, 3.5)
        c0, y = ex.get("text_x", ex["sheet_pos"][0]), ex["sheet_pos"][1]
        cs = [xa + tw / 2 + 0.5 + k * 1.0 for k in range(int(max(0.0, xb - xa - tw - 1.0)) + 1)]
        cs += [xa - tw / 2 - 1.2, xb + tw / 2 + 1.2, xa - tw / 2 - 3.2, xb + tw / 2 + 3.2]
        vs = [Variant([(d, "extra", {**ex, "text_x": round(c, 2), "sheet_pos": (round(c, 2), y)})], abs(c - c0))
              for c in cs if abs(c - c0) > 0.25]
        vs += _keyway_flip(plan, p, d)
        if vs:
            out.append(Item(f"h:{d.ref}", vs, owner=d))
    return out


def _keyway_flip(plan, p, d) -> list[Variant]:
    """键槽定位尺寸改从本轴段另一侧轴肩量（数值随之变）：数字写在新尺寸的界线外（左/右各一）。"""
    from .detailing import shaft_dim_coords, text_width
    if not d.ref.endswith("_pos") or d.at is None:
        return []
    f = next((g for g in p.shaft_features if g["kind"] == "keyway" and f"{g['name']}_pos" == d.ref), None)
    if f is None or f["step"] == len(p.shaft_steps) - 1:
        return []
    sz0, sz1 = p.step_z(f["step"])
    if abs(d.at[0] - sz0) > 1e-6 or sz1 - f["z1"] <= 1e-6:
        return []
    v_ = round(sz1 - f["z1"], 6)
    d2 = dataclasses.replace(d, at=(f["z1"], sz1), value=v_, text=f"{v_:g}",
                             extra={k: v for k, v in (d.extra or {}).items()
                                    if k not in ("text_x", "sheet_pts", "sheet_pos", "pick_pts")})
    shaft_dim_coords(plan, p, d2)
    ex = d2.extra
    xa, xb = sorted(q[0] for q in ex["sheet_pts"])
    tw = text_width(d2.text, 3.5)
    y = d.extra["sheet_pos"][1]  # 留在原来那一道（单独排时会落到第一道，可能与内孔深度等尺寸线共线重叠）
    if "track" in d.extra:
        ex = {**ex, "track": d.extra["track"]}
    out = []
    for c in (xb + tw / 2 + 1.5, xa - tw / 2 - 1.5):
        out.append(Variant([(d, "at", d2.at), (d, "value", d2.value), (d, "text", d2.text),
                            (d, "extra", {**ex, "text_x": round(c, 2), "sheet_pos": (round(c, 2), y)})], 8.0))
    return out


def _vdim_items(plan, fv) -> list[Item]:
    from .detailing import text_width
    out = []
    for d in plan.dims:
        ex = d.extra or {}
        if not (d.view == "front" and d.kind in ("diameter", "linear") and ex.get("orient") == "v"
                and "sheet_pts" in ex and "sheet_pos" in ex and not ex.get("leader") and not ex.get("dia_leader")
                and ex.get("over_at") is None):
            continue
        ya, yb = sorted(q[1] for q in ex["sheet_pts"])
        tw = text_width(d.text, 3.5)
        c0 = ex.get("text_y", ex["sheet_pos"][1])
        cs = [ya + tw / 2 + 0.5 + k * 1.0 for k in range(int(max(0.0, yb - ya - tw - 1.0)) + 1)]
        vs = [Variant([(d, "extra", {**ex, "text_y": round(c, 2)})], abs(c - c0)) for c in cs if abs(c - c0) > 0.25]
        if vs:
            out.append(Item(f"v:{d.ref}", vs, owner=d))
    return out


def _gtol_items(plan, p, fv) -> list[Item]:
    from .detailing import shaft_sx
    from .render_gdt import _widths
    out = []
    for d in plan.dims:
        ex = d.extra or {}
        elbow = isinstance(ex.get("elbow"), dict) and "x_leader" in ex["elbow"]  # 轴肩端面框格：引线竖段在 x_leader，只平移框格
        if not (d.view == "front" and d.kind == "gtol" and "sheet_at" in ex and "sheet_pos" in ex and "cells" in ex
                and (elbow or ("@step:" in d.ref and tuple(ex.get("normal", (0, 1))) == (0, 1)))):
            continue
        w = sum(_widths(ex["cells"]))
        dx = ex.get("frame_dx", 0.0)
        if elbow:
            ax = ex["elbow"]["x_leader"]
            vs = []
        else:
            (ax, ay), (_, py) = ex["sheet_at"], ex["sheet_pos"]
            i = int(d.ref.split("@step:")[1])
            sa, sb = sorted(shaft_sx(fv, None, z_) for z_ in p.step_z(i))
            f0 = ax - 3.5 - dx  # 框格左端（不动）
            xs = [sa + 1.5 + k * 1.0 for k in range(int(max(0.0, sb - sa - 3.0)) + 1)]
            vs = [Variant([(d, "extra", {**ex, "sheet_at": (round(x_, 2), ay), "sheet_pos": (round(x_, 2), py),
                                         "frame_dx": round(dx + x_ - ax, 2)})], abs(x_ - ax))
                  for x_ in xs if f0 + 1.5 <= x_ <= f0 + w - 1.5 and abs(x_ - ax) > 0.5]
        # 框格沿行平移（引线不动，须留在框格内：同 _shaft_gtol_frame_dx 的 −2.5 ≤ frame_dx ≤ 宽 − 4），框格上的 Ra 随之平移
        ras = [r for r in plan.dims if r.kind == "roughness" and (r.extra or {}).get("on_frame") == d.ref[5:]
               and "sheet_at" in r.extra]
        W_ = plan.sheet_size[0]
        for k in range(-2, int(w - 4.0) + 1):  # 每 1 mm 一档（档太密模型变大，求解超时）
            c = float(k)
            if abs(c - dx) < 0.4:
                continue
            fl = ax - 3.5 - c
            if fl < 7 or fl + w > W_ - 7:
                continue
            patch = [(d, "extra", {**ex, "frame_dx": round(c, 2)})]
            for r in ras:
                at = (round(r.extra["sheet_at"][0] - (c - dx), 2), r.extra["sheet_at"][1])
                patch.append((r, "extra", {**r.extra, "sheet_at": at, "sheet_pos": at}))
            vs.append(Variant(patch, 2.0 + abs(c - dx)))
        if vs:
            ras_ = tuple(r for r in plan.dims if r.kind == "roughness" and (r.extra or {}).get("on_frame") == d.ref[5:]
                         and "sheet_at" in r.extra)
            out.append(Item(f"g:{d.ref}", vs, owner=(d, *ras_) if ras_ else d))
    return out


def _cut_items(plan, p, fv) -> list[Item]:
    out = []
    sc = fv.scale
    for v in plan.views:
        if v.type != "section" or v.cut_z is None:
            continue
        f = next((g for g in p.shaft_features if g["name"] == v.target and g["kind"] == "keyway"), None)
        if f is None:
            continue
        cur = tuple(v.cut_letter or (1, 0.0))
        vs = [Variant([(v, "cut_letter", c)], 2.0 + abs(c[1]))
              for c in [(sg, dy) for dy in (0.0, -1.5, 1.5, -2.5, 2.5) for sg in (1, -1)] if c != cur]
        vs += [Variant([(v, "cut_letter", (sg, dy, gx))], 3.0 + abs(dy) + gx)  # 字母再外移，让开紧贴粗短画的竖线
               for gx in (1.0, 2.0) for dy in (0.0, -1.5, 1.5) for sg in (1, -1)]
        a, b = f["z0"] + f["width"] / 2 + 1.0, f["z1"] - f["width"] / 2 - 1.0
        if b > a:
            nk = max(1, int((b - a) * sc))
            vs += [Variant([(v, "cut_z", round(a + (b - a) * k / nk, 4))], abs(a + (b - a) * k / nk - v.cut_z) * sc)
                   for k in range(nk + 1) if abs(a + (b - a) * k / nk - v.cut_z) * sc > 0.5]
        if vs:
            out.append(Item(f"cut:{v.label}", vs, owner=None))
    return out


def _label_items(plan, p) -> list[Item]:
    """引出标注（环槽/挡圈槽/退刀槽、倒角、横孔：斜引线 + 水平折线 + 文字）：折线上下换行（5.5 mm 一档）、
    折点横移（6 mm 一档）、文字朝左右，及从锚点按几种斜度引到原高度附近（同 _shaft_label_retry 的试位）。"""
    H, W = plan.sheet_size[1], plan.sheet_size[0]
    out = []
    for d in plan.dims:
        lb = (d.extra or {}).get("label")
        if not (d.view == "front" and d.kind == "callout" and lb and "elbow" in lb and "end" in lb
                and "sym_at" not in lb):
            continue
        (ax, ay), (ex_, ey), (nx_, _) = lb["anchor"], lb["elbow"], lb["end"]
        L = abs(nx_ - ex_)
        sg0 = 1 if nx_ >= ex_ else -1
        fs = 3.5 if d.ref.startswith("xh:") else 3.0
        seen, vs = set(), []

        def add(x, y, sg, cost):
            end = x + sg * L
            if abs(y - ay) < 4 or y + fs + 2 > H - 10 or min(x, end) < 12 or max(x, end) > W - 12:
                return
            k = (round(x, 1), round(y, 1), sg)
            if k in seen or (abs(x - ex_) < 0.05 and abs(y - ey) < 0.05 and sg == sg0):
                return
            seen.add(k)
            vs.append(Variant([(d, "extra", {**d.extra, "label": {
                **lb, "elbow": (round(x, 2), round(y, 2)), "end": (round(end, 2), round(y, 2)),
                "text_at": (round(min(x, end) + 0.5, 2), round(y + 0.8, 2)), "dir": sg}})], cost))
        for dy in (0.0, 5.5, -5.5, 11.0, -11.0, 16.5, 22.0, 27.5, -16.5, -22.0):
            for dxe in (0.0, -6.0, 6.0, -12.0, 12.0):
                for sg in (sg0, -sg0):
                    add(ex_ + dxe, ey + dy, sg, abs(dy) / 5.5 * 3 + abs(dxe) / 6 + (2 if sg != sg0 else 0))
        if not d.ref.startswith("xh:"):
            for dy in (0.0, 5.5, -5.5):
                for slope in (0.125, 0.268, 0.577):
                    for sx in (1, -1):
                        x = ax + sx * abs(ey + dy - ay) * slope
                        for sg in (1, -1):
                            add(x, ey + dy, sg, 4 + abs(dy) / 5.5 * 3 + abs(x - ex_) / 6)
        if vs:
            out.append(Item(f"lab:{d.ref}", vs, owner=d))
    return out


def _step_ra_items(plan, p, fv) -> list[Item]:
    """轴段外圆 Ra（立在轮廓上的）：改带箭头的引线指向该段外圆（同 _shaft_step_ra_leader 的试位：箭头在段内
    1/2、1/3、2/3…处上/下轮廓，引线 60° 向左/右引到轮廓外的折线高度，折线可加长让符号离开拥挤处）。"""
    from .detailing import leader_segments, shaft_sx, unbreak_z
    sc, cy = fv.scale, fv.origin_on_sheet[1]
    R = max(dd for _, dd in p.shaft_steps) / 2 * sc
    y_top, y_bot = cy + R, cy - R
    out = []
    for d in plan.dims:
        ex = d.extra or {}
        if not (d.kind == "roughness" and d.ref.startswith("ra:step:") and d.view == "front"
                and not ex.get("on_frame") and not ex.get("leader_pts")):
            continue
        i = int(d.ref.split(":")[-1])
        if i >= len(p.shaft_steps):
            continue
        z0, z1 = p.step_z(i)
        r_ = p.shaft_steps[i][1] / 2
        base = {k: v for k, v in ex.items() if k not in ("sheet_at", "sheet_pos", "normal", "reach", "on_dim")}
        vs = []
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
                            pts = [(round(ax, 2), round(ay, 2)), (round(bx, 2), round(ye, 2)), (round(cx_, 2), round(ye, 2))]
                            vs.append(Variant([(d, "at", (round(z, 6), side * r_)), (d, "extra", {
                                **base, "leader_pts": pts, "leader_segs": leader_segments(pts),
                                "sheet_at": (round(vx, 2), round(ye, 2)), "sheet_pos": (round(vx, 2), round(ye, 2)),
                                "normal": (0, 1)})], 6 + ext / 2 + abs(t - 0.5) * 4 + (2 if side < 0 else 0)))
        if vs:
            out.append(Item(f"ra:{d.ref}", vs, owner=d))
    return out


def _bore_ra_items(plan, p, fv) -> list[Item]:
    """内孔 Ra（立在下孔壁上朝上，或从下孔壁向下引出到轴外）：沿孔长每 4 mm（图纸）滑动；改向下引出时
    引线长取穿出外轮廓再加 2 / 6 / 10 mm（同 _shaft_bore_ra_retry 的试位；立在孔径引出折线上的不在此列）。"""
    from .detailing import shaft_sx
    sc, cy = fv.scale, fv.origin_on_sheet[1]
    out = []
    for d in plan.dims:
        ex = d.extra or {}
        if not (d.view == "front" and d.kind == "roughness" and d.ref.startswith("ra:bore:") and not ex.get("on_dim")
                and not ex.get("on_leader") and "sheet_at" in ex):
            continue
        b = p.shaft_bores[int(d.ref.split(":")[2])]
        rb = b["d"] / 2
        ya = cy - rb * sc
        z_cur = d.at[0] if d.at else (b["z0"] + b["z1"]) / 2
        up = tuple(ex.get("normal", (0, 1))) == (0, 1)
        base = {k: v for k, v in ex.items() if k not in ("reach",)}
        vs = []
        n = int((b["z1"] - b["z0"] - 4 / sc) / (4 / sc))
        for k in range(max(0, n) + 1):
            z = b["z0"] + 2 / sc + k * 4 / sc
            x = shaft_sx(fv, None, z)
            dz = abs(z - z_cur) * sc
            vs.append(Variant([(d, "at", (z, -rb)), (d, "extra", {
                **base, "normal": (0, 1), "sheet_at": (round(x, 2), round(ya, 2)),
                "sheet_pos": (round(x, 2), round(ya, 2))})], dz + (0 if up else 3)))
            r_out = next((dd / 2 for j, (_, dd) in enumerate(p.shaft_steps)
                          if p.step_z(j)[0] - 1e-9 <= z <= p.step_z(j)[1] + 1e-9), rb)
            for extra_ in (2.0, 6.0, 10.0):
                reach = (r_out - rb) * sc + extra_
                vs.append(Variant([(d, "at", (z, -rb)), (d, "extra", {
                    **base, "normal": (0, -1), "reach": round(reach, 2), "sheet_at": (round(x, 2), round(ya, 2)),
                    "sheet_pos": (round(x, 2), round(ya - reach, 2))})], dz + extra_ / 2 + (3 if up else 0)))
        if vs:
            out.append(Item(f"bra:{d.ref}", vs, owner=d))
    return out


def _detail_label_items(plan, p, fv) -> list[Item]:
    """主视图上局部放大图的圆 + 引线 + 罗马数字：引线 45°（再 90°/75°/60°/30°）向四个方向、长 5/9/13/17 mm，
    标号框整体在轴外轮廓之外（同 _detail_label_retry 的试位；改 v.detail 的 leader/label_at）。"""
    import math

    from .detailing import shaft_sx, text_width
    ax_y = fv.origin_on_sheet[1]
    spans = [(min(shaft_sx(fv, None, z0), shaft_sx(fv, None, z1)), max(shaft_sx(fv, None, z0), shaft_sx(fv, None, z1)),
              dd / 2 * fv.scale) for (z0, z1), (_, dd) in ((p.step_z(j), st) for j, st in enumerate(p.shaft_steps))]

    def outside(box):
        return not any(a_ - 1 < box[2] and box[0] < b_ + 1 and ax_y - r_ - 1 < box[3] and box[1] < ax_y + r_ + 1
                       for a_, b_, r_ in spans)
    W, H = plan.sheet_size
    out = []
    for v in plan.views:
        dt = getattr(v, "detail", None) or {}
        if v.type != "detail" or "circle" not in dt or "leader" not in dt or "label_at" not in dt:
            continue
        cx, cy, r = dt["circle"]
        tw = text_width(v.label, 3.5)
        dirs = [(sy, sg, 0.7071, 0.7071, 0) for sy in (1, -1) for sg in (1, -1)]
        dirs += [(sy, sg, math.cos(math.radians(t_)), math.sin(math.radians(t_)), 3)
                 for t_ in (90, 75, 60, 30) for sy in (1, -1) for sg in (1, -1)]
        vs = []
        for sy, sg, kx, ky, pen in dirs:
            for L_ in (5, 9, 13, 17):
                a = (cx + sg * r * kx, cy + sy * r * ky)
                b = (cx + sg * (r + L_) * kx, cy + sy * (r + L_) * ky)
                lx = b[0] + sg * 1.2 + (0 if sg > 0 else -tw)
                ly = b[1] - 1.2 if sy > 0 else b[1] - 3.0
                if lx < 12 or lx + tw > W - 12 or ly < 12 or ly + 4 > H - 12 \
                        or not outside((lx - 0.5, ly - 1, lx + tw + 0.5, ly + 4)):
                    continue
                leader = [(round(a[0], 2), round(a[1], 2)), (round(b[0], 2), round(b[1], 2))]
                if leader == [tuple(q) for q in dt["leader"]]:
                    continue
                vs.append(Variant([(v, "detail", {**dt, "leader": leader, "label_at": (round(lx, 2), round(ly, 2))})],
                                  pen + (L_ - 5) / 4))
        if vs:
            out.append(Item(f"det:{v.label}", vs, owner=None))
    return out


def _dia_leader_items(plan, p, fv) -> list[Item]:
    """已改引出标注的直径/孔径（extra["dia_leader"]）：换一条候选折线（dia_leader_cands，同 _shaft_dia_leader），
    折线上的 Ra 跟着走。排引出标注时干净、后面别的标注挪过来压上的，由这里一起解。"""
    from .detailing import RA_ON_DIM_GAP, bore_dia_leader, dia_leader_cands
    out = []
    for d in plan.dims:
        ex = d.extra or {}
        cur = ex.get("dia_leader")
        if not (d.view == "front" and d.kind == "diameter" and cur and "sheet_pts" in ex):
            continue
        is_bore = d.ref.startswith("bore")
        must = is_bore and bore_dia_leader(p, int(d.ref[4:].split("_")[0]), fv.scale, d.text)
        cands, tw_t, ra_ = dia_leader_cands(plan, p, d, fv, must, is_bore, steep=True)
        side0 = 1 if cur["end"][0] >= cur["elbow"][0] else -1
        vs = []
        for dy, c in cands:
            if c == cur:
                continue
            patch = [(d, "extra", {**ex, "dia_leader": c})]
            if ra_ is not None:
                tip = (round(c["text_at"][0] + tw_t + RA_ON_DIM_GAP, 2), c["elbow"][1])
                patch.append((ra_, "extra", {**ra_.extra, "sheet_at": tip, "sheet_pos": tip}))
            side = 1 if c["end"][0] >= c["elbow"][0] else -1
            vs.append(Variant(patch, 1.0 + dy / 4 + (2.0 if side != side0 else 0.0)))
        if vs:
            out.append(Item(f"dl:{d.ref}", vs, owner=(d, ra_) if ra_ is not None else d))
    return out


def _dia_to_leader_items(plan, p, fv) -> list[Item]:
    """向上伸出轮廓的外圆直径（竖写文字接在直径线上，线随文字伸长）：可改成引出标注（dia_leader_cands，同 _shaft_dia_leader），
    文字横写在折线上。伸长的直径线穿进几何公差框格、框格又挪不开时，由这里换掉。尺寸线上接着 Ra 的不改。"""
    from .detailing import dia_leader_cands, shaft_dia_overflow
    from .render_svg import render
    out = []
    sv = getattr(render, "_last", None)
    frames = list(getattr(sv, "frames", ()) or ())
    if not frames:
        return out

    def into_frame(x):  # 当前出图中这根竖直直径线穿进了某个框格（只有这时才给改引出的候选：候选多了模型变大、求解超时）
        segs = [q for q in sv.leaders + sv.thins if abs(q[0] - x) < 0.05 and abs(q[2] - x) < 0.05]
        return any(f[0] + 0.3 < x < f[2] - 0.3 and any(min(q[1], q[3]) < f[3] - 0.3 and max(q[1], q[3]) > f[1] + 0.3
                                                         for q in segs) for f in frames)
    ras = {(r.extra or {}).get("on_dim") for r in plan.dims if r.kind == "roughness"}
    for d in plan.dims:
        ex = d.extra or {}
        if not (d.view == "front" and d.kind == "diameter" and d.ref.startswith("step") and "sheet_pts" in ex
                and not ex.get("dia_leader")) or d.ref in ras:
            continue
        i = int(d.ref[4:].split("_")[0])
        if shaft_dia_overflow(p, i, fv.scale, d.text) != "up" or not into_frame(ex["sheet_pts"][0][0]):
            continue
        cands, _, ra_ = dia_leader_cands(plan, p, d, fv, False, False, steep=True)
        if ra_ is not None:
            continue
        base = {k: v for k, v in ex.items() if k not in ("over_at", "text_y")}
        vs = [Variant([(d, "extra", {**base, "dia_leader": c})], 6.0 + dy / 4) for dy, c in cands]
        if vs:
            out.append(Item(f"d2l:{d.ref}", vs, owner=d))
    return out


def shaft_items(plan, p) -> list[Item]:
    fv = next((v for v in plan.views if v.type == "front"), None)
    if fv is None:
        return []
    return (_hdim_items(plan, p, fv) + _vdim_items(plan, fv) + _gtol_items(plan, p, fv) + _cut_items(plan, p, fv)
            + _label_items(plan, p) + _step_ra_items(plan, p, fv) + _bore_ra_items(plan, p, fv)
            + _detail_label_items(plan, p, fv) + _dia_leader_items(plan, p, fv) + _dia_to_leader_items(plan, p, fv))


def shaft_global_solve(plan, p, log: list | None = None) -> bool:
    """排完仍有压线压字时：主视图各标注一起求解，整张出图检查（含尺寸线共线重叠）完全干净才采用。"""
    from .detailing import dim_line_overlaps
    from .render_svg import render

    def score():
        try:
            _, out = render(plan, p)
        except Exception:  # noqa: BLE001
            return 10 ** 6
        return (10 * len(out["crossings"] + out["collisions"] + dim_line_overlaps(plan))
                + len(out.get("dash_crossings") or []))
    ok = solve(plan, p, lambda: shaft_items(plan, p), score, log=log)
    if ok:
        plan._sec_z = [v.cut_z for v in plan.views if v.type == "section" and v.cut_z is not None]
    return ok
