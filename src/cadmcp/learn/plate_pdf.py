"""Compare text candidates from a companion PDF with solid-only STEP evidence."""
from __future__ import annotations

from collections import Counter
from contextlib import closing
import hashlib
import math
import re
import unicodedata

from .production_titles import a4_template

_NUM = r"\d{1,5}(?:\.\d{1,6})?"
_COUNT = r"([1-9]\d{0,2})\s*[-×X]\s*"
_DIA = r"[ΦØ⌀]?\s*"
_SEAT = re.compile(_COUNT + _DIA + f"({_NUM})" + r"\s+(?:深|↧)?\s*" + f"({_NUM})")
_COUNTS = re.compile(_COUNT + _DIA + f"({_NUM})")
_THRU = re.compile(_DIA + f"({_NUM})" + r"\s*(?:THRU|通孔?)")
_THREAD = re.compile(rf"(?:{_COUNT})?M\s*({_NUM})(?:\s*[*×X]\s*({_NUM}))?(?:\s*(THRU|通孔?))?")
_UPPER = re.compile(rf"(?:{_COUNT})?{_DIA}({_NUM})\s*([+-]{_NUM})")
_LOWER = re.compile(rf"[+-]{_NUM}")


_PILOT_DP = re.compile(rf"(?:{_COUNT})?{_DIA}({_NUM})\s*(?:THRU|通孔?)")
_SEAT_DP = re.compile(rf"{_DIA}({_NUM})\s*[X×]\s*({_NUM})\s*DP\.?(?:\s+({_NUM}))?")


def _aligned_dp(tp):
    """Pair stacked pilot/DP labels, isolating distant dimensions merged by PDF text order."""
    if not tp.count_chars():
        return []
    if tp.count_chars() > 100_000:
        raise ValueError("excessive companion drawing text")
    text = tp.get_text_range(0, tp.count_chars())
    if len(text) != tp.count_chars():
        return []
    previous = None
    seats = []
    for line in re.finditer(r"[^\r\n]+", text):
        raw = line[0].strip()
        if raw == "技术要求":
            break
        if not raw:
            continue
        value = unicodedata.normalize("NFKC", raw).upper()
        if len(raw) != len(value) or len(raw) > 80:
            previous = None
            continue
        offset = line.start()+line[0].index(raw)
        current = _SEAT_DP.fullmatch(value)
        if previous and current:
            pilot, start = previous
            count, bore = int(pilot[1] or 1), float(pilot[2])
            seat, depth = float(current[1]), float(current[2])
            tail = current.start(3) if current[3] else len(value)
            first = [tp.get_charbox(start+j) for j, ch in enumerate(pilot[0]) if not ch.isspace()]
            second = [tp.get_charbox(offset+j) for j, ch in enumerate(value[:tail]) if not ch.isspace()]
            height = max(y1-y0 for _, y0, _, y1 in first+second)

            def aligned(boxes):
                return (max(b[1] for b in boxes)-min(b[1] for b in boxes) <= height*.6
                        and all(0 < b[0]-a[0] < height*4 for a, b in zip(boxes, boxes[1:])))

            if (0 < bore < seat and depth > 0 and height > 0 and aligned(first) and aligned(second)
                    and .8*height < first[0][1]-second[0][1] < 3*height
                    and min(first[-1][2], second[-1][2])-max(first[0][0], second[0][0]) > height
                    and (not current[3] or all(abs(tp.get_charbox(offset+j)[1]-second[0][1]) > 3*height
                                               for j in range(tail, len(value))))):
                seats.append(dict(count=count, bore_mm=bore, seat_mm=seat, depth_mm=depth,
                                  text=[pilot[0], value[:tail].strip()], evidence="aligned_thru_dp"))
        pilot = _PILOT_DP.fullmatch(value)
        previous = (pilot, offset) if pilot else None
    return seats


def _field(lines, pattern):
    values = [m[1] for line in lines if (m := re.search(pattern, line))]
    if len(values) != 1:
        raise ValueError("missing or ambiguous drawing title field")
    return values[0]


def _register_limits(draft, limits, issues):
    """Screen one possible hub diameter. Text order alone never authorizes a fit."""
    if not limits or not any(f.get("feature") == "boss" and f.get("name") == "Register"
                             for f in draft["part"]["features"]):
        return
    from ..ir import PartSpec
    from ..ir.flange import resolved_flange
    from ..ir.resolve import resolve_part

    part = resolve_part(PartSpec.model_validate(draft["part"]))
    shape = resolved_flange(part)
    if not shape:
        return
    nominal = 2*shape["hub"]
    hits = [v for v in limits if v["count"] == 1 and abs(v["nominal_mm"]-nominal) <= 1e-6]
    if not hits:
        return
    issues.append("register_tolerance_requires_review")
    if len(hits) != 1 or hits[0]["seat_candidates"]:
        issues.append("register_tolerance_ambiguous")
        return
    limit, = hits
    lo = round(nominal+limit["lower_mm"], 6)
    hi = round(nominal+limit["upper_mm"], 6)
    nose = shape["sizes"][2]
    if lo <= 2*nose or lo > hi or hi/2 >= shape["plate"]-shape["sizes"][1]:
        issues.append("register_tolerance_invalid")
        return
    # Holes inside the hub lose clearance as the OD shrinks. The external
    # pilots of an annular flange lose clearance as the OD grows.
    inside = shape["bore"] is None
    envelopes = {row["target"]: row["diameter_mm"] for row in draft.get("sleeve_walls", ())}
    sites = []
    for h in part.holes:
        if not inside and h.face != "bottom":
            continue
        for inst in h.instances:
            target = f"{h.name}[{inst.index}]"
            radius = math.dist(inst.uv, shape["center"])
            diameter = h.max_dia if inside else h.drill
            outer = max(diameter, envelopes.get(target, diameter))
            gaps = [((d/2-nose-radius) if inside else (radius-d/2))-outer/2 for d in (lo, hi)]
            sites.append(dict(target=target, diameter_mm=outer, auxiliary_envelope=outer > diameter,
                              gap_mm=[round(min(gaps), 6), round(max(gaps), 6)]))
    least = min(s["gap_mm"][0] for s in sites)
    limit["register_candidate"] = dict(diameter_range_mm=[lo, hi], location="tip" if inside else "root",
                                       minimum_gap_mm=least, sites=sites, basis="diameter_only",
                                       visual_review_required=True)
    if least <= 0:
        issues.append("register_gap_contact")
    elif least < 2:
        issues.append("register_gap_thin")


def compare_text(draft, code, text, *, aligned_seats=(), cell_title=None, aligned_threads=()):
    if len(text) > 100_000:
        raise ValueError("excessive companion drawing text")
    lines = [unicodedata.normalize("NFKC", s).strip() for s in text.splitlines() if s.strip()]
    if cell_title is not None:
        from .purchase_plate import validate_identity

        title = cell_title
        validate_identity(title["code"], title["name"], title["model"], code)
    else:
        title = dict(code=_field(lines, r"^图\s*号\s+(\S+)$"),
                     model=_field(lines, rf"^(?:模型名称|{re.escape(a4_template().model.label)})\s+(\S+)$"),
                     revision=_field(lines, r"^版本号\s+(\S+)$"),
                     material=_field(lines, r"^材\s*质\s+(\S+)$"),
                     treatment=_field(lines, r"表面处理(?:\s+(.+))?$") or "")
        if any(title[k].casefold() != code.casefold() for k in ("code", "model")):
            raise ValueError("drawing or model code differs from STEP filename")
    starts = [i for i, line in enumerate(lines) if line in ("技术要求", "技术要求:")]
    if len(starts) != 1:
        raise ValueError("expected one technical notes section")
    body = [line.upper() for line in lines[:starts[0]]]
    notes = []
    for line in lines[starts[0]+1:]:
        if line.startswith("版本号"):
            break
        if re.search(r"^\d{1,3}[.、)]|公差|倒角|几何技术规范|粗糙度|热处理|数模", line):
            notes.append(line)
    seats = list(aligned_seats)
    limits = []
    threads = list(aligned_threads)
    for i, line in enumerate(body):
        if m := _THREAD.fullmatch(line):
            threads.append(dict(count=int(m[1] or 1), nominal_mm=float(m[2]), thru_marked=bool(m[4]),
                                pitch_candidate_mm=float(m[3]) if m[3] else None,
                                text=line))
        if i+1 == len(body):
            continue
        following = body[i+1]
        if (m := _UPPER.fullmatch(line)) and _LOWER.fullmatch(following):
            limits.append(dict(count=int(m[1] or 1), nominal_mm=float(m[2]), upper_mm=float(m[3]),
                               lower_mm=float(following), text=[line, following]))
        if (m := _SEAT.fullmatch(line)) and (b := _THRU.fullmatch(following)):
            seat, bore, depth = float(m[2]), float(b[1]), float(m[3])
        elif ((m := _COUNTS.fullmatch(line)) and (b := _COUNTS.fullmatch(following))
              and m[1] == b[1]):
            seat, bore, depth = float(m[2]), float(b[2]), None
        else:
            continue
        if seat > bore > 0:
            seats.append(dict(count=int(m[1]), seat_mm=seat, bore_mm=bore, depth_mm=depth,
                              text=[line, following]))

    issues = []
    if cell_title is not None:
        issues.append("cell_title_requires_review")
        if not title["model"]:
            issues.append("missing_model_name")
    if draft.get("detached_surfaces"):
        issues.append("detached_surface_outside_stock")
    if not title["treatment"]:
        issues.append("treatment_unspecified")
    if not seats:
        issues.append("no_seat_callout")
    if any(seat.get("face_mark") for seat in seats):
        issues.append("seat_face_requires_review")
    trial = draft["part"]["material"]
    if title["material"].casefold() != trial.casefold():
        issues.append("trial_material_differs")
    if re.search(r"([\u4e00-\u9fff])\1", title["treatment"]):
        issues.append("check_repeated_treatment_text")
    groups = [g for g in draft["part"]["features"] if g.get("type") == "counterbore"]
    params = draft["part"]["parameters"]
    measured = [dict(name=g["name"], count=g["pattern"]["count"] if "pattern" in g else len(g["positions"]),
                     bore_mm=g["size"],
                     seat_mm=params[g["counterbore"]["diameter"]], depth_mm=params[g["counterbore"]["depth"]])
                for g in groups]
    for group in measured:
        # Single lines are only candidates. Never infer location or depth from text order.
        counts = sorted({int(m[1]) for line in body if (m := _COUNTS.fullmatch(line))
                         and float(m[2]) == group["seat_mm"]})
        if counts and group["count"] not in counts and sum(
                g["seat_mm"] == group["seat_mm"] for g in measured) == 1:
            group["pdf_count_candidates"] = counts
            issues.append("seat_count_requires_review")
    for limit in limits:
        limit["seat_candidates"] = [g["name"] for g in measured if g["count"] == limit["count"]
                                    and g["seat_mm"] == limit["nominal_mm"]]
        if limit["seat_candidates"]:
            issues.append("seat_tolerance_requires_review")
    _register_limits(draft, limits, issues)
    for group in measured:
        group["candidates"] = [i for i, seat in enumerate(seats)
                               if seat["count"] == group["count"] and seat["seat_mm"] == group["seat_mm"]]
    # If there is only one group on each side, an exact pilot match can
    # expose a changed recess diameter. Never guess between several groups.
    if len(measured) == len(seats) == 1:
        group, seat = measured[0], seats[0]
        if (not group["candidates"] and group["count"] == seat["count"]
                and group["bore_mm"] == seat["bore_mm"] and seat.get("evidence") in {"aligned_thru_dp", "aligned_chinese_through"}):
            group["candidates"] = [0]
    uses = Counter(i for g in measured for i in g["candidates"])
    if len(uses) != len(seats):
        issues.append("unassigned_pdf_callout")
    for group in measured:
        hits = group["candidates"]
        if len(hits) != 1 or uses[hits[0]] != 1:
            issues.append("ambiguous_or_missing_seat")
            continue
        seat = seats[hits[0]]
        if seat["depth_mm"] is None:
            issues.append("seat_depth_not_in_callout")
        for key in ("bore_mm", "seat_mm", "depth_mm"):
            if seat[key] is not None:
                delta = round(group[key]-seat[key], 6)
                group["step_minus_pdf_"+key] = delta
                if delta:
                    issues.append(key+"_conflict")

    walls = draft.get("sleeve_walls", [])
    for row in walls:
        if row["assessment"] in ("thin", "contact"):
            issues.append("sleeve_envelope_" + row["assessment"])
    sleeves = draft["coaxial_surfaces"]
    for thread in threads:
        if "pilot_mm" in thread:
            candidates = [g for g in draft["part"]["features"] if g.get("type") == "simple"
                          and g.get("depth") == "through" and g.get("face") in ("top", "bottom")
                          and isinstance(g.get("size"), (float, int))
                          and abs(g["size"]-thread["pilot_mm"]) <= 1e-5]
            thread["pilot_groups"] = [g["name"] for g in candidates]
            thread["pilot_count"] = sum(g["pattern"]["count"] if "pattern" in g else len(g["positions"])
                                        for g in candidates)
            if thread["count"] != thread["pilot_count"]:
                issues.append("thread_pilot_count_mismatch")
        if thread["pitch_candidate_mm"] is not None:
            issues.append("thread_pitch_requires_review")
        hits = [s for s in sleeves if math.isclose(s["surface_diameter_mm"], thread["nominal_mm"], abs_tol=1e-5)]
        thread["surface_count"] = len(hits)
        thread["spans_mm"] = [round(s["span_mm"], 6) for s in hits]
        if len(hits) != thread["count"] or sum(t["nominal_mm"] == thread["nominal_mm"] for t in threads) != 1:
            issues.append("thread_assignment_unresolved")
        elif hits and all("shell" in s for s in hits):
            shells = {s["shell"] for s in hits}
            targets = [row["target"] for row in walls if row["shell"] in shells]
            if (len(shells) == len(hits) == len(targets) == len(set(targets))
                    and {row["shell"] for row in walls if row["shell"] in shells} == shells):
                thread["candidate_targets"] = sorted(targets)
                thread["thread_confirmed"] = False
            else:
                issues.append("thread_assignment_unresolved")
        if thread["thru_marked"] and any(s["face"] != "both" for s in hits):
            issues.append("through_thread_partial_surface")
    if any(not any(math.isclose(s["surface_diameter_mm"], t["nominal_mm"], abs_tol=1e-5)
                   for t in threads) for s in sleeves):
        issues.append("surface_without_thread_callout")
    from ..general_tolerances import declarations, outcomes

    rows = declarations(notes)
    evidence = {}
    for field in ("general_tolerance", "general_geometric_tolerance"):
        grade, status = outcomes(rows, field)
        evidence[field] = dict(grade=grade, status=status)
        if status in ("invalid", "conflicting"):
            issues.append("tolerance_declaration_unresolved")
    return dict(status="hold" if issues else "review_only", production_release=False, sleeve_walls=walls,
                detached_surfaces=draft.get("detached_surfaces", []), tolerance_evidence=evidence,
                scope="single_page_text_candidates", visual_review_required=True, title=title,
                technical_text=notes,
                step_sha256=draft["step_sha256"], trial_material=trial, step_seats=measured,
                pdf_seats=seats, pdf_threads=threads, pdf_limits=limits, issues=sorted(set(issues)))


def _title_row_code(tp, text, code):
    """A detached drawing code may precede the title block in PDF content order."""
    if not re.search(r"(?m)^[ \t]*图[ \t]*号[ \t]*\r?$", text):
        return None
    count = tp.count_chars()
    if not 0 < count <= 100_000:
        return None
    raw = tp.get_text_range(0, count)
    if len(raw) != count:
        return None
    lines = list(re.finditer(r"[^\r\n]+", raw))
    labels = [m for m in lines if re.fullmatch(r"\s*图\s*号\s*", m[0])]
    if len(labels) != 1:
        return None
    label, = labels
    last = label.start()+len(label[0].rstrip())-1
    _, bottom, right, top = tp.get_charbox(last)
    height = top-bottom
    if not math.isfinite(height) or height <= 0:
        return None
    matches = []
    for line in lines:
        value = line[0].strip()
        if not value or line is label:
            continue
        start = line.start()+line[0].index(value)
        x, y, _, ymax = tp.get_charbox(start)
        if (0 < x-right <= 8*height and abs(y+ymax-bottom-top) <= height*.6):
            matches.append((start, value))
    if len(matches) != 1:
        return None
    start, value = matches[0]
    if value.casefold() != code.casefold() or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", value):
        return None
    previous = right
    for i in range(len(value)):
        x, y, x1, y1 = tp.get_charbox(start+i)
        # A hyphen has the same midline as the letters but a much smaller ink box.
        min_height = .02 if value[i] == "-" else .4
        if not (x > previous and x1 > x and min_height*height <= y1-y <= 1.6*height
                and abs(y+y1-bottom-top) <= height*.6 and (not i or x-previous <= 2*height)):
            return None
        previous = x
    return value


def compare_pdf(draft, code, data):
    import pypdfium2 as pdfium
    from ..pdf_delivery import _PDFIUM_LOCK

    try:
        with _PDFIUM_LOCK, closing(pdfium.PdfDocument(data)) as doc:
            if len(doc) != 1:
                raise ValueError("expected a single-sheet companion PDF")
            with closing(doc[0]) as page, closing(page.get_textpage()) as tp:
                aligned = _aligned_dp(tp)
                text = tp.get_text_bounded() or ""
                from .purchase_plate import purchase_callouts, purchase_title

                cells = purchase_title(page, tp, code)
                detached_code = None if cells else _title_row_code(tp, text, code)
                anchors = []
                seats, threads = purchase_callouts(tp, anchors=anchors) if cells else ([], [])
                from .thread_symbols import sheet_circles

                rings = sheet_circles(page, anchors) if anchors else []
    except pdfium.PdfiumError as exc:
        raise ValueError("cannot read companion PDF") from exc
    if detached_code:
        text = re.sub(r"(?m)^[ \t]*图[ \t]*号[ \t]*\r?$", "图 号 "+detached_code, text)
    comparison = compare_text(draft, code, text, aligned_seats=[*aligned, *seats],
                              cell_title=cells, aligned_threads=threads)
    if rings:
        comparison["sheet_circles"] = rings
    if anchors:
        from .counterbore_symbols import step_view

        view = step_view(draft, comparison)
        comparison["step_view"] = view
        if seats and view.get("counterbore_symbols", {}).get("status") != "candidate_match":
            comparison["issues"].append("step_counterbore_symbols_review")
    if cells:
        comparison["title_code_evidence"] = "a4_title_cells"
    if detached_code:
        comparison["title_code_evidence"] = "aligned_title_row"
        comparison["issues"].append("detached_title_requires_review")
        comparison["status"] = "hold"
    return dict(comparison, pdf_sha256=hashlib.sha256(data).hexdigest(), page=1)


def compare_variants(primary, companions):
    """Keep the chosen reference explicit. Different bytes never imply precedence."""
    seen = {primary["pdf_sha256"]}
    variants = []
    for other in sorted(companions, key=lambda item: item["pdf_sha256"]):
        if (other["step_sha256"] != primary["step_sha256"]
                or other["title"]["code"].casefold() != primary["title"]["code"].casefold()):
            raise ValueError("different drawing code or STEP source")
        if other["pdf_sha256"] in seen:
            continue
        seen.add(other["pdf_sha256"])
        changes = {}
        for key in ("revision", "material", "treatment", "name", "model", "mass_text"):
            left, right = primary["title"].get(key), other["title"].get(key)
            if left != right:
                changes[key] = dict(primary=left, alternate=right)
        for key in ("technical_text", "pdf_threads", "pdf_limits", "pdf_seats"):
            if primary[key] != other[key]:
                changes[key] = dict(primary=primary[key], alternate=other[key])
        if "technical_text" in changes:
            notes = changes["technical_text"]
            a, b = Counter(notes["primary"]), Counter(notes["alternate"])
            notes.update(primary_only=list((a-b).elements()), alternate_only=list((b-a).elements()))
        variants.append(dict(pdf_sha256=other["pdf_sha256"], revision=other["title"]["revision"],
                             same_revision="revision" not in changes, differences=changes,
                             issues=other["issues"]))
    if not variants:
        return primary
    issues = set(primary["issues"])
    for item in variants:
        issues.add("same_revision_pdf_variant" if item["same_revision"] else "different_pdf_revision")
        if "technical_text" in item["differences"]:
            issues.add("technical_requirements_differ")
    return dict(primary, variants=variants, status="hold", issues=sorted(issues), reference_authority="unresolved")


def bind_review(draft, comparison):
    """Carry the source pair and review warnings into the editable model and drawing."""
    if draft["step_sha256"] != comparison["step_sha256"]:
        raise ValueError("STEP comparison belongs to a different solid")
    notes = list(draft["drawing"]["notes"])
    if draft["part"].get("material_density_kg_m3") is not None:
        notes[1] = f"密度按 {draft['part']['material_density_kg_m3']:g} kg/m³ 试算，材料及工艺待核。"
    variants = comparison.get("variants", [])
    if variants:
        labels = {"revision": "版次", "material": "材料", "treatment": "表面处理",
                  "name": "名称", "model": "模型名称", "mass_text": "重量",
                  "technical_text": "技术要求", "pdf_threads": "螺纹", "pdf_limits": "尺寸偏差", "pdf_seats": "沉孔"}
        changed = {key for item in variants for key in item["differences"]}
        fields = "、".join(label for key, label in labels.items() if key in changed)
        warning = f"同图号原图的{fields}有差异，待核。" if fields else "同图号存在不同原图，核对版次和加工依据。"
        notes.insert(2, warning)
    if comparison["pdf_threads"]:
        notes = [n for n in notes if not n.startswith("同轴辅助曲面")]
        for thread in comparison["pdf_threads"][:8]:
            mark = "通" if thread["thru_marked"] else ""
            pitch = thread.get("pitch_candidate_mm")
            size = f"M{thread['nominal_mm']:g}" + (f"×{pitch:g}" if pitch is not None else "")
            notes.append(f"原图标注 {thread['count']}×{size}{mark}，螺纹及牙深待核。")
    for limit in comparison.get("pdf_limits", ()):
        if register := limit.get("register_candidate"):
            lo, hi = register["diameter_range_mm"]
            place = "端缘" if register["location"] == "tip" else "根部"
            notes.append(f"止口候选 Φ{lo:g}～{hi:g}，仅按直径试算{place}最小净距 "
                         f"{register['minimum_gap_mm']:g} mm，待核。")
        if limit["seat_candidates"]:
            notes.append(f"原图 {limit['count']}×Φ{limit['nominal_mm']:g} 偏差候选 "
                         f"{limit['upper_mm']:+g}/{limit['lower_mm']:+g}，位置待核。")
    conflicts = []
    for g in comparison["step_seats"]:
        if counts := g.get("pdf_count_candidates"):
            label = "、".join(map(str, counts))
            notes.append(f"Φ{g['seat_mm']:g} 原图数量候选 {label}，模型 {g['count']}，待核。")
        if any(g.get("step_minus_pdf_"+k) for k in ("bore_mm", "seat_mm", "depth_mm")):
            seat = comparison["pdf_seats"][g["candidates"][0]]
            if g.get("step_minus_pdf_bore_mm"):
                conflicts.append(f"孔径冲突，原图 Φ{seat['bore_mm']:g}，模型 Φ{g['bore_mm']:g}。")
            if g.get("step_minus_pdf_seat_mm"):
                conflicts.append(f"沉孔直径冲突，原图 Φ{seat['seat_mm']:g}，模型 Φ{g['seat_mm']:g}。")
            if g.get("step_minus_pdf_depth_mm"):
                conflicts.append(f"沉孔深度冲突，原图 {seat['depth_mm']:g}，模型 {g['depth_mm']:g}。")
    notes[2:2] = conflicts
    flags = {
        "detached_title_requires_review": "图号按标题栏位置配对，须目视复核。",
        "cell_title_requires_review": "按 A4 标题栏单元格配对，须目视复核。",
        "missing_model_name": "原图模型名称为空，须核实模型关联。",
        "step_counterbore_symbols_review": "逐孔沉孔外圆或视图方向待核。",
        "thread_pilot_count_mismatch": "原图螺纹数量与同径贯穿底孔数量不符。",
        "treatment_unspecified": "原图表面处理栏为空，工艺待核。",
        "check_repeated_treatment_text": "原图表面处理有重复字，待核。",
        "trial_material_differs": "试算材料与原图牌号不同，待核。",
        "tolerance_declaration_unresolved": "原图公差等级有疑义，待核。",
        "surface_without_thread_callout": "部分辅助曲面缺少对应螺纹标注，待核。",
        "thread_assignment_unresolved": "螺纹标注与孔位对应关系待核。",
        "register_tolerance_ambiguous": "止口偏差有多个候选，待核。",
        "register_tolerance_invalid": "止口偏差范围异常，待核。",
        "ambiguous_or_missing_seat": "沉孔标注与孔组对应关系待核。",
        "seat_face_requires_review": "原图标有反面，核对引线所指孔组和沉孔入口方向。",
        "through_thread_partial_surface": "辅助曲面未贯穿，核实通螺纹要求。",
        "seat_depth_not_in_callout": "沉孔深度须对照原图视图复核。",
    }
    notes.extend(flags[issue] for issue in comparison["issues"] if issue in flags)
    if draft["registration"]["status"] == "ambiguous":
        notes.append("存在对称配准，装配方向待核。")
    status = "hold" if "hold" in (draft.get("status"), draft["part"].get("properties", {}).get("CADMCP_REVIEW"),
                                   comparison["status"]) else comparison["status"]
    if comparison["status"] == "hold":
        notes[0] = "原图待核，禁止投产。"
    if len(notes) > 8:
        notes = notes[:7] + ["其余差异详见源文件比对记录。"]
    draft["drawing"]["notes"] = notes
    draft["part"]["properties"] = {
        **{k: v for k, v in draft["part"].get("properties", {}).items() if not k.startswith("CADMCP_NOTE_")},
        **{f"CADMCP_ALT_PDF_{i}": v["pdf_sha256"] for i, v in enumerate(variants)},
        "CADMCP_STEP_SHA256": comparison["step_sha256"],
        "CADMCP_PDF_SHA256": comparison["pdf_sha256"],
        "CADMCP_REVIEW": status,
        **{f"CADMCP_NOTE_{i}": note for i, note in enumerate(notes)},
    }
    draft.update(source_review=comparison, status=status)
