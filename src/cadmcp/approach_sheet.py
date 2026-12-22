"""A3 nominal section and rigid overlap samples at the bore entrance."""
from html import escape


def approach_sheet(part, req, profiles, result):
    hit = result["first_contact"]
    sign = 1 if req.entry == "high_x" else -1
    mouth = profiles["bore"][-1 if sign == 1 else 0][0]
    origin = mouth-sign*(hit["penetration_mm"] if hit else 0)
    tip = [(origin+sign*x, r) for b in req.tip.bands
           for x, r in ((b.x_min_mm, b.radius_at_min_mm), (b.x_max_mm, b.radius_at_max_mm))]
    wall = profiles["outer"]+profiles["bore"][::-1]
    xs = [x for x, _ in tip+wall]
    mid = (max(xs)+min(xs))/2
    scale = min(212/(max(xs)-min(xs)), 68/max(r for _, r in tip+wall))
    svg = ['<svg xmlns="http://www.w3.org/2000/svg" width="420mm" height="297mm" viewBox="0 0 420 297">',
           '<rect width="420" height="297" fill="white"/>',
           '<g font-family="Microsoft YaHei,Arial" fill="#153549">',
           '<path d="M10 10H410V287H10Z M10 30H410 M247 30V248 M10 248H410" '
           'stroke="#29485e" fill="none" stroke-width=".4"/>']

    def text(x, y, value, size=4.3, color="#153549", align="start"):
        svg.append(f'<text x="{x}" y="{y}" font-size="{size}" fill="{color}" '
                   f'text-anchor="{align}">{escape(str(value))}</text>')

    def point(x, r):
        return 128+(x-mid)*scale, 135-r*scale

    def section(points, fill):
        path = " ".join(f"{u:.5f},{v:.5f}" for u, v in (point(*p) for p in points))
        svg.append(f'<polygon points="{path}" fill="{fill}" stroke="#163b52" stroke-width=".4"/>')

    text(19, 23, "中空件与工件尖端　/　同轴接触复核", 5.8)
    text(255, 23, part[:25], 4)
    text(402, 23, "禁止投产", 4.5, "#ad3b20", "end")
    text(19, 45, "首次接触　/　轴向剖面" if hit else "入口对齐　/　已知轮廓内未检出接触", 5)
    text(238, 45, ("高 X 端进入" if sign == 1 else "低 X 端进入"), 4, align="end")
    for side in (1, -1):
        section([(x, side*r) for x, r in wall], "#c6e6eb")
    section(tip+[(x, -r) for x, r in reversed(tip)], "#f8ce86")
    svg.append('<path d="M17 135H240" stroke="#517388" stroke-width=".25" stroke-dasharray="6 1 1 1"/>')
    if hit:
        for side in (1, -1):
            x, y = point(hit["local_x_mm"], side*hit["radius_mm"])
            svg.append(f'<circle cx="{x}" cy="{y}" r="2" fill="#bc381b" stroke="white" stroke-width=".45"/>')
        text(19, 218, f"尖端进入 {hit['penetration_mm']:.4f} mm　　接触处距孔口 {hit['bore_depth_mm']:.4f} mm", 4.5)
        text(19, 229, f"初始间距 {req.initial_gap_mm:.4f} mm　　首次接触相对行程 {hit['relative_travel_mm']:.4f} mm")
    text(19, 240, "蓝色为自由态中空件，黄色为工件。红点示接触位置。" if hit else "蓝色为自由态中空件，黄色为工件。", 4)
    text(255, 45, "固定自由态　/　实体求交", 5)
    for x, value in zip((256, 303, 350), ("相对行程 mm", "进入量 mm", "重叠体积 mm³")):
        text(x, 60, value, 4)
    for i, row in enumerate(result["samples"]):
        y = 74+12*i
        text(256, y, f"{row['relative_travel_mm']:.5f}")
        text(303, y, f"{row['penetration_mm']:.5f}")
        volume = row["rigid_overlap_mm3"]
        text(350, y, f"{volume:.6f}", 4.3, "#a5371e" if volume > 1e-7 else "#153549")
    text(255, 240, "负进入量表示尖端尚未到达孔口。", 3.8)
    text(19, 262, "重叠体积按未变形轮廓计算。未校核公差、偏心、材料变形、压力和密封性，不能据此设定允许行程。")
    text(19, 277, f"A3　　示意比例 {scale:.4g}∶1　　局部 +X 向右　　单位 mm")
    text(400, 277, "设计 AI　/　离线复核", 4.3, align="end")
    return "".join(svg)+"</g></svg>"



def fit_sheet(part, result):
    """Signed minimum gap over each complete entry path, with the input assumptions."""
    study = result["fit_study"]
    values = study["inputs"]
    rows = study["checks"]
    svg = ['<svg xmlns="http://www.w3.org/2000/svg" width="420mm" height="297mm" viewBox="0 0 420 297">',
           '<rect width="420" height="297" fill="white"/>',
           '<g font-family="Microsoft YaHei,Arial" fill="#153549">',
           '<path d="M10 10H410V287H10Z M10 30H410 M10 245H410" stroke="#29485e" fill="none" stroke-width=".4"/>']

    def text(x, y, value, size=4.2, fill="#153549", align="start"):
        svg.append(f'<text x="{x}" y="{y}" fill="{fill}" font-size="{size}" '
                   f'text-anchor="{align}">{escape(str(value))}</text>')

    text(20, 23, "尖端进入中空件　/　尺寸与偏心灵敏度", 5.8)
    text(245, 23, part[:25], 4)
    text(401, 23, "假设工况　禁止投产", 4.2, "#a33719", "end")
    text(20, 43, f"平行轴偏心 {values['max_axis_offset_mm']:g}　　孔径减小 {values['bore_diameter_loss_mm']:g}"
                 f"　　尖端直径增大 {values['tip_diameter_gain_mm']:g}　　初始间距减小 {values['initial_gap_loss_mm']:g}")
    text(20, 54, "依据　"+values["basis"][:70]+("…" if len(values["basis"]) > 70 else ""), 3.8)
    nominal = result["first_contact"]
    early = study["earliest_travel_mm"]

    def fmt(number):
        return "已知范围未接触" if number is None else f"{number:.5f}"

    svg.append('<rect x="18" y="61" width="384" height="18" fill="#e9f3f4"/>')
    text(23, 73, "名义接触行程　"+fmt(nominal["relative_travel_mm"] if nominal else None), 4.8)
    text(151, 73, "最早接触行程　"+fmt(early), 4.8)
    text(284, 73, f"径向间隙消耗　{study['radial_consumption_mm']:.5f}", 4.8)
    for x, label in ((21, "相对行程"), (68, "最大进入量"), (118, "全程最小径向间隙"),
                     (182, "状态"), (287, "0"), (327, "正值有间隙")):
        text(x, 91, label, 4)
    scale = 82/max([abs(r.get("remaining_radial_gap_mm", 0)) for r in rows]+[1e-9])
    for i, row in enumerate(rows):
        y = 104+i*12
        gap = row.get("remaining_radial_gap_mm")
        color = "#a23a1f" if row["status"] in ("contact", "overlap") else "#006e67"
        text(21, y, f"{row['travel_mm']:.5f}")
        text(68, y, f"{row['max_penetration_mm']:.5f}")
        text(118, y, "—" if gap is None else f"{gap:+.6f}", fill=color)
        text(182, y, dict(before_entry="尚未进入", clear="有间隙", contact="接触", overlap="重叠")[row["status"]],
             fill=color)
        if gap is not None:
            length = gap*scale
            svg.append(f'<rect x="{289+min(0, length)}" y="{y-4}" height="4" width="{abs(length)}" fill="{color}"/>')
    svg.append('<path d="M289 94V240" stroke="#476879" stroke-width=".3"/>')
    text(20, 257, "各行检查从起点到该行程的全过程。负值表示名义轮廓在所列假设下发生径向重叠，零值表示接触。", 4)
    text(20, 268, "直径偏差沿轮廓均匀施加。未考虑轴线倾斜、材料变形及尺寸相关性。不得据此确定采购公差或执行器行程。", 4)
    text(20, 280, "A3　　单位 mm　　设计 AI　　离线复核", 4)
    return "".join(svg)+"</g></svg>"
