"""A3 axial section and drilling schedule, for nominal geometry review."""
import math
from html import escape

from pydantic import Field

from .ir.common import Strict


class PortSheet(Strict):
    part_no: str = Field(min_length=1, max_length=25, pattern=r"^[A-Za-z0-9_.-]+$")
    title: str = Field(min_length=1, max_length=22, pattern=r"^[\w .（）()-]+$")


def _fmt(value):
    return format(value, ".8g")


def _schedule(req):
    rows = []
    for i, port in enumerate(req.ports, 1):
        for j, band in enumerate(port.bands, 1):
            x = "轴心" if port.x_mm is None else _fmt(port.x_mm)
            angle = _fmt(port.point_deg)+"°" if j == len(port.bands) else "—"
            rows.append((f"P{i} · {j}", port.side, x, _fmt(band.diameter_mm), _fmt(band.length_mm), angle))
    return rows


def _relations(req, pairs):
    ids = {port.name: f"P{i}" for i, port in enumerate(req.ports, 1)}
    for pair in pairs:
        label = ids[pair["first"]]+" / "+ids[pair["second"]]
        if pair["intent"] == "isolate":
            yield label, "隔离", f'最近孔壁间距 {pair["gap_mm"]:.4f} mm', f'试算下限 {_fmt(pair["minimum_web_mm"])} mm'
        else:
            core = pair.get("straight_core_diameter_mm")
            yield label, "连通", f'相交体积 {pair["common_mm3"]:.5g} mm³', (
                f"直壁交汇球径 {core:.4f} mm" if core is not None else "未指定交汇球径")


def _sheet(req, loops, info, page, count, rows, flats, pairs, scale, digest, archived, search):
    pieces = ['<svg xmlns="http://www.w3.org/2000/svg" width="420mm" height="297mm" viewBox="0 0 420 297">',
              '<defs><pattern id="h" width="3" height="3" patternUnits="userSpaceOnUse">'
              '<path d="M0 3L3 0" stroke="#597584" stroke-width=".19"/></pattern></defs>',
              '<rect width="420" height="297" fill="white"/>',
              '<g font-family="Microsoft YaHei, sans-serif" fill="#153247">']
    add = pieces.append

    def text(x, y, value, size=3.6, anchor="start", color="#153247"):
        add(f'<text x="{x:g}" y="{y:g}" font-size="{size}" text-anchor="{anchor}" '
            f'fill="{color}">{escape(str(value))}</text>')

    def line(x, y, a, b, dashed=False):
        style = ' stroke-dasharray="8 2 1 2"' if dashed else ''
        add(f'<path d="M{x:g} {y:g}L{a:g} {b:g}" stroke="#344d5e" stroke-width=".24"{style}/>')

    def grid(x, y, widths, headings, values, height=10):
        width = sum(widths)
        add(f'<rect x="{x}" y="{y}" width="{width}" height="{height}" fill="#e4edf1"/>')
        for j, row in enumerate([headings, *values]):
            col = x
            for value, span in zip(row, widths, strict=True):
                text(col+span/2, y+height*(j+.5)+1.25, value, 3.4, "middle")
                col += span
            line(x, y+height*(j+1), x+width, y+height*(j+1))
        return y+height*(1+len(values))

    add('<rect x="10" y="10" width="400" height="277" fill="none" stroke="#153247" stroke-width=".55"/>')
    line(10, 31, 410, 31)
    line(262, 31, 262, 287)
    text(16, 23.5, info.title, 6.5)
    text(177, 23, "XZ 轴向剖面　 /　 Y = 0", 4)
    text(268, 23, info.part_no, 5)
    text(404, 23, "待复核  ·  禁止投产", 4.1, "end", "#ad422c")
    cx, cy = 139, 108
    dx, dz = req.length_mm*scale/2, req.diameter_mm*scale/2
    contour = " ".join("M"+" L".join(f"{cx+x*scale:.5f} {cy-z*scale:.5f}" for x, z in loop)+" Z"
                       for loop in loops)
    add(f'<path d="{contour}" fill="url(#h)" fill-rule="evenodd" stroke="#132e43" stroke-width=".55"/>')
    line(cx-dx-5, cy, cx+dx+5, cy, True)
    # The origin is a datum for X values, not another drill axis.
    line(cx, cy+dz+1, cx, cy+dz+4)
    if not any(p.side == "-Z" and abs(p.x_mm)*scale < 12 for p in req.ports):
        text(cx, cy+dz+8, "X=0", 3, "middle")
    for i, port in enumerate(req.ports, 1):
        if port.x_mm is None:
            x, y = cx+(-1 if port.side == "-X" else 1)*(dx+9), cy+1
        else:
            x = cx+scale*port.x_mm
            sign = -1 if port.side == "+Z" else 1
            y = cy+sign*(dz+10)+1
            tip_z = req.port_profile(port)[3]["end_mm"][2]
            line(x, y-sign*4, x, cy-tip_z*scale-sign*2, True)
        text(x, y, f"P{i}", 3.6, "middle", "#00665e")
    for sign in (-1, 1):
        x, y = cx+sign*dx, cy+sign*dz
        line(x, cy+dz+3, x, 190)
        line(21, y, cx-dx-2, y)
        add(f'<path d="M{x} 187l{-sign*3} -.6v1.2Z M24 {y}l-.6 {-sign*3}h1.2Z"/>')
    line(cx-dx, 187, cx+dx, 187)
    line(24, cy-dz, 24, cy+dz)
    text(cx, 185, _fmt(req.length_mm), 4, "middle")
    add(f'<text transform="translate(21 {cy}) rotate(-90)" font-size="4" text-anchor="middle">Φ{_fmt(req.diameter_mm)}</text>')
    text(16, 40, "−X　←　轴向　→　+X　　　上方 +Z", 3.5)
    text(255, 40, f"两端外圆 C{_fmt(req.chamfer_mm)}" if req.chamfer_mm else "端面无倒角", 3.5, "end")
    line(10, 195, 262, 195)
    text(16, 204, "孔路关系　 /　 名义几何", 4.3)
    grid(16, 209, [40, 32, 84, 84], ["孔对", "要求", "模型复核", "补充说明"], pairs)
    if search and page == count-1:
        trial = next(row for row in search["trials"] if row["setting_mm"] == search["selected_mm"]
                     and row["diameter_mm"] == search["selected_diameter_mm"])
        seat = min(s["available_seat_mm"] for s in trial["samples"])
        margins = [s["minimum_web_margin_mm"] for s in trial["samples"] if s["minimum_web_margin_mm"] is not None]
        number = next(i for i, p in enumerate(req.ports, 1) if p.name == search["port"])
        if search["original_diameter_mm"] != req.diameter_mm:
            text(148, 262, f'外径 {_fmt(search["original_diameter_mm"])} → {_fmt(req.diameter_mm)} mm　须复核装配',
                 3.8, color="#ad422c")
        text(16, 262, f'P{number} 面距试算　{_fmt(search["original_mm"])} → {_fmt(search["selected_mm"])}'
                      f'　偏差样点 ±{_fmt(search["error_mm"])} mm', 4, color="#00665e")
        text(16, 271, f'所需座面直径 {_fmt(search["seat_diameter_mm"])} mm　样点最小可用直径 {seat:.4f} mm', 3.6)
        if margins:
            text(16, 280, f'样点最小隔离余壁裕量 {min(margins):.5g} mm　含已声明的攻牙包络', 3.6)
    text(268, 41, "孔表　 /　 从入口向内逐段排列", 4.3)
    y = grid(268, 46, [23, 17, 24, 25, 26, 21],
             ["孔 · 段", "入口", "X", "直径", "段长", "尖角"], rows, 9)
    if flats:
        text(268, y+9, "铣平面　 /　 面距自轴线量取", 4.2)
        y = grid(268, y+14, [28, 36, 36, 36], ["侧面", "X 起", "X 止", "面距"], flats, 9)
    if y+12 <= 218 and len(req.ports) <= 4 and all(
            len(p.name) <= 8 and p.name.isprintable() for p in req.ports):
        names = "     ".join(f"P{i}  {port.name}" for i, port in enumerate(req.ports, 1))
        if len(names) <= 50 and names.isascii():
            text(268, y+10, names, 3.4, color="#00665e")
    line(262, 220, 410, 220)
    text(268, 229, "轴向原点为毛坯中点。直段长度不含钻尖。")
    text(268, 237, "尖角为全角。孔表仅指光孔，未建螺纹。")
    text(268, 245, "加工偏差、工艺、强度和密封性能须另验。")
    line(262, 251, 410, 251)
    text(268, 261, "设计　AI　　　 单位　mm　　　 图幅　A3", 4)
    ratio = f"{scale:g}:1" if scale >= 1 else f"1:{1/scale:g}"
    text(268, 271, f"比例　{ratio}　　　 页次　{page+1} / {count}", 4)
    text(268, 281, ("归档复核" if archived else "参数试算")+"　规格摘要　"+digest[:16])
    return "".join(pieces)+"</g></svg>"


def port_sheet(req, report, info, body=None):
    if report["issues"]:
        return dict(status="withheld", reasons=report["issues"], pages=[])
    from .learn.port_body import axial_section, reconstruct

    if body is None:
        body = reconstruct(req)[0]
    loops = axial_section(body, req)
    scale = next((k for k in (20, 10, 5, 4, 2.5, 2, 1, .5, .25, .2, .1, .05, .02, .01)
                  if req.length_mm*k <= 186 and req.diameter_mm*k <= 108), None)
    if scale is None or min(req.length_mm, req.diameter_mm)*scale < 10:
        return dict(status="withheld", reasons=["section_scale_review"], pages=[])
    for side in ("-Z", "+Z"):
        xs = sorted(p.x_mm for p in req.ports if p.side == side)
        if any((b-a)*scale < 10 for a, b in zip(xs, xs[1:])):
            return dict(status="withheld", reasons=["radial_label_spacing"], pages=[])
    rows = _schedule(req)
    flats = [(f.side, _fmt(f.start_mm), _fmt(f.end_mm), _fmt(f.radius_mm)) for f in req.flats]
    pairs = list(_relations(req, report["pairs"]))
    digest = req.spec_digest()
    # Reserve space for both table headers and keep the title block fixed.
    n = max(math.ceil(len(rows)/14), math.ceil(len(pairs)/6))
    if flats and (len(rows)-14*(n-1))+len(flats) > 15:
        n += 1
    search = report.get("flat_search")
    if search and len(pairs)-6*(n-1) > 3:
        n += 1
    pages = []
    for i in range(n):
        block = rows[i*14:i*14+14]
        remaining = flats if i == n-1 else []
        pages.append(_sheet(req, loops, info, i, n, block, remaining, pairs[i*6:i*6+6],
                            scale, digest, "reference_mm3" in report, search))
    return dict(status="review_only", designer="AI", spec_sha256=digest, scale=scale, pages=pages,
                port_names={f"P{i}": p.name for i, p in enumerate(req.ports, 1)},
                production_release=False)


def turned_preview(loops, profiles, digest, origin):
    """Render the actual replay section, in its part-local XZ plane."""
    xs = [x for loop in loops for x, _ in loop]
    radius = max(abs(z) for loop in loops for _, z in loop)
    length = max(xs)-min(xs)
    scale = min(980/length, 156/radius)
    mid = (max(xs)+min(xs))/2
    path = " ".join("M"+" L".join(f"{550+(x-mid)*scale:.5f} {261-z*scale:.5f}"
                                   for x, z in loop)+" Z" for loop in loops)
    label = "参考件" if origin == "reference" else "重建件"
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="1100" height="500" viewBox="0 0 1100 500">
<defs><pattern id="section" width="8" height="8" patternUnits="userSpaceOnUse">
<path d="M0 8L8 0" stroke="#759caa" stroke-width="1"/></pattern></defs>
<rect width="1100" height="500" fill="white"/>
<rect width="1100" height="74" fill="#163554"/>
<g font-family="Microsoft YaHei,Arial" font-size="21" fill="#163554">
<text x="34" y="46" fill="white">AI　/　SolidWorks 指令离线回放　·　XZ 剖面　·　{label} {digest[:12]}</text>
<text x="1060" y="46" text-anchor="end" fill="#ffca96">仅供复核</text>
<path d="{path}" fill="url(#section)" fill-rule="evenodd" stroke="#123f58" stroke-width="2"/>
<path d="M32 261H1068" stroke="#397d87" stroke-dasharray="18 6 3 6"/>
<text x="35" y="470">总长 {length:.7g} mm　/　旋转基体 1　/　铣削 {len(profiles['flats'])}　/　孔切除 {len(profiles['bores'])}</text>
<text x="1065" y="470" text-anchor="end" fill="#a94029">名义几何　·　禁止投产</text>
</g></svg>"""
