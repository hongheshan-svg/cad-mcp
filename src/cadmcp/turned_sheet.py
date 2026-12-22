"""A3 feature schedule and two material sections, nominal part-local dimensions."""
from html import escape

from .port_sheet import _fmt


def _annotation_pitch(labels):
    if len(labels) > 18:
        return 4.55
    if len(labels) > 16:
        return 4.85
    if len(labels) > 15:
        return 5.4
    if len(labels) > 13:
        return 5.8
    return 6.75 if len(labels) > 11 else 8


def feature_rows(profiles):
    def stations(label, axis, offset, points):
        for (a, r), (b, s) in zip(points, points[1:]):
            if b > a:
                yield (label, axis, offset, a, b, 2*r, 2*s)

    yield from stations("外圆", "X", 0, profiles["outer"])
    for i, (a, b, u, v) in enumerate(profiles["flats"], 1):
        yield (f"F{i}", "X", None, a, b, u, v)
    for i, (axis, offset, points) in enumerate(profiles["bores"], 1):
        yield from stations(f"B{i}", "XYZ"[axis], offset, points)
    for x, radius, size, outer, tangent in profiles.get("rims", []):
        yield ("外圆角" if outer else "内圆角", "X", "R"+_fmt(size), tangent, x, 2*radius,
               round(2*(radius-size if outer else radius+size), 6))


def chamfered_spacer(rows):
    """Recognize one coaxial ring with four equal straight 45-degree chamfers."""
    from decimal import Decimal

    if len(rows) != 6 or [r[:3] for r in rows] != [("外圆", "X", 0)]*3 + [("B1", "X", 0)]*3:
        return None
    profiles = [tuple(Decimal(str(x)) for x in row[3:]) for row in rows]
    a, b, tip, od = profiles[0]
    c, d, _, _ = profiles[2]
    size = b-a
    bore = profiles[4][2]
    mouth = bore+2*size
    if not (size > 0 and b < c and d-c == size and 0 < bore < mouth < tip == od-2*size):
        return None
    if profiles[1:] != [(b, c, od, od), (c, d, od, tip), (a, b, mouth, bore),
                        (b, c, bore, bore), (c, d, bore, mouth)]:
        return None
    return dict(length_mm=float(d-a), outer_mm=float(od), bore_mm=float(bore), chamfer_mm=float(size),
                end_land_width_mm=float((tip-mouth)/2),
                note=f"两端内外圆共 4 处倒角　{size.normalize():f} × 45°")


def flanged_locator(rows):
    """Two straight OD lands, one planar shoulder and five equal 45 degree chamfers."""
    from decimal import Decimal

    if len(rows) != 8 or [r[:3] for r in rows] != [("外圆", "X", 0)]*5 + [("B1", "X", 0)]*3:
        return None
    segments = [tuple(Decimal(str(x)) for x in row[3:]) for row in rows]
    outer, inner = segments[:5], segments[5:]
    reverse = outer[1][2] < outer[3][2]
    if reverse:
        outer, inner = [[(-b, -a, v, u) for a, b, u, v in reversed(group)] for group in (outer, inner)]
    a, b, tip, flange = outer[0]
    c, shoulder, _, _ = outer[2]
    _, d, neck, _ = outer[3]
    end = outer[4][1]
    size = b-a
    bore = inner[1][2]
    mouth = bore+2*size
    if not (a < b < c < shoulder < d < end and shoulder-c == end-d == size
            and 0 < bore < mouth < neck-2*size < neck < tip == flange-2*size):
        return None
    if outer[1:] != [(b, c, flange, flange), (c, shoulder, flange, tip),
                     (shoulder, d, neck, neck), (d, end, neck, neck-2*size)]:
        return None
    if inner != [(a, b, mouth, bore), (b, d, bore, bore), (d, end, bore, mouth)]:
        return None
    return dict(flange_side="high_x" if reverse else "low_x", flange_mm=float(flange),
                neck_mm=float(neck), bore_mm=float(bore), chamfer_mm=float(size),
                flange_length_mm=float(shoulder-a), shoulder_x_mm=float(-shoulder if reverse else shoulder),
                shoulder_width_mm=float((tip-neck)/2), neck_end_width_mm=float((neck-2*size-mouth)/2),
                note=f"法兰外缘两处、定位段外端一处、孔口两处　5 × {size.normalize():f} × 45°")


def _scale(width, height, limit_x, limit_y):
    return next((s for s in (20, 10, 5, 4, 2.5, 2, 1, .5, .25, .2, .1, .05, .02, .01)
                 if width*s <= limit_x and height*s <= limit_y), None)


def _ratio(scale):
    return f"{scale:g}∶1" if scale >= 1 else f"1∶{1/scale:g}"


def _page(info, source, rows, index, count, axial, cross, limits, scale, second, digest, labels, *, has_evidence):
    start, end, radius = limits
    x, loops, area = cross
    parts = ['<svg xmlns="http://www.w3.org/2000/svg" width="420mm" height="297mm" viewBox="0 0 420 297">',
             '<defs><pattern id="hatch" width="3" height="3" patternUnits="userSpaceOnUse">'
             '<path d="M0 3L3 0" stroke="#6c97a4" stroke-width=".18"/></pattern></defs>',
             '<rect width="420" height="297" fill="white"/>',
             '<g font-family="Microsoft YaHei,Arial" fill="#14344e">',
             '<rect x="10" y="10" width="400" height="277" fill="none" stroke="#173c55" stroke-width=".5"/>']
    add = parts.append

    def line(a, b, c, d, dash="", color="#365468"):
        add(f'<path d="M{a} {b}L{c} {d}" stroke="{color}" stroke-width=".22" stroke-dasharray="{dash or "none"}"/>')

    def text(a, b, label, size=3.5, anchor="start", color="#14344e"):
        add(f'<text x="{a}" y="{b}" font-size="{size}" text-anchor="{anchor}" fill="{color}">{escape(str(label))}</text>')

    def section(paths, cx, cz, k, mid=0):
        d = " ".join("M"+" L".join(f"{cx+(u-mid)*k:.4f} {cz-v*k:.4f}" for u,v in loop)+" Z" for loop in paths)
        add(f'<path d="{d}" fill="url(#hatch)" fill-rule="evenodd" stroke="#132e43" stroke-width=".45"/>')

    line(10, 30, 410, 30)
    line(244, 30, 244, 287)
    line(10, 176, 244, 176)
    text(16, 23, info.title, 6)
    text(237, 23, info.part_no, 4.8, "end")
    text(251, 23, "名义几何复核图　/　A3", 4.5)
    text(403, 23, "待复核　禁止投产", 4.4, "end", "#aa4028")
    text(16, 40, "轴向剖面　XZ　　"+_ratio(scale), 4)
    text(125, 40, "最大外径 Φ"+_fmt(radius*2), 3.6, "middle")
    text(237, 40, "+X 向右　+Z 向上", 3.4, "end")
    mid = (start+end)/2
    x0, x1 = 130-(end-start)*scale/2, 130+(end-start)*scale/2
    section(axial, 130, 99, scale, mid)
    line(x0-6, 99, x1+6, 99, "8 2 1 2")
    spacer = chamfered_spacer(rows)
    locator = flanged_locator(rows)
    if (spacer or locator) and x0 >= 58 and x1 <= 201:
        ring = spacer or locator
        face, opposite, side = (x1, x0, 1) if locator and locator["flange_side"] == "high_x" else (x0, x1, -1)
        diameters = [(side, face, ring["bore_mm"], 20)]
        if locator:
            diameters.extend([(side, face, ring["flange_mm"], 37), (-side, opposite, ring["neck_mm"], 20)])
            shoulder = face-side*locator["flange_length_mm"]*scale
            for u in (face, shoulder):
                line(u, 99-radius*scale, u, 54)
                line(u-1.2, 57.2, u+1.2, 54.8)
            line(shoulder, 56, face+side*15, 56)
            text(face+side*12, 54, _fmt(locator["flange_length_mm"]), 4, "middle")
        else:
            diameters.append((-side, opposite, ring["outer_mm"], 22))
        for side, face, diameter, offset in diameters:
            column = face+side*offset
            half = diameter*scale/2
            start_x = face-side*ring["chamfer_mm"]*scale
            for y in (99-half, 99+half):
                line(start_x, y, column+side*2, y)
                line(column-1.3, y+1.3, column+1.3, y-1.3)
            line(column, 99-half, column, 99+half)
            add(f'<text transform="translate({column-2} 99) rotate(-90)" font-size="4" '
                f'text-anchor="middle">Φ{_fmt(diameter)}</text>')
    mark = 130+(x-mid)*scale
    line(mark, 49, mark, 149, "5 2", "#00857b")
    for h in (48, 154):
        text(mark, h, "A", 4, "middle", "#00857b")
    for h in (50, 148):
        line(mark+7, h, mark, h, color="#00857b")
        add(f'<path d="M{mark} {h}l3 -1v2Z" fill="#00857b"/>')
    for a in (x0, x1):
        line(a, 99+radius*scale+2, a, 167)
        line(a-1.4, 165.4, a+1.4, 162.6)
    line(x0, 164, x1, 164)
    if locator and x1-x0 < 12:
        line(x1, 164, x1+15, 164)
        text(x1+12, 162, _fmt(end-start), 4, "middle")
    else:
        text(130, 162, _fmt(end-start), 4, "middle")
    text(16, 187, "A–A　YZ　　"+_ratio(second), 4)
    section(loops, 67, 235, second)
    line(20, 235, 114, 235, "8 2 1 2")
    line(67, 191, 67, 279, "8 2 1 2")
    text(121, 204, f"剖切位置　X = {_fmt(x)} mm", 4)
    text(121, 215, f"实体截面积　{area:.5g} mm²")
    text(121, 226, "横截面 +Y 向右，+Z 向上。")
    text(121, 240, "坐标基准为回放零件局部坐标系。")
    text(121, 251, "B 为孔切除，表内坐标按轴正向排列。")
    text(121, 262, "F 为铣削，末两列为带符号的 Z 值。")
    if any(str(row[0]).endswith("圆角") for row in rows):
        text(121, 273, "圆角列两切点 X，直段按倒圆前计。", 3.2)
    else:
        text(121, 273, "孔锥尖为几何推算，实际钻深另核。")
    text(250, 40, "特征表　/　外圆与孔末两列为直径", 4)
    columns = [259, 275, 292, 315, 339, 365, 391]
    add('<rect x="248" y="45" width="158" height="9" fill="#e0edf1"/>')
    for j, row in enumerate([("特征", "轴", "轴偏置", "起点", "终点", "起径/Z", "终径/Z"), *rows]):
        for i, (col, value) in enumerate(zip(columns, row)):
            val = "—" if value is None else (_fmt(value or 0) if isinstance(value, (int, float)) else value)
            if len(val) > (8 if i == 2 else 11):
                raise ValueError("coordinate exceeds schedule width")
            text(col, 51+j*9, val, 3.2, "middle")
        line(248, 54+j*9, 406, 54+j*9)
    line(244, 222, 410, 222)
    for i, label in enumerate(labels):
        y = 217 - _annotation_pitch(labels)*(len(labels)-1-i)
        if i == 0:
            add(f'<rect x="248" y="{y-4.5}" width="158" height="6" fill="#def3ed"/>')
        text(251, y, label, 3.5, color="#00665e" if i == 0 else (
            "#aa4028" if label.startswith("轴向尺寸与 STEP") else "#14344e"))
    reminder = "未摘录要求见源图。" if has_evidence else "未标螺纹及公差。"
    text(250, 231, "偏置栏　X 孔取 Z，Z 孔取 X，圆角取 R。"+reminder)
    text(250, 241, "原始 STEP" if source.origin == "reference" else "重建 STEP", 3.5)
    text(286, 241, source.expected_sha256[:24])
    text(250, 251, "回放特征　"+digest[:24])
    line(244, 259, 410, 259)
    text(250, 270, "设计　AI　　　 单位　mm　　　 页次　"+f"{index+1} / {count}", 4.3)
    text(250, 280, "SolidWorks 指令离线回放　/　未实机验证")
    return "".join(parts)+"</g></svg>"


def turned_sheet(info, source, plan, evidence=None, pdf=None, neighbor=None, companion=None, *, native_layout=False):
    if plan["status"] != "offline_replayed":
        return dict(status="withheld", reasons=plan["reasons"], pages=[])
    import hashlib
    import json
    from .adapters.native import NativeOp
    from .adapters.solidworks.port_body import replay_port_geometry
    from .learn.port_body import axial_section
    from .learn.turned_step import transverse_section

    ops = [NativeOp(**op) for op in plan["operations"]]
    profiles = plan["profiles"]
    shape = replay_port_geometry(ops)
    props = ops[2].args["properties"]
    digest = hashlib.sha256(json.dumps(profiles, sort_keys=True).encode()).hexdigest()
    if digest != props["CADMCP_SPEC_SHA256"] or source.expected_sha256 != props["CADMCP_SOURCE_SHA256"]:
        return dict(status="withheld", reasons=["sheet_source_mismatch"], pages=[])
    rows = list(feature_rows(profiles))
    points = profiles["outer"]
    limits = (points[0][0], points[-1][0], max(r for _, r in points))
    length, diameter = limits[1]-limits[0], 2*limits[2]
    scale = _scale(length, diameter, 194, 92)
    second = _scale(diameter, diameter, 82, 82)
    locator = flanged_locator(rows)
    if not scale or not second or min(length, diameter)*scale < (6 if locator else 10):
        return dict(status="withheld", reasons=["section_scale"], pages=[])
    tool = None
    comparisons = []
    fit = None
    labels = []
    if evidence:
        from .turned_evidence import checked_labels

        try:
            if evidence.spanner and not (neighbor and companion and evidence.mating_land
                                         and evidence.mating_land.insertion_profile):
                raise ValueError("spanner_requires_thread_companion_and_insertion")
            from .axial_callouts import compare_callouts, symbol_notes

            labels = checked_labels(evidence, pdf, info, source, rows, comparisons)
            compare_callouts(comparisons, rows)
            labels.extend(symbol_notes(comparisons))
            if any(r["status"] == "review_required" for r in comparisons):
                labels.append("轴向尺寸与 STEP 有差异，须按源图复核引出位置。")
            if evidence.mating_land:
                from .mating_land import land_labels, screen_land

                fit = screen_land(evidence.mating_land, evidence.bore_tolerances, rows)
                labels.extend(land_labels(evidence.mating_land, fit))
                if evidence.mating_land.insertion_profile:
                    from .axial_insertion import insertion_labels, insertion_review

                    sweep = insertion_review(evidence.mating_land, evidence.bore_tolerances, rows)
                    fit["insertion"] = sweep
                    labels.extend(insertion_labels(sweep))
                    if neighbor:
                        from .learn.insertion_neighbor import neighbor_labels, review_neighbor

                        check = None
                        if companion:
                            from .turned_evidence import companion_review

                            thread = companion_review(*companion, neighbor[0], info, evidence)
                            check = shape, rows, thread
                        hollow = None
                        if evidence.mating_land.hollow_insert:
                            from .hollow_insert import insert_profiles

                            hollow = shape, insert_profiles(evidence.mating_land)["bore"]
                        result = review_neighbor(evidence.mating_land.insertion_profile, sweep, *neighbor,
                                                 host_check=check, hollow=hollow)
                        sweep["neighbor"] = result
                        labels.extend(neighbor_labels(result))
                        if evidence.spanner:
                            from .spanner import spanner_review

                            tool = spanner_review(evidence.spanner, profiles, result)
                            if "handle_screen" in tool:
                                from .handle_sweep import bore_screen

                                screen = tool["handle_screen"]
                                screen["coaxial_checks"] = bore_screen(
                                    evidence.spanner.handle_scene, screen, evidence.mating_land,
                                    rows, evidence.bore_tolerances)
                            result["spanner"] = tool
        except ValueError as exc:
            return dict(status="withheld", reasons=["purchase_review"], detail=str(exc),
                        pages=[], production_release=False)
    # Table ends at 54 + 9*size. Leave 2 mm above the first annotation bar.
    spacer = chamfered_spacer(rows)
    if locator:
        labels.extend([locator["note"], f"法兰厚 {locator['flange_length_mm']:g} mm　肩面平环宽 {locator['shoulder_width_mm']:g} mm",
                       f"定位段端面平环宽 {locator['neck_end_width_mm']:g} mm　配合与公差待核"])
    if spacer:
        labels.extend([spacer["note"], f"端面平环宽 {spacer['end_land_width_mm']:g} mm　公差及用途待核"])
    size = min(18, int((217-6-2-54-_annotation_pitch(labels)*(len(labels)-1))//9))
    schedule_count = (len(rows)+size-1)//size
    handle = tool.get("handle_screen") if tool else None
    count = schedule_count+int(tool is not None)+int(handle is not None)
    try:
        axial, cross = axial_section(shape), transverse_section(shape, profiles)
        pages = [_page(info, source, rows[i*size:(i+1)*size], i, count, axial, cross, limits, scale, second, digest, labels,
                       has_evidence=evidence is not None)
                 for i in range(schedule_count)]
        if tool:
            from .spanner_sheet import spanner_page

            pages.append(spanner_page(info, evidence.spanner, tool, result, axial, limits, count, digest,
                                      schedule_count+1))
            if handle:
                from .spanner_sheet import handle_page

                pages.append(handle_page(info, evidence.spanner.handle_scene, handle, count, digest))
    except (ValueError, RuntimeError) as exc:
        return dict(status="withheld", reasons=["section_review"], detail=str(exc), pages=[])
    layout = {}
    if native_layout:
        from .turned_layout import section_layout

        try:
            layout["section_layout"] = section_layout(rows, cross[0], axial, evidence, comparisons)
        except ValueError as exc:
            layout["layout_issue"] = str(exc)
    if locator:
        layout["locator"] = locator
    if spacer:
        layout["spacer"] = spacer
    return dict(status="review_only", designer="AI", spec_sha256=digest, source_sha256=source.expected_sha256,
                section_x_mm=cross[0], area_mm2=cross[2], scale=scale, transverse_scale=second,
                rows=rows, pages=pages, production_release=False,
                axial_comparisons=comparisons, mating_fit=fit, evidence=evidence.model_dump(exclude={"file"}) if evidence else None, **layout)
