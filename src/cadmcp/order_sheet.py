"""Two axial exploded sections, with a common scale and explicit assembly order."""


def order_sheet(host, insert, neighbor, report, trial):
    blue, gold, gray = "#a4dce3", "#f5c372", "#c3ced9"
    first, second = trial["insert_into_host"], trial["approach_neighbor"]
    svg = ['<svg xmlns="http://www.w3.org/2000/svg" width="420mm" height="297mm" viewBox="0 0 420 297">',
           '<rect width="420" height="297" fill="white"/>',
           '<g font-family="Microsoft YaHei,Arial" fill="#153549">',
           '<path d="M10 10H410V287H10Z M10 30H410 M10 136H410 M10 239H410" stroke="#29485e" fill="none" stroke-width=".4"/>']

    def text(x, y, value, size=4.2, color="#153549", anchor="start"):
        svg.append(f'<text x="{x}" y="{y}" fill="{color}" font-size="{size}" text-anchor="{anchor}">{value}</text>')

    def bounds(parts):
        xs = [x for loops, _ in parts for loop in loops for x, _ in loop]
        return min(xs), max(xs)

    steps = [([(insert, gold)], [(host, blue)], first),
             ([(host, blue), (insert, gold)], [(neighbor, gray)], second)]
    radius = max(abs(y) for loops in (host, insert, neighbor) for loop in loops for _, y in loop)
    length = max(sum(b-a for a, b in (bounds(p), bounds(q))) for p, q, _ in steps)
    k = min(33/radius, 300/length)

    def draw(parts, left, cy):
        a, b = bounds(parts)
        for loops, fill in parts:
            paths = ["M"+"L".join(f"{left+(x-a)*k:.4f} {cy-y*k:.4f}" for x, y in loop)+"Z" for loop in loops]
            svg.append(f'<path d="{" ".join(paths)}" stroke="#18384d" fill="{fill}" '
                       'fill-rule="evenodd" stroke-width=".34"/>')
        return left+(b-a)*k

    text(19, 23, "中空件与螺纹本体　/　预装顺序候选", 5.8)
    text(255, 23, "邻件 STEP　"+report["sha256"][:12])
    text(400, 23, "禁止投产", 4.5, "#a43721", "end")
    for i, (moving, fixed, side) in enumerate(steps):
        cy = 83+104*i
        low = side == "from_low_x"
        label = "01　将橙色中空件装入蓝色本体" if i == 0 else "02　预装组整体接近灰色邻件"
        text(20, cy-41, label, 5)
        text(400, cy-41, "沿 +X 向右" if low else "沿 −X 向左", 4.5, "#006b62", "end")
        left, right = (moving, fixed) if low else (fixed, moving)
        total = 34+k*sum(b-a for a, b in (bounds(left), bounds(right)))
        x = draw(left, (420-total)/2, cy)
        draw(right, x+34, cy)
        svg.append(f'<path d="M20 {cy}H400" stroke="#647e92" stroke-width=".22" stroke-dasharray="6 1 1 1"/>')
        start, delta = (x+4, 26) if low else (x+30, -26)
        svg.append(f'<path d="M{start} {cy}h{delta}m{-delta/5} -2.5l{delta/5} 2.5l{-delta/5} 2.5" '
                   'fill="none" stroke="#00766c" stroke-width="1"/>')
        if i == 0:
            overlap = report[first]["host_swept_hollow_overlap_mm3"]
            note = f"中空件与本体扫掠相交 {overlap:.5g} mm³"
        else:
            overlap = report[second]["swept_hollow_overlap_mm3"]
            note = f"中空件与邻件扫掠相交 {overlap:.5g} mm³　　简化螺纹区外本体包络未见体积重叠"
        text(210, cy+44, note, 4, anchor="middle")
    text(20, 251, "同一轴向剖面，分解距离仅作示意。扫掠相交体积表示整条路径占用的重叠空间。", 4)
    text(20, 264, "仅核名义几何。配作版次、有效牙长、旋合、工具空间、弹性变形及保持方式须另核。", 4.2, "#9e381c")
    text(20, 278, "A3　　局部 +X 向右　　设计 AI　　离线复核")
    return "".join(svg)+"</g></svg>"


def retention_sheet(host, insert, neighbor, report):
    """Common host coordinates across the three nominal assembly stages."""
    review = report["axial_retention"]
    shift = review["entry_neighbor_shift_x_mm"]
    svg = ['<svg xmlns="http://www.w3.org/2000/svg" width="420mm" height="297mm" viewBox="0 0 420 297">',
           '<rect width="420" height="297" fill="white"/>',
           '<g font-family="Microsoft YaHei,Arial" fill="#153549">',
           '<path d="M10 10H410V287H10Z M10 30H410 M10 100H410 M10 170H410 M10 240H410 M245 30V240" '
           'stroke="#29485e" stroke-width=".35" fill="none"/>']

    def text(x, y, msg, size=4.1, color="#153549"):
        svg.append(f'<text x="{x}" y="{y}" font-size="{size}" fill="{color}">{msg}</text>')

    poses = [(host, 0), (insert, 0), (neighbor, 0), (neighbor, shift)]
    xs = [x+dx for loops, dx in poses for loop in loops for x, _ in loop]
    radius = max(abs(y) for loops, _ in poses for loop in loops for _, y in loop)
    k = min(215/(max(xs)-min(xs)), 28/radius)
    origin = 127-k*(max(xs)+min(xs))/2

    def section(loops, cy, dx, color):
        paths = ["M"+"L".join(f"{origin+(x+dx)*k:.4f} {cy-y*k:.4f}" for x, y in loop)+"Z" for loop in loops]
        svg.append(f'<path d="{" ".join(paths)}" fill="{color}" fill-opacity=".83" stroke="#17384d" '
                   'fill-rule="evenodd" stroke-width=".31"/>')

    text(19, 23, "中空件　/　装配过程轴向保持复核", 5.7)
    text(251, 23, "邻件 STEP　"+report["sha256"][:12])
    text(369, 23, "禁止投产", 4.4, "#a5381d")
    for i, (key, title) in enumerate([("before_approach", "预装完成，邻件尚未接近"),
                                       ("at_entry", "螺纹入口对齐"), ("seated", "名义安装位置")]):
        cy = 65+70*i
        if i:
            section(neighbor, cy, shift if i == 1 else 0, "#becfda")
        section(host, cy, 0, "#84cad5")
        section(insert, cy, 0, "#f7bc5d")
        svg.append(f'<path d="M15 {cy}H240" stroke="#4f758a" stroke-width=".25" stroke-dasharray="6 1 1 1"/>')
        text(254, cy-21, f"0{i+1}　{title}", 4.9)
        stage = review[key]
        if stage["status"] == "initial_interference":
            text(254, cy, "起始位置已相交，不能推算移动空间", 4.2, "#a5381d")
            continue
        for j, (side, label) in enumerate([("minus_x", "−X"), ("plus_x", "+X")]):
            path = stage[side]
            if path["status"] == "exit_clear":
                caption = f"平移 {path['exit_distance_mm']:.6g} mm 可退出"
            else:
                source = "、".join("本体" if k == "host" else "邻件" for k in path["swept_intersections_mm3"])
                caption = f"止挡区间 {path['clear_to_mm']:.6f} ～ {path['overlap_by_mm']:.6f} mm　{source}"
            text(254, cy-5+j*12, label+"　"+caption)
        if stage["status"] == "open_exit":
            text(254, cy+23, "存在退出路径，须复核临时保持措施", 4.3, "#a5381d")
        else:
            text(254, cy+23, "两侧均有几何止挡，未核保持力", 4, "#006d67")
    text(19, 252, "橙色为中空件，蓝色为本体，灰色为邻件。固定本体坐标，+X 向右。简化螺纹区按原始轮廓显示。", 4)
    text(19, 264, "区间两端分别为未检出重叠和已检出重叠的移动量。仅核刚体平移，未计公差、摩擦、弹性变形或旋合。", 4)
    contact = review["seated"].get("end_contact")
    note = "到位端面交集未核定"
    if contact is not None:
        areas = [sum(p["area_mm2"] for p in contact["patches"] if p["side"] == side)
                 for side in ("minus_x", "plus_x")]
        note = f"到位名义共面面积　−X {areas[0]:.3f}　+X {areas[1]:.3f} mm²　未核承载力"
        projection = contact.get("projection")
        if projection and len(contact["patches"]) == 2 and len(projection["pairs"]) == 1:
            pair = projection["pairs"][0]
            text(254, 251, f"两面间距 {pair['face_spacing_mm']:.3f} mm　共同投影 {pair['common_mm2']:.3f} mm²", 4)
            text(254, 264, f"仅 −X {pair['minus_only_mm2']:.3f}　仅 +X {pair['plus_only_mm2']:.3f} mm²　未核压缩量", 4)
    text(19, 278, "A3　　单位 mm　　设计 AI　　离线复核　　搜索分辨率 0.001 mm")
    text(202, 278, note, 4, "#a5381d")
    return "".join(svg)+"</g></svg>"
