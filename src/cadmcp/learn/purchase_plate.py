"""Cell-bound A4 purchase identities and stacked Chinese through-hole annotations."""
import math
import re

from .production_titles import _cell_text, _title_text, a4_template, a4_title_cells


def purchase_title(page, text, stem):
    fields = a4_title_cells(page, text)
    if fields is None:
        return None
    template = a4_template()
    if any(_title_text(_cell_text(text, c.label_box)) != _title_text(c.label)
           for c in (template.name, template.model)):
        raise ValueError("unverified A4 name or model cell")
    name = _cell_text(text, template.name.value_box)
    model = _cell_text(text, template.model.value_box)
    validate_identity(fields["code"], name, model, stem)
    if not fields["revision"] or not fields["material"]:
        raise ValueError("incomplete A4 revision or material")
    return dict(code=fields["code"], name=name, model=model, revision=fields["revision"],
                material=fields["material"], treatment=fields["surface_treatment"], mass_text=fields["mass_text"])


def validate_identity(code, name, model, stem):
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", code)
            or not name
            or stem.casefold() not in {code.casefold(), f"{code} {name}".casefold()}):
        raise ValueError("A4 title identity differs from STEP filename or is incomplete")
    if model and model.casefold() not in {code.casefold(), stem.casefold()}:
        raise ValueError("A4 model code differs from STEP filename")


_NUM = r"\d{1,5}(?:\.\d{1,6})?"
_TOP = rf"(?P<count>[1-9]\d{{0,2}})\s*[xX×]\s*"
_THROUGH = r"\s*完全贯穿"
_SEAT = re.compile(rf"(?<!\S)(?P<top>{_TOP}[ΦØ⌀]?\s*(?P<bore>{_NUM}){_THROUGH})[ \t]*\r?\n"
                   rf"[ \t]*(?P<bottom>(?:(?P<reverse>反面)[ \t]*)?[ΦØ⌀]?[ \t]*(?P<seat>{_NUM})[ \t]+(?P<depth>{_NUM}))(?=\s|$)")
_TAP = re.compile(rf"(?<!\S)(?P<top>{_TOP}M\s*(?P<major>{_NUM})\s*-\s*(?P<grade>\dH){_THROUGH})"
                  rf"\s+(?P<bottom>[ΦØ⌀]?\s*(?P<pilot>{_NUM}){_THROUGH})(?=\s|$)")


def _stacked(text, match):
    def row(group):
        start, end = match.span(group)
        return [text.get_charbox(i) for i in range(start, end) if not match.string[i].isspace()]

    first, second = row("top"), row("bottom")
    height = first[0][3]-first[0][1]
    if height <= 0:
        return False
    reverse = match.groupdict().get("reverse")
    for boxes in (first, second):
        for i, (x, y, right, top) in enumerate(boxes):
            # Counterbore and diameter glyphs between 反面 and the first
            # numeral can both be vector strokes absent from the text layer.
            step_limit = 6 if reverse and boxes is second and i == len(reverse) else 4
            if (not all(map(math.isfinite, (x, y, right, top))) or not x < right or not y < top
                    or abs(y-boxes[0][1]) > .65*height
                    or (i and not 0 < x-boxes[i-1][0] <= step_limit*height)):
                return False
    # PDF text order can concatenate separate annotations. Reject local suffixes
    # or prefixes that could change the meaning of the matched dimensions.
    for index, step, edge in ((match.start()-1, -1, first[0]), (match.end(), 1, second[-1])):
        while 0 <= index < len(match.string) and match.string[index] in " \t":
            index += step
        if 0 <= index < len(match.string) and not match.string[index].isspace():
            x, y, right, top = text.get_charbox(index)
            if abs(y-edge[1]) <= height and x <= edge[2]+2*height and right >= edge[0]-2*height:
                return False
    return (.9*height < first[0][1]-second[0][1] < 2.5*height
            and second[0][0] >= first[0][0]-height and second[-1][2] <= first[-1][2]+height
            and min(first[-1][2], second[-1][2])-max(first[0][0], second[0][0]) > height)


def purchase_callouts(text, *, anchors=None):
    count = text.count_chars()
    if not 0 < count <= 100_000:
        return [], []
    raw = text.get_text_range(0, count)
    if len(raw) != count:
        return [], []
    body = raw.split("技术要求", 1)[0]
    seats, taps = [], []
    for parser, target in ((_SEAT, seats), (_TAP, taps)):
        for m in parser.finditer(body):
            if not _stacked(text, m):
                continue
            if parser is _SEAT:
                if not float(m["seat"]) > float(m["bore"]) > 0 or not float(m["depth"]):
                    continue
                target.append(dict(count=int(m["count"]), seat_mm=float(m["seat"]), bore_mm=float(m["bore"]),
                                   depth_mm=float(m["depth"]), text=[m["top"], m["bottom"]],
                                   evidence="aligned_chinese_through"))
                if m["reverse"]:
                    target[-1].update(face_mark=m["reverse"], face_verified=False)
            elif float(m["major"]) > float(m["pilot"]) > 0:
                target.append(dict(count=int(m["count"]), nominal_mm=float(m["major"]), grade=m["grade"],
                                   thru_marked=True, pitch_candidate_mm=None, pilot_mm=float(m["pilot"]),
                                   text=m[0], evidence="aligned_chinese_through", thread_confirmed=False))
            else:
                continue
            if anchors is not None:
                from .purchase_leaders import anchor

                anchors.append((target[-1], anchor(text, m)))
    return seats, taps


def reference_checks(reference, review):
    """Cross-check the independent specification, without asserting thread placement."""
    from collections import Counter

    issues = []
    if reference.part_no.casefold() != review["title"]["code"].casefold():
        issues.append("reference_code_mismatch")
    printed, required = Counter(), Counter()
    for thread in review["pdf_threads"]:
        if "pilot_mm" not in thread:
            issues.append("reference_thread_callout_unresolved")
            continue
        printed[thread["nominal_mm"], thread["pilot_mm"]] += thread["count"]
    for group in reference.holes:
        if group.type == "tapped":
            required[group.nominal, group.drill] += len(group.instances)
    if printed != required:
        issues.append("reference_thread_count_or_diameter_mismatch")

    def counts(groups):
        return [dict(nominal_mm=k[0], pilot_mm=k[1], count=v) for k, v in sorted(groups.items())]

    result = dict(printed=counts(printed), required=counts(required),
                  placement_verified=False, production_release=False)
    from .thread_symbols import compare_symbols, unique_view

    view = unique_view(reference, review)
    if review["pdf_threads"]:
        symbols = compare_symbols(reference, review, view)
        result["thread_symbols"] = symbols
        if symbols["status"] == "position_conflict":
            issues.append("reference_thread_position_conflict")
    if review.get("pdf_seats"):
        from .counterbore_symbols import compare_rims

        rims = compare_rims(review, view)
        result["counterbore_symbols"] = rims
        if rims["status"] != "candidate_match":
            issues.append("reference_counterbore_"+rims["status"])
    from .purchase_leaders import compare_leaders

    leaders = compare_leaders(reference, review, view)
    if leaders:
        result["leaders"] = leaders
        if any(row["status"] == "target_conflict" for row in leaders):
            issues.append("reference_leader_target_conflict")
    return dict(result, issues=sorted(set(issues)))
