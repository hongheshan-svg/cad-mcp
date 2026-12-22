"""Axial seat installation review. Shown wall is a synthetic minimum-bore fixture."""
from html import escape


def seat_sheet(req, report, profiles):
    seat = req.seat
    review = report["seat_review"]
    low = review["entry"] == "low_x"
    x0, x1 = seat.min_bore[0].start_mm, seat.min_bore[-1].end_mm
    lo, hi = min(x0, req.outer[0].start_mm), max(x1, req.outer[-1].end_mm)
    stock = max(seat.flat_outer_min_mm/2, *[b.diameter_mm/2 for b in seat.min_bore])+1
    radius = max(stock, *[b.diameter_mm/2 for b in req.outer])
    k = min(190/(hi-lo), 66/radius)
    svg = ['<svg xmlns="http://www.w3.org/2000/svg" width="420mm" height="297mm" viewBox="0 0 420 297">',
           '<rect width="420" height="297" fill="white"/>',
           '<g font-family="Microsoft YaHei,Arial" fill="#153549">',
           '<path d="M10 10H410V287H10Z M10 30H410 M245 30V241 M10 241H410" stroke="#29485e" fill="none" stroke-width=".4"/>']

    def text(x, y, msg, size=4.2, color="#153549", anchor="start"):
        svg.append(f'<text x="{x}" y="{y}" fill="{color}" font-size="{size}" '
                   f'text-anchor="{anchor}">{escape(msg)}</text>')

    def sx(x):
        return 127+k*(x-(lo+hi)/2)

    def polygon(points, side, color):
        path = " ".join(f"{sx(x):.5f},{137-side*k*r:.5f}" for x, r in points)
        svg.append(f'<polygon points="{path}" stroke="#1e4053" stroke-width=".34" fill="{color}"/>')

    text(19, 23, "法兰套件　/　装入路径与端面承托", 5.6)
    text(245, 23, req.part[:24])
    text(400, 23, "几何试算　禁止投产", 4.3, "#a43621", "end")
    text(20, 44, "同轴剖面示意　/　局部 +X 向右", 4.8)
    text(20, 56, "蓝色为名义套件，灰色为最小座孔分析体，橙色为承托环。", 3.8)
    wall = [(x0, stock), (x1, stock)]
    for b in reversed(seat.min_bore):
        wall += [(b.end_mm, b.diameter_mm/2), (b.start_mm, b.diameter_mm/2)]
    for side in (-1, 1):
        polygon(wall, side, "#dce4e9")
        polygon(profiles["outer"]+profiles["bore"][::-1], side, "#98d4da")
        if review["support_radii_mm"]:
            r, s = review["support_radii_mm"]
            x = sx(review["stop_x_mm"])
            svg.append(f'<path d="M{x} {137-side*r*k}V{137-side*s*k}" stroke="#cc5d19" stroke-width="1.4"/>')
    svg.append('<path d="M18 137H236" stroke="#547588" stroke-width=".28" stroke-dasharray="6 1 1 1"/>')
    a, b, d = (85, 169, 1) if low else (169, 85, -1)
    svg.append(f'<path d="M{a} 213H{b}m{-5*d} -2.5L{b} 213l{-5*d} 2.5" fill="none" stroke="#05736c" stroke-width=".8"/>')
    text(127, 229, "指定装入方向　"+("低 X 端向右" if low else "高 X 端向左"), 4.6, "#05736c", "middle")
    text(255, 45, "最小单边间隙　/　全程检查", 5)
    for i, (side, label) in enumerate((("low_x", "低 X 端"), ("high_x", "高 X 端"))):
        p = review["paths"][side]
        msg = "满足" if p["path_clear"] else "不足"
        text(255, 60+13*i, f"{label}　{p['worst_radial_gap_mm']:.5g} mm　　{msg}", 4.5,
             "#00756a" if p["path_clear"] else "#ad391d")
    path = review["paths"][review["entry"]]
    lines = [f"所需单边间隙　{seat.required_radial_gap_mm:g} mm",
             f"指定方向行程　{path['travel_mm']:g} mm",
             f"最大偏心　{seat.max_axis_offset_mm:g} mm",
             f"套件外径增量上限　{seat.outer_diameter_gain_mm:g} mm",
             f"承托端面　X = {review['stop_x_mm']:g} mm",
             f"单边退让　{seat.flange_edge_loss_mm:g} mm",
             f"保证环宽　{review['support_width_mm']:.5g} mm",
             f"几何承托面积下界　{review['support_lower_bound_mm2']:.6g} mm²",
             f"要求面积　{seat.required_support_mm2:g} mm²"]
    for i, line in enumerate(lines):
        text(255, 90+i*13, line)
    warning = "装入间隙恰好达到下限，无额外余量" if path["gap_margin_mm"] == 0 else "仅按所给约束筛查，待复核"
    if corner := review.get("shoulder_review"):
        text(255, 207, f"肩根包络单边间隙　{corner['radial_gap_mm']:.5g} mm")
        if "max_radial_play_mm" in corner:
            text(255, 220, f"径向游隙上限 {corner['max_radial_play_mm']:.5g} mm　直段配合 ≥ {corner['min_engagement_mm']:.5g} mm", 3.9)
        warning = "肩根及入口按包络另算，示意图保留直角"
        if corner.get("play_margin_mm") == 0:
            warning = "径向游隙已到上限，余量为零。肩根按包络另算。"
    text(255, 233, warning, 4, "#a43621")
    text(20, 253, "座孔依据　"+seat.basis[:72], 3.9)
    text(20, 265, "模型按固定轴向站位、平行轴和连续环形平面计算。未验证夹具空间、端面跳动、变形、载荷及实际贴合。", 4)
    text(20, 278, "A3　　示意图　　单位 mm　　设计 AI　　离线复核")
    return "".join(svg)+"</g></svg>"
