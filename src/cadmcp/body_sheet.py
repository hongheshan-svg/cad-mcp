"""Fixed-plane review of a moving multi-solid assembly, at one scale across stages."""
import math

from .gap_sheet import _ACCENT, _INK, _box, _loops, _text
from .learn.gap_section import section_lines


_COLORS = ("#364f68", "#a54813", "#008174", "#664aa6", "#946804", "#0f70a8", "#9e386c", "#58731c")


def _sheet(spec, name, poses, view, groups, check, number):
    cx, cy, scale = view
    datum = "滑块安装面贴合试算，位移从修正起点算" if check["initial_body_shifts_mm"] else "起末位同一视窗"
    axis = "XYZ".index(spec.normal)
    u, v = "XYZ"[(axis+1) % 3], "XYZ"[(axis+2) % 3]
    output = ['<svg xmlns="http://www.w3.org/2000/svg" width="420mm" height="297mm" viewBox="0 0 420 297">',
              '<g font-family="Microsoft YaHei,Arial,sans-serif">', _box(7, 7, 406, 283, "white"),
              _text(13, 19, "分动剖面复核    /    "+name, 6.6),
              _text(13, 27, f"装配 {spec.normal} = {spec.coordinate_mm:.8g} mm    /    +{u} 向右   +{v} 向上"
                    f"    /    {datum}，禁止量图"),
              _text(406, 21, "局部复核草稿   /   禁止投产", 5, _ACCENT, "end")]
    for j, pose in enumerate(poses):
        y = 32+j*99
        output += [_box(12, y, 253, 96), _box(268, y, 140, 96),
                   _text(16, y+7, ("起点", "终点")[j], 4.2),
                   _text(273, y+9, "随动组", 4.1), _text(404, y+9, "累计位移 XYZ  (mm)", 4.1, _INK, "end")]
        for i, group in enumerate(groups):
            xyz = "   /   ".join(f"{x:.6g}" for x in pose["offsets_mm"][group])
            output += [_box(273, y+16+i*10, 4, 4, _COLORS[i], "none"),
                       _text(280, y+19.5+i*10, group, 3.5, _COLORS[i]),
                       _text(404, y+19.5+i*10, xyz, 3.55, _INK, "end")]
        for member in pose["members"]:
            if not member["lines"]:
                continue
            lines, closed = _loops(member["lines"])
            color = _COLORS[groups.index(member["group"])]
            paths = ["M"+"L".join(f"{138.5+(a-cx)*scale:.4f},{y+50-(b-cy)*scale:.4f}" for a, b in line)
                     + ("Z" if closed else "") for line in lines]
            fill = color if closed else "none"
            output.append(f'<path d="{" ".join(paths)}" stroke="{color}" stroke-width=".3" '
                          f'fill="{fill}" fill-opacity=".15" fill-rule="evenodd" stroke-linejoin="round"/>')
        if not any(m["lines"] for m in pose["members"]):
            output.append(_text(138, y+50, "此位置无剖切轮廓", 4, _ACCENT, "middle"))
    stage = check["stages"][name]
    states = {"overlap": "采样存在重叠", "below_clearance": "采样净距不足", "separated": "候选对区间达标",
              "unresolved": "仍有待核区间", "conflicting_zero": "求交矛盾", "no_box_candidates": "未命中包络疑点"}
    pending = sum(c["status"] not in ("separated", "below_clearance") for r in stage["pairs"] for c in r["cells"])
    output += [_box(12, 231, 396, 14, "#eff4f6", "none"),
               _text(16, 240, f'候选实体对 {len(stage["pairs"])}    /    要求净距 {check["clearance_mm"]:g} mm'
                     f'    /    另扣误差 {check["distance_error_mm"]:g} mm    /    {states[stage["status"]]}'
                     f'    /    待核区间 {pending}', 4.45),
               _text(13, 253, "仅画入本次候选零件。切面以外的几何不显示，颜色对应随动组。净距结论按三维实体及所选时序计算。"),
               _text(13, 261, "初始接触、导向配合与自由间隙分别核实。组内连接、驱动行程、变形和安全互锁须另核。"),
               _box(12, 267, 396, 18), _text(16, 278.5, "图号   "+number, 4.5),
               _text(151, 278.5, "版次   "+spec.revision, 4.5), _text(260, 278.5, "设计   AI", 4.5),
               _text(365, 278.5, "审核   待审", 4.5), "</g></svg>"]
    return "".join(output)


def motion_sections(spec, requests, placed, matrices, body_groups, check):
    groups = sorted({g for k in placed for g in body_groups[k]})
    if (len(groups) > 8 or any(len(g) > 12 or not g.isprintable() for g in [*groups, spec.revision])
            or any(len(k) > 24 or not k.isprintable() for k in requests)):
        raise ValueError("use up to eight groups, 12-character group names and revision, 24-character stage names")
    i = "XYZ".index(spec.normal)
    normal = [float(j == i) for j in range(3)]
    origin = [a*spec.coordinate_mm for a in normal]
    budget = [50000]
    deflection = .005
    points, cache = [], {}

    def project(point):
        if not all(map(math.isfinite, point)) or abs(point[i]-spec.coordinate_mm) > 1e-4:
            raise ValueError("invalid section coordinate")
        return [point[(i+1) % 3], point[(i+2) % 3]]

    def pose(offsets):
        xyz = {g: list(map(float, offsets[g])) for g in groups}
        members = []
        for path, solids in placed.items():
            for j, solid in enumerate(solids):
                group = body_groups[path][j]
                initial = check["initial_body_shifts_mm"]
                offset = [v+(initial[path][j][a] if path in initial else 0.) for a, v in enumerate(xyz[group])]
                key = path, j, tuple(offset)
                if key not in cache:
                    lines = section_lines(solid, offset, origin, normal, project, budget, deflection)
                    if lines is None:
                        raise ValueError("cannot section body "+path)
                    points.extend(p for line in lines for p in line)
                    cache[key] = lines
                matrix = [list(row) for row in matrices[path][:3]]
                for row, shift in zip(matrix, offset):
                    row[3] += shift
                members.append(dict(path=path, group=group, body_index=j,
                                    step_body_id=check["bindings"][path]["step_body_ids"][j],
                                    matrix_mm=matrix, lines=cache[key]))
        return dict(offsets_mm=xyz, members=members)

    stages = {k: [pose(start), pose(end)] for k, (start, end, _) in requests.items()}
    if not points:
        raise ValueError("section plane misses all candidate solids")
    x, y = zip(*points)
    scale = min(243/max(1e-6, max(x)-min(x)), 84/max(1e-6, max(y)-min(y)))
    view = (max(x)+min(x))/2, (max(y)+min(y))/2, scale
    sheets = []
    for j, (name, poses) in enumerate(stages.items(), 1):
        number = f"{spec.prefix}-M{j:02}"
        sheets.append(dict(stage=name, number=number, revision=spec.revision, designer="AI",
                           svg=_sheet(spec, name, poses, view, groups, check, number)))
    return dict(normal=spec.normal, coordinate_mm=spec.coordinate_mm, deflection_mm=deflection,
                poses=stages, sheets=sheets, production_release=False)
