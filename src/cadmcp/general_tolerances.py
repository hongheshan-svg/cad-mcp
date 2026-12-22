"""Read and check GB/T declarations of general drawing tolerances."""
from __future__ import annotations

import re
from unicodedata import normalize


_NUMBER = {"1804": "general_tolerance", "1184": "general_geometric_tolerance"}
_LABEL = {"general_tolerance": "未注尺寸公差", "general_geometric_tolerance": "未注几何公差"}
_GRADES = {"1804": "fmcv", "1184": "HKL"}
_DECLARATION = re.compile(
    r"(?<![a-z0-9])GB[ \t]*/?[ \t]*T[ \t]*(?P<number>1804|1184)(?!\d)"
    r"(?:[ \t]*[-—–−][ \t]*\d{4}(?!\d))?"
    r"(?:[ \t]*[-—–−][ \t]*(?P<grade>[a-z][a-z0-9]*)|[ \t]*(?P<bare>[a-z]))(?![a-z0-9])",
    re.I,
)


_PENDING = re.compile(
    r"待定|待审|待核|待确认|待复核|待批准|未定|未确认|暂定|仅供参考|不采用|取消|作废|TBD|pending|provisional", re.I)
_ISO_DIM = re.compile(r"ISO\s*2768\s*[-—–]?\s*([fmcv])(?:[HKL])?(?![a-z0-9])", re.I)


def provisional(text):
    return bool(_PENDING.search(normalize("NFKC", text)))


def declarations(texts):
    """Preserve the source line and normalize the grade by standard."""
    rows = []
    for text in texts:
        for line in str(text).splitlines():
            # Parse normalized glyphs but keep the original source line as evidence.
            for match in _DECLARATION.finditer(normalize("NFKC", line)):
                number = match["number"]
                grade = match["grade"] or match["bare"]
                grade = grade.lower() if number == "1804" else grade.upper()
                valid = len(grade) == 1 and grade in _GRADES[number]
                raw_grade = match["grade"] or match["bare"]
                row = {"field": _NUMBER[number], "standard": f"GB/T {number}",
                       "value": f"GB/T {number}-{grade if valid else raw_grade}", "valid": valid, "text": line.strip()}
                if provisional(line):
                    row["provisional"] = True
                if row not in rows:
                    rows.append(row)
    return rows


def outcomes(rows, field):
    matches = [row for row in rows if row["field"] == field]
    values = sorted({row["value"] for row in matches})
    if not matches:
        return None, "missing"
    if any(not row["valid"] for row in matches):
        return None, "invalid"
    if len(values) != 1:
        return None, "conflicting"
    if any(row.get("provisional") for row in matches):
        return None, "provisional"
    return values[0], "valid"


def review(spec):
    source = spec.tolerance_reference
    if source is None:
        return []
    rows = declarations(source.notes)
    result = []
    for field, label in _LABEL.items():
        value, status = outcomes(rows, field)
        explicit = field in spec.model_fields_set
        if field == "general_geometric_tolerance" and status == "missing" and not explicit:
            continue
        matches = [row for row in rows if row["field"] == field]
        selected = getattr(spec, field) if explicit else value
        normalized, _ = outcomes(declarations([selected]), field) if selected else (None, "missing")
        result.append({"field": field, "label": label, "file": source.file, "reference": matches,
                       "status": status, "selected": (normalized or selected),
                       "origin": "spec" if explicit else "reference" if value else "unresolved"})
    return result


def review_findings(review_rows):
    results = []
    for row in review_rows:
        values = ", ".join(sorted({item["value"] for item in row["reference"]})) or "无等级记录"
        label = row["label"]
        file = row["file"]
        if row["origin"] == "unresolved":
            results.append({"rule": "D026", "severity": "error", "tolerance_reference": row,
                            "message": f"{file} 的{label}需要确定，原图记录为 {values}。",
                            "fix": f"在出图规格中明确填写 {row['field']}，再重新出图"})
        elif row["origin"] == "spec" and (row["status"] != "valid" or row["selected"] != values):
            selected = row["selected"] or "省略"
            results.append({"rule": "D026", "severity": "warning", "tolerance_reference": row,
                            "message": f"{file} 的{label}记录为 {values}，本次规格选用 {selected}。"})
    return results


def drawing_notes(spec, *, include_geometry: bool):
    rows = {row["field"]: row for row in review(spec)}
    notes = []
    for field, label in _LABEL.items():
        if field == "general_geometric_tolerance" and not include_geometry and field not in rows:
            continue
        if row := rows.get(field):
            if row["origin"] == "unresolved":
                notes.append(f"{label}待审定。")
                continue
            selected = row["selected"]
        else:
            selected = getattr(spec, field)
        if selected:
            notes.append(f"{label}按 {selected}。")
    return notes


def spec_findings(spec):
    results = []
    for field, label in _LABEL.items():
        for row in declarations([getattr(spec, field) or ""]):
            if row["field"] != field:
                results.append({"rule": "D026", "severity": "error",
                                "message": f"{row['value']} 不能写入{label}字段 {field}。"})
    return results


def has_dimension_note(notes):
    """Screen printed part notes, without choosing a tolerance for the designer."""
    lines = [normalize("NFKC", line) for note in notes for line in note.splitlines()]
    for line in lines:
        if ("未注尺寸公差" in line or _ISO_DIM.search(line)) and provisional(line):
            return False
    rows = declarations(lines)
    _, status = outcomes(rows, "general_tolerance")
    if status != "missing":
        return status == "valid"
    iso = {m[1].lower() for line in lines for m in _ISO_DIM.finditer(line)}
    if iso:
        return len(iso) == 1
    # A standalone geometric grade or a tolerance on one feature cannot cover
    # unspecified dimensions. Unrecognised company standards need review.
    return any(re.search(r"未注(?:线性)?(?:尺寸)?公差[^。；;]{0,24}±\s*\d", line)
               for line in lines)


def drawing_note_findings(notes):
    rows = declarations(notes)
    results = []
    for field, label in _LABEL.items():
        _, status = outcomes(rows, field)
        if status == "invalid":
            for row in (item for item in rows if item["field"] == field and not item["valid"]):
                results.append({"rule": "D026", "severity": "error", "message": f"{row['value']} 的等级不适用于{label}。",
                                "tolerance_declaration": row})
        if status == "conflicting":
            values = ", ".join(sorted({row["value"] for row in rows if row["field"] == field}))
            results.append({"rule": "D026", "severity": "error", "message": f"同一张图的{label}有多个等级 {values}。"})
    return results
