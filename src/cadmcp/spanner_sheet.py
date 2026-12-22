"""Companion A3 page showing the axial tool window, in the host frame."""
from html import escape


def spanner_page(info, req, report, neighbor, axial, limits, count, digest, page=None):
    from .turned_sheet import _ratio, _scale

    a, b = report["flat_x_mm"]
    edge = report["neighbor_edge_mm"]
    start, end, radius = limits
    lo, hi = min(start, edge), max(end, edge)
    k = _scale(hi-lo, 2*radius, 220, 124)
    if not k or (b-a)*k < 10:
        raise ValueError("spanner_diagram_scale")
    def x(value):
        return 144+(value-(lo+hi)/2)*k

    navy, teal, orange = "#163851", "#007c71", "#ac4526"
    parts = ['<svg xmlns="http://www.w3.org/2000/svg" width="420mm" height="297mm" viewBox="0 0 420 297">',
             '<rect width="420" height="297" fill="white"/>',
             '<g font-family="Microsoft YaHei,Arial" fill="#163851">',
             '<rect x="10" y="10" width="400" height="277" fill="none" stroke="#163851" stroke-width=".5"/>']
    add = parts.append

    def text(u, v, s, size=3.8, color=navy, anchor="start"):
        add(f'<text x="{u}" y="{v}" fill="{color}" font-size="{size}" text-anchor="{anchor}">{escape(s)}</text>')

    def line(u, v, w, h, color=navy, dash="none"):
        add(f'<path d="M{u} {v}L{w} {h}" fill="none" stroke="{color}" stroke-width=".32" stroke-dasharray="{dash}"/>')

    line(10, 30, 410, 30)
    text(17, 23, "开口扳手空间复核", 6)
    text(134, 23, info.part_no, 4.6)
    text(402, 23, "待复核　禁止投产", 4.4, orange, "end")
    line(275, 30, 275, 259)
    text(18, 44, "本体轴向剖面　XZ　"+_ratio(k), 4.5)
    text(265, 44, "局部 +X 向右", 3.8, navy, "end")
    add(f'<rect x="{x(a)}" y="65" width="{(b-a)*k}" height="151" fill="#e1f5ef"/>')
    path = " ".join("M"+" L".join(f"{x(u):.5f} {140-v*k:.5f}" for u,v in loop)+" Z" for loop in axial)
    add(f'<path d="{path}" fill="#d6e3ee" stroke="#163851" fill-rule="evenodd" stroke-width=".5"/>')
    line(21, 140, 266, 140, navy, "8 2 1 2")
    for u in (a, b):
        line(x(u), 63, x(u), 218, teal, "3 1")
    for z in (-1, 1):
        y = 140+z*report["across_mm"]*k/2
        line(x(a), y, x(b), y, teal)
    line(x(edge), 70, x(edge), 227, orange, "4 2")
    text(x((a+b)/2), 60, f"铣平长 {b-a:g}", 4, teal, "middle")
    text(18, 236, f"橙线　邻件轴向边界 X = {edge:.6g}", 4, orange)
    text(138, 236, f"绿色　铣平区 X = {a:g} 至 {b:g}", 4, teal)
    text(18, 248, "按本体最终位置核算，绿色区域仅表示铣平轴向范围。")
    text(284, 45, "名义几何　/　mm", 4.6)
    for i, (key, name) in enumerate([("across_mm", "对边"), ("chord_mm", "单面弦长"),
                                     ("neighbor_to_flat_mm", "邻件边界至近端"),
                                     ("axial_clearance_mm", "设定每侧轴向余量")]):
        y = 60+13*i
        value = report.get(key, req.axial_clearance_mm)
        text(284, y, name)
        text(400, y, f"{value:.6g}", 4.2, navy, "end")
    line(282, 107, 402, 107)
    limit = report["thickness_exclusive_limit_mm"]
    text(284, 122, f"头厚须小于 {limit:.8g} mm" if limit else "轴向空间不足", 4.8, teal if limit else orange)
    text(284, 135, "开口几何筛选范围（不含端点）")
    text(284, 147, f"{report['across_mm']:g} 至 {report['stock_diameter_mm']:g} mm", 4.8, teal)
    line(282, 156, 402, 156)
    captions = {"risk": "工具尺寸或余量存在风险", "missing_tool_limits": "工具极限尺寸待补",
                "nominal_candidate": "名义尺寸候选，需实物验证"}
    text(284, 170, captions[report["status"]], 4.4, orange)
    for i, (key, name) in enumerate([("head_thickness_max_mm", "头厚上限"), ("opening_min_mm", "开口下限"),
                                     ("opening_max_mm", "开口上限")]):
        value = getattr(req, key)
        text(284, 183+11*i, name)
        text(400, 183+11*i, "未知" if value is None else f"{value:g}", 4, navy, "end")
    text(284, 223, "未核对边公差、夹持深度和扭矩。")
    text(284, 235, "手柄方向筛查见下页。" if req.handle_scene else "手柄回转及其他邻件仍需检查。")
    text(284, 247, "开口范围仅用于排除明显不合适的工具。", 3.4)
    line(10, 259, 410, 259)
    text(18, 270, "固定邻件 STEP　"+neighbor["sha256"][:24])
    text(18, 281, "回放特征　"+digest[:24])
    text(284, 270, f"设计　AI　　A3　　页次　{page or count} / {count}", 4.1)
    text(284, 281, "离线复核　/　未实机验证")
    return "".join(parts)+"</g></svg>"


def handle_page(info, scene, screen, count, digest):
    from math import cos, radians, sin

    navy, teal, orange = "#163851", "#007c71", "#ae4428"
    parts = ['<svg xmlns="http://www.w3.org/2000/svg" width="420mm" height="297mm" viewBox="0 0 420 297">',
             '<rect width="420" height="297" fill="white"/>',
             '<g font-family="Microsoft YaHei,Arial" fill="#163851">',
             '<rect x="10" y="10" width="400" height="277" fill="none" stroke="#163851" stroke-width=".5"/>']
    add = parts.append

    def text(x, y, s, size=3.8, color=navy, anchor="start"):
        add(f'<text x="{x}" y="{y}" fill="{color}" font-size="{size}" text-anchor="{anchor}">{escape(s)}</text>')

    def line(x, y, u, v):
        add(f'<path d="M{x} {y}L{u} {v}" stroke="#8397a5" stroke-width=".3"/>')

    text(18, 23, "手柄回转方向筛查", 6)
    text(234, 23, scene.label, 4.2, teal)
    text(134, 23, info.part_no, 4.6)
    text(402, 23, "待复核　禁止投产", 4.4, orange, "end")
    line(10, 30, 410, 30)
    line(210, 30, 210, 208)
    for x, key, title in [(110, "seated", "到位"), (310, "engagement", "旋入全过程")]:
        data = screen[key]
        a, b = data["local_x_mm"]
        text(x, 44, f"{title}　局部 X {a:g} 至 {b:g} mm", 4.6, navy, "middle")
        add(f'<circle cx="{x}" cy="108" r="44" fill="none" stroke="#8bd6c2" stroke-width="12"/>')
        for hit in data["obstacles"]:
            for lo, hi in hit["arcs_deg"]:
                if hi-lo >= 360:
                    add(f'<circle cx="{x}" cy="108" r="44" fill="none" stroke="#df865c" stroke-width="12"/>')
                else:
                    u, v = radians(lo), radians(hi)
                    add(f'<path d="M{x+44*cos(u)} {108-44*sin(u)} A44 44 0 0 0 {x+44*cos(v)} {108-44*sin(v)}" '
                        'fill="none" stroke="#df865c" stroke-width="12"/>')
        text(x, 55, "+Z　90°", 3.6, navy, "middle")
        text(x+54, 109, "+Y　0°")
        text(x-54, 109, "180°", 3.6, navy, "end")
        text(x, 106, f"{data['max_open_deg']:.2f}°", 8, teal if data["open_arcs_deg"] else orange, "middle")
        text(x, 118, "最大连续未遮挡角", 3.6, navy, "middle")
        text(x, 171, f"计入 {len(data['obstacles'])} 个包围盒　按距轴线由近至远列前两项", 3.5, navy, "middle")
        for i, hit in enumerate(data["obstacles"][:2]):
            name = hit["name"]
            if len(name) > 27:
                name = name[:26]+"…"
            text(x-77, 185+11*i, name)
            text(x+77, 185+11*i, f"距轴 {hit['distance_mm']:.6g} mm", 3.8, navy, "end")
    line(10, 208, 410, 208)
    text(18, 220, "橙色　包围盒遮挡方向", 4, orange)
    text(110, 220, "绿色　未遮挡方向", 4, teal)
    width = f"扩边 {scene.envelope_radius_mm:g} mm" if scene.envelope_radius_mm else "零宽射线"
    reach = f"中心线长 {scene.reach_mm:g} mm" if scene.reach_mm else "不限长度"
    text(211, 220, f"工位坐标　+Y 转向 +Z　/　{width}　{reach}")
    text(18, 234, f"最长连续轴向区间 {screen['max_axis_clear_span_mm']:.6g} mm，端点需留余量。", 4)
    excluded = screen["engagement"]["inside_grip"]
    if excluded:
        r = max(hit["max_radius_mm"] for hit in excluded)
        text(18, 247, f"旋入按整件包围盒为 {screen['engagement']['box_only_max_open_deg']:g}°。分段轮廓最大半径 {r:.4f} mm，夹持半径 {screen['grip_radius_mm']:g} mm。仅筛查外部工具，内孔须另核。")
        checks = screen.get("coaxial_checks", [])
        if len(checks) == 1 and checks[0]["min_radial_gap_mm"] is not None:
            gap = checks[0]["min_radial_gap_mm"]
            text(210, 234, f"孔径下限对同轴轮廓　最小单边 {gap:.4f} mm", 4, teal if gap > 0 else orange)
    else:
        text(18, 247, "按整个铣平区与旋入行程取包围盒投影。遮挡方向须用实体复查，未核工具外形、扳手换位和操作空间。")
    line(10, 259, 410, 259)
    text(18, 272, "回放特征　"+digest[:24])
    text(18, 282, "示意图　/　角度按工位坐标，轴向区间按本体坐标")
    text(284, 272, f"设计　AI　　A3　　页次　{count} / {count}", 4.1)
    text(284, 282, "离线复核　/　未实机验证")
    return "".join(parts)+"</g></svg>"
