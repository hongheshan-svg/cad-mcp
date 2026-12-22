"""A3 review sheets for through-witness sections. Distances come from 3D, never measured on SVG."""
from html import escape
import math


_INK, _TEAL, _ACCENT = "#122f43", "#00776e", "#b34117"


def _text(x, y, value, size=3.7, color=_INK, anchor="start"):
    return (f'<text x="{x}" y="{y}" font-size="{size}" fill="{color}" text-anchor="{anchor}">'
            f'{escape(str(value))}</text>')


def _box(x, y, w, h, fill="none", stroke=_INK):
    return (f'<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="{fill}" '
            f'stroke="{stroke}" stroke-width=".28"/>')


def _loops(lines):
    """Only shade closed, unbranched outlines. Preserve holes with even-odd filling."""
    def key(point):
        return tuple(round(v, 6) for v in point)

    ends = {}
    for i, line in enumerate(lines):
        for point in (line[0], line[-1]):
            ends.setdefault(key(point), []).append(i)
    if any(len(group) != 2 for group in ends.values()):
        return lines, False
    used, loops = set(), []
    for i, line in enumerate(lines):
        if i in used:
            continue
        used.add(i)
        loop = line.copy()
        while key(loop[-1]) != key(loop[0]):
            j = next((j for j in ends[key(loop[-1])] if j not in used), None)
            if j is None:
                return lines, False
            used.add(j)
            segment = lines[j]
            loop.extend(segment[1:] if key(segment[0]) == key(loop[-1]) else segment[-2::-1])
        loops.append(loop)
    return loops, True


def _profile(section, x, y, scale, clip):
    result = [f'<g clip-path="url(#{clip})">']
    for i, part in enumerate(section["contours_uv_mm"]):
        for body in part:
            if not body:
                continue
            lines, closed = _loops(body)
            fill = f"url(#{clip}h{i})" if closed else "none"
            paths = ["M"+"L".join(f"{x+scale*a:.5f},{y-scale*b:.5f}" for a, b in line)
                     + ("Z" if closed else "") for line in lines]
            result.append(f'<path d="{" ".join(paths)}" stroke="{(_TEAL, _INK)[i]}" fill="{fill}" '
                          'stroke-width=".35" fill-rule="evenodd" stroke-linejoin="round"/>')
    return "".join(result)+"</g>"


def _view(section, x, y, width, scale, cx, cy, clip, detail):
    out = [_box(x, y, width, 68, "#fbfcfd", "#c6d1d7"),
           f'<defs><clipPath id="{clip}"><rect x="{x}" y="{y}" width="{width}" height="68"/></clipPath>']
    for i, (color, bg, deg) in enumerate([(_TEAL, "#e2f3ef", 45), (_INK, "#eaf0f5", -45)]):
        out.append(f'<pattern id="{clip}h{i}" width="2.5" height="2.5" patternUnits="userSpaceOnUse" '
                   f'patternTransform="rotate({deg})"><rect width="2.5" height="2.5" fill="{bg}"/>'
                   f'<path d="M1 0V2.5" stroke="{color}" stroke-width=".14"/></pattern>')
    out.extend(["</defs>", _profile(section, cx, cy, scale, clip)])
    if detail:
        (a, b), (c, d) = [(cx+scale*u, cy-scale*v) for u, v in section["witness_uv_mm"]]
        out.append(f'<path d="M{a},{b}L{c},{d}" stroke="{_ACCENT}" stroke-width=".55"/>')
        for u, v in [(a, b), (c, d)]:
            out.append(f'<circle cx="{u}" cy="{v}" r=".8" fill="{_ACCENT}" stroke="white" stroke-width=".2"/>')
    else:
        out.append(f'<circle cx="{cx}" cy="{cy}" r="3" stroke="{_ACCENT}" fill="none" stroke-width=".4"/>')
    return "".join(out)


def _panel(x, y, number, key, row, ids, prefix):
    s = row["sections"][key]
    title = "起点" if key == "Start" else "终点"
    a, b = (ids[k] for k in row["paths"])
    out = [_box(x, y, 197, 95), _box(x, y, 197, 12, "#edf3f6", "none"),
           _text(x+4, y+8, f"{number:02}   {title}   /   {a}  +  {b}", 4.25)]
    if s["status"] != "review":
        out.append(_text(x+98, y+51, "无可核对剖面  /  "+s["status"], 4.5, _ACCENT, "middle"))
        return "".join(out)
    out.append(_text(x+193, y+8.3, f'三维净距   {s["distance_mm"]:.5g} mm', 4.8, _ACCENT, "end"))
    pts = [p for part in s["contours_uv_mm"] for body in part for line in body for p in line]
    xs, ys = zip(*pts)
    scale = min(78/max(1e-6, max(xs)-min(xs)), 60/max(1e-6, max(ys)-min(ys)))
    cx = x+46-scale*(min(xs)+max(xs))/2
    cy = y+49+scale*(min(ys)+max(ys))/2
    clip = f"{prefix}_{key}_{number}"
    detail = min(60, 28/s["distance_mm"])
    out.append(_view(s, x+3, y+15, 86, scale, cx, cy, clip+"a", False))
    out.append(_view(s, x+92, y+15, 102, detail, x+143, y+49, clip+"b", True))
    xyz = "  /  ".join(f"{value:.6g}" for value in s["origin_mm"])
    out.append(_text(x+4, y+91, "剖切中心 XYZ    "+xyz, 3.45))
    out.append(_text(x+193, y+91, "局部  /  最近点对", 3.45, _ACCENT, "end"))
    return "".join(out)


def sweep_sheets(spec, sweep, gap):
    """Use trial member IDs, even when two instances share the same file."""
    if len(spec.trial.revision) > 12 or not spec.trial.revision.isprintable():
        raise ValueError("use a printable revision up to 12 characters for section sheets")
    ids = {v: k for k, v in sweep["trial"]["occurrences"].items()}
    rows = sweep["pairs"]
    pages = []
    for index in range(0, len(rows), 2):
        number = f"{spec.trial.prefix}-G{index//2+1:02}"
        out = ['<svg xmlns="http://www.w3.org/2000/svg" width="420mm" height="297mm" viewBox="0 0 420 297">',
               '<g font-family="Microsoft YaHei,Arial,sans-serif">', _box(7, 7, 406, 283, "white"),
               _text(12, 19, "平移净距复核    /    "+number, 6.5),
               _text(12, 27, "单位 mm    ·    各图独立剖切    ·    仅供查验，禁止量图"),
               _text(228, 21, "随动件", 4.5, _TEAL), _text(261, 21, "邻件", 4.5),
               _text(407, 21, "复核草稿   /   禁止投产", 5, _ACCENT, "end")]
        for i, row in enumerate(rows[index:index+2]):
            for j, key in enumerate(("Start", "End")):
                out.append(_panel(11+201*i, 32+99*j, index+i+1, key, row, ids, spec.trial.prefix))
        tail = sweep["common_tail"]
        # Round the lower bound down, never display an enlarged margin.
        bound = "待核" if not tail else f'{math.floor(tail["lower_mm"]*10000)/10000:.4f} mm'
        out += [_box(11, 230, 398, 14, "#e3f3ef", "none"),
                _text(15, 239, f"要求净距 {gap:g} mm     /     另扣误差 {spec.distance_error_mm:g} mm"
                      f"     /     候选对共同尾段下界 {bound}     /     阶段状态 {sweep['status']}", 4.3, _TEAL)]
        for j, sample in enumerate((rows[0]["samples"][0], rows[0]["samples"][-1])):
            xyz = "  /  ".join(f"{value:.7g}" for value in sample["offsets_mm"][0])
            out.append(_text(12+200*j, 253, ("起点", "终点")[j]+"累计位移 XYZ    "+xyz))
        out += [_text(12, 262, "剖面按局部 UV 展示。按实例编号核对试装清单及坐标，尾段下界不代表全程。组内、静止件和原生加工另核。"),
                _box(11, 268, 398, 17), _text(16, 279, "图号    "+number, 4.5),
                _text(148, 279, "版次    "+spec.trial.revision, 4.5), _text(235, 279, "设计    AI", 4.5),
                _text(293, 279, "审核    待审", 4.5), _text(400, 279, f"{index//2+1} / {(len(rows)+1)//2}", 4.5, anchor="end"),
                "</g></svg>"]
        pages.append(dict(number=number, designer="AI", revision=spec.trial.revision, svg="".join(out)))
    return pages
