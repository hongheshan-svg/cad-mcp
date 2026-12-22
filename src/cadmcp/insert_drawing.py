"""Section geometry and associative dimension picks for free-state sleeves."""
import math

from .turned_layout import section_layout


def insert_layout(profiles, axial, cross, *, bore_pm=None, length_pm=None):
    layout = _insert_layout(profiles, axial, cross, bore_pm=bore_pm)
    # Leave room for the label below the preview header at sheet Y=267.
    overall, = [t for t in layout["dimensions"] if t["ref"] == "overall_x"]
    overall["pos"][1] = min(260., overall["pos"][1])
    if length_pm:
        overall["plus_minus_mm"] = length_pm
        span = overall["value"] * layout["scale"]
        if span < 32:
            overall["pos"][0] = layout["front"][0]+span/2+18
    return layout


def _insert_layout(profiles, axial, cross, *, bore_pm):
    outer, bore = profiles["outer"], profiles["bore"]
    if len(bore) == 4 and len(outer) in (4, 7):
        from .turned_sheet import chamfered_spacer, feature_rows, flanged_locator

        rows = list(feature_rows(dict(outer=outer, bores=[(0, 0, bore)], flats=[])))
        kind, feature = ("locator", flanged_locator(rows)) if len(outer) == 7 else ("spacer", chamfered_spacer(rows))
        if not feature:
            raise ValueError("insert_chamfer_mismatch")
        layout = section_layout(rows, cross[0], axial, None)
        if bore_pm:
            target, = [t for t in layout["dimensions"] if t["ref"] == "turned_B1_1"]
            target["plus_minus_mm"] = bore_pm
        layout.update(section_x_mm=cross[0])
        layout[kind] = feature
        return layout
    lands = [(a, b, r) for (a, r), (b, q) in zip(outer, outer[1:]) if b > a and r == q]
    if not 1 <= len(lands) <= 3 or len(bore) not in (2, 3):
        raise ValueError("insert_layout_profile_limit")
    rows = [("外圆", "X", 0, a, b, 2*r, 2*r) for a, b, r in lands]
    rows += [("B1", "X", 0, a, b, 2*r, 2*q) for (a, r), (b, q) in zip(bore, bore[1:])]
    straight = [r for r in rows if r[0] == "B1" and r[5] == r[6]]
    if len(straight) != 1:
        raise ValueError("insert_requires_one_straight_bore")
    layout = section_layout(rows, cross[0], axial, None)
    k = layout["scale"]
    cx, cy = layout["front"]
    left, right = outer[0][0], outer[-1][0]
    radius = max(r for _, r in outer)
    targets = layout["dimensions"]
    if bore_pm:
        bore_target, = [t for t in targets if t["ref"] == "turned_B1_1"]
        bore_target["plus_minus_mm"] = bore_pm

    def sx(x):
        return cx+k*(x-(left+right)/2)

    def vertex(x, z):
        hits = [(a, b) for loop in axial for a, b in loop if math.hypot(a-x, b-z) < 1e-7]
        if len(hits) != 1:
            raise ValueError("insert_section_vertex_missing_or_ambiguous")
        u, v = hits[0]
        return [sx(u), cy+k*v]

    def dimension(ref, points, pos, diameter=False):
        axis = int(diameter)
        size = abs(points[0][axis]-points[1][axis])
        if size < 2-1e-7:
            raise ValueError("insert_dimension_too_short")
        target = dict(ref="insert_"+ref, axis="z" if diameter else "x", orient="v" if diameter else "h",
                      value=round(size/k, 8), pos=pos, pts=points, section_vertices=True)
        if diameter:
            target["prefix"] = "<MOD-DIAM>"
        targets.append(target)

    # Dimension the independent short lengths. The longest follows from the overall.
    omit = max(range(len(lands)), key=lambda i: lands[i][1]-lands[i][0])
    for i, (a, b, r) in enumerate(lands):
        x = a if i == 0 else b
        if i == 0:
            column = sx(left)-34
        elif i == len(lands)-1:
            column = sx(right)+17
        else:
            column = sx(left)-51
        dimension(f"od_{i+1}", [vertex(x, -r), vertex(x, r)], [column, cy], True)
        if i != omit:
            text_x = sx((a+b)/2)
            if (b-a)*k < 12:
                text_x = sx(a)-8 if i == 0 else sx(b)+8
            dimension(f"land_{i+1}", [vertex(a, -r), vertex(b, -r)], [text_x, cy-k*radius-13])
    if len(bore) == 3:
        low = bore[0][1] != bore[1][1]
        end, rim = bore[0 if low else -1]
        shoulder, small = bore[1]
        if rim <= small:
            raise ValueError("insert_requires_opening_taper")
        side = -1 if low else 1
        column = sx(left)-17 if low else sx(right)+17
        if low:
            targets[1]["pos"][0] = sx(right)+17
        for target in targets:
            if target["ref"].startswith("insert_od_") and target["pos"][0] > sx(right):
                target["pos"][0] = sx(right)+34
        dimension("mouth", [vertex(end, -rim), vertex(end, rim)], [column, cy], True)
        dimension("taper_length", [vertex(shoulder, small), vertex(end, rim)],
                  [sx(end)+side*9, cy+radius*k+8])
    for i, target in enumerate(targets):
        x, y = target["pos"]
        if not 17 <= x <= 233 or not 148 <= y <= 280:
            raise ValueError("insert_dimension_outside_review_area")
        for prior in targets[:i]:
            if (prior["orient"] == target["orient"]
                    and abs(prior["value"]-target["value"]) <= .002):
                raise ValueError("insert_ambiguous_dimension_readback")
            if abs(prior["pos"][0]-x) < 13 and abs(prior["pos"][1]-y) < 6:
                raise ValueError("insert_dimension_text_spacing")
    layout["section_x_mm"] = cross[0]
    return layout


def insert_preview(part, layout, profiles, axial, cross):
    from html import escape

    svg = ['<svg xmlns="http://www.w3.org/2000/svg" width="420mm" height="297mm" viewBox="0 0 420 297">',
           '<defs><pattern id="cut" width="2" height="2" patternUnits="userSpaceOnUse">'
           '<path d="M0 2L2 0" stroke="#88aeb5" stroke-width=".23"/></pattern></defs>',
           '<rect width="420" height="297" fill="white"/><g font-family="Microsoft YaHei,Arial" fill="#17384b">',
           '<path d="M10 10H410V287H10Z M10 30H410 M10 251H410" stroke="#29485e" fill="none" stroke-width=".4"/>']
    k = layout["scale"]

    def line(x, y, u, v, dash="none", color="#45677c"):
        svg.append(f'<path d="M{x} {297-y}L{u} {297-v}" stroke="{color}" stroke-width=".24" '
                   f'stroke-dasharray="{dash}"/>')

    def text(x, y, value, size=4, color="#17384b", anchor="start", rotate=0):
        svg.append(f'<text transform="translate({x} {297-y}) rotate({rotate})" text-anchor="{anchor}" '
                   f'font-size="{size}" fill="{color}">{escape(value)}</text>')

    def section(center, loops, mid):
        x, y = center
        paths = ["M"+"L".join(f"{x+k*(a-mid):.4f} {297-y-k*b:.4f}" for a, b in loop)+"Z" for loop in loops]
        svg.append(f'<path d="{" ".join(paths)}" fill="url(#cut)" fill-rule="evenodd" '
                   'stroke="#163b52" stroke-width=".45"/>')

    text(20, 275, "中空件　/　SolidWorks 工程图指令预览", 5.5)
    text(215, 275, part[:24], 4.5)
    text(400, 275, "自由态　·　禁止投产", 4.5, "#ad391d", "end")
    outer = profiles["outer"]
    first, last = outer[0][0], outer[-1][0]
    mid = (first+last)/2
    cx, cy = layout["front"]
    left, right = cx+k*(first-mid), cx+k*(last-mid)
    section(layout["front"], axial, mid)
    section(layout["right"], cross[1], 0)
    line(left-6, cy, right+6, cy, "6 1 1 1")
    rx, ry = layout["right"]
    for dx, dy in [(44, 0), (0, 44)]:
        line(rx-dx, ry-dy, rx+dx, ry+dy, "6 1 1 1")
    for target in layout["dimensions"]:
        x, y = target["pos"]
        h = target["orient"] == "h"
        label = ("Φ" if not h else "")+f"{target['value']:.7g}"
        if "plus_minus_mm" in target:
            label += f"±{target['plus_minus_mm']:g}"
        pts = target.get("pts", [(left, cy+outer[0][1]*k), (right, cy+outer[-1][1]*k)])
        ticks = []
        for u, v in pts:
            a, b = (u, y) if h else (x, v)
            line(u, v, a, b)
            line(a-1, b-1, a+1, b+1)
            ticks.append(a if h else b)
        if h:
            line(min(x, *ticks), y, max(x, *ticks), y)
            text(x, y+1.6, label, 3.6, anchor="middle")
        else:
            line(x, min(ticks), x, max(ticks))
            text(x-1.5, y, label, 3.6, anchor="middle", rotate=-90)
    _, ty = layout["top"]
    for (a, r), (b, q) in zip(outer, outer[1:]):
        u, v = cx+k*(a-mid), cx+k*(b-mid)
        if a < b:
            for side in (-1, 1):
                line(u, ty+side*r*k, v, ty+side*q*k)
        else:
            line(u, ty-k*max(r, q), u, ty+k*max(r, q))
    for x, r in (outer[0], outer[-1]):
        u = cx+k*(x-mid)
        line(u, ty-r*k, u, ty+r*k)
    for key, letter in (("longitudinal", "B"), ("transverse", "A")):
        a, b = layout[key]
        line(*a, *b, "6 1 1 1", "#00756c")
        for u, v in (a, b):
            text(u-5, v+2, letter, 3.6, "#00756c")
    for x, y, label in [(cx, 157, "B–B　轴向剖面"), (cx, 55, "母视图与剖切位置示意"),
                        (rx, 55, f"A–A　横截面 X = {cross[0]:.6g}")]:
        text(x, y, label, anchor="middle")
    text(247, 249, "原生关联检查计划", 5.3)
    for i, label in enumerate([f"尺寸目标　{len(layout['dimensions'])} 项",
                               f"自由态体积　{profiles['volume_mm3']:.6g} mm³",
                               f"横截面积　{cross[2]:.6g} mm²", "重建后核对引用、比例与关联尺寸",
                               "材料、硬度、公差及受压状态待核"]):
        text(247, 236-i*12, label, 4.3)
    if any("plus_minus_mm" in t and t.get("prefix") for t in layout["dimensions"]):
        text(247, 176, "直孔偏差为设计试算值，尚未批准", 4.3, "#a5381d")
    if spacer := layout.get("spacer") or layout.get("locator"):
        text(247, 164, spacer["note"], 4.3)
        if limit := layout.get("edge_limit_note"):
            text(247, 152, limit, 4.3)
    if stack_note := layout.get("stack_note"):
        text(188, 32, stack_note, 3.9, "#a5381d")
    if margin := layout.get("margin_note"):
        text(235, 19, margin, 3.9, "#a5381d")
    text(20, 32, f"A3　　比例 {k:g}∶1　　单位 mm　　设计 AI　　制图 AI", 4.5)
    text(20, 19, "剖面取自离线回放实体，标注位置按指令绘制。实际关联及打印效果待 SolidWorks 实机验证。")
    return "".join(svg)+"</g></svg>"
