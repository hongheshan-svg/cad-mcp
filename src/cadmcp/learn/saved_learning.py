"""Compare declared SolidWorks search fields without inferring native geometry."""
from collections import Counter
from difflib import SequenceMatcher
import hashlib
import json
import re
from typing import Literal

from pydantic import Field

from ..drawing_delivery import Digest, Label
from ..ir.common import Strict
from .delta import StudyItem, StudyUnit, plan_delta


class SavedObservation(Strict):
    source: Label
    file_sha256: Digest
    kind: Literal["part", "assembly", "drawing"]
    properties: dict[Label, str] = Field(max_length=128)
    material: str
    text_fields: dict[Label, str] = Field(min_length=1, max_length=64)
    truncated_fields: list[Label] = Field(max_length=64)


class SavedLearning(Strict):
    completed: list[SavedObservation] = Field(default_factory=list, max_length=64)
    candidates: list[SavedObservation] = Field(min_length=1, max_length=64)
    compare_to: dict[Label, Label] = Field(default_factory=dict, max_length=64,
                                          description="候选来源到已核来源的对应关系。用于指定同系列对照。")


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _numbered(line):
    """Return a map only if numbered pairs explain the entire compact column."""
    name, sep, rest = line.partition("\t\t")
    compact, colon, detail = rest.partition("\t: ")
    if not name or "\t" in name or not sep or not compact or not colon:
        return None
    pairs = {}
    values = []
    for item in detail.split(", "):
        key, tab, interval = item.partition("\t")
        low, hyphen, high = interval.partition(" - ")
        if (not re.fullmatch(r"D[1-9][0-9]*", key) or key in pairs or not tab or not hyphen
                or not re.fullmatch(r"(?:<MOD-DIAM>)?-?[0-9]+(?:\.[0-9]+)?°?", low) or low != high):
            return None
        pairs[key] = low
        values.append(low)
    return pairs if "".join(values) == compact else None


def _dimension_row(line):
    pairs = _numbered(line)
    return [line.partition("\t")[0], pairs] if pairs and len(pairs) >= 2 else line


def _strip_precision(value):
    # Preserve sign, diameter and degree markers. Do not compare via floats.
    return re.sub(r"\.([0-9]+)", lambda m: m[0].rstrip("0").rstrip("."), value)


def _row_delta(old, new):
    a, b = _numbered(old), _numbered(new)
    if not a or not b:
        return dict(before=old, after=new, review="raw_row")
    changed, precision = {}, {}
    for key in sorted(a.keys() | b.keys()):
        left, right = a.get(key), b.get(key)
        if left == right:
            continue
        same = left and right and _strip_precision(left) == _strip_precision(right)
        (precision if same else changed)[key] = dict(before=left, after=right)
    return dict(parameters=changed, display_precision=precision)


def _dimension_changes(old, new):
    """Align unique labels only. Never silently discard a row or its order."""
    rows = []
    for text in (old, new):
        lines = text.split("\n")
        by_name = {s.partition("\t")[0]: s for s in lines}
        if len(lines) > 2048 or len(by_name) != len(lines) or not all(k.strip() for k in by_name):
            return None
        rows.append(by_name)
    a, b = rows
    shared = a.keys() & b.keys()
    changes = {k: _row_delta(a[k], b[k]) for k in b if k in shared
               and _dimension_row(a[k]) != _dimension_row(b[k])}
    return dict(added={k: v for k, v in b.items() if k not in a},
                removed={k: v for k, v in a.items() if k not in b},
                changed=changes, unchanged=len(shared)-len(changes),
                order_changed=[k for k in a if k in b] != [k for k in b if k in a])


def _feature_context(fields):
    """Factor out only exact, complete repeats of the dedicated text fields."""
    lines = fields["feature_text"].split("\n")
    if len(lines) > 4096:
        return None
    numbers = list(range(1, len(lines)+1))
    links = []
    for header, key in (("Sketch:", "sketch_text"), ("Extrusion:", "extrusion_text"),
                        ("Reference:", "component_text")):
        if not fields.get(key) or lines.count(header) != 1:
            continue
        start = lines.index(header)+1
        block = fields[key].split("\n")
        end = start+len(block)
        # The index reader strips trailing separators from standalone fields.
        # Retain any extra tabs in the surrounding context for separate review.
        if (end > len(lines) or any(line.endswith(":") for line in block)
                or lines[start:end-1] != block[:-1] or not isinstance(lines[end-1], str)
                or not lines[end-1].startswith(block[-1])):
            continue
        tail = lines[end-1][len(block[-1]):]
        if tail.strip("\t") or end < len(lines) and not lines[end].endswith(":"):
            continue
        lines[start:end] = [("field", key, tail)]
        numbers[start:end] = [numbers[end-1]]
        links.append("text/"+key)
    return lines, numbers, links


def _remaining_rows(a, b):
    left, right = _feature_context(a), _feature_context(b)
    if not left or not right or left[2] != right[2]:
        return None
    # Keep the source line numbers even when the embedded blocks changed size.
    # Matching is order sensitive. A moved feature still needs review.
    matcher = SequenceMatcher(None, left[0], right[0])
    changes = [dict(before=left[1][i:j], after=right[1][k:m])
               for op, i, j, k, m in matcher.get_opcodes() if op != "equal"]
    return dict(covered_by=left[2], remaining_rows=changes)


def _focus(before, record, report):
    """Narrow the work inside a changed field, without changing its fingerprint."""
    a, b = before.text_fields, record.text_fields
    if (before.truncated_fields or record.truncated_fields or not a.get("configurations", "").strip()
            or a["configurations"] != b.get("configurations")):
        return {}
    focus = {}
    for name in report["changed"]:
        key = name.removeprefix("text/")
        if not name.startswith("text/") or not a.get(key) or not b.get(key):
            continue
        if key in ("sketch_text", "extrusion_text"):
            if delta := _dimension_changes(a[key], b[key]):
                focus[name] = delta
        elif key == "component_text":
            focus[name] = report["component_rows"]
        elif key == "feature_text":
            if context := _remaining_rows(a, b):
                focus[name] = context
    return focus


def _fields(record):
    fields = {"property/"+k: v for k, v in record.properties.items()}
    if record.material and record.material != record.text_fields.get("material"):
        fields["material"] = record.material
    normalized = {}
    for label, value in record.text_fields.items():
        name = "text/"+label
        if label in {"feature_text", "sketch_text", "extrusion_text"} and value:
            lines = [_dimension_row(line) for line in value.split("\n")]
            normalized[name] = sum(isinstance(line, list) for line in lines)
            fields[name] = lines
        elif label == "component_text" and value:
            fields[name] = Counter(value.splitlines())
        else:
            fields[name] = value
    return fields, normalized


def _unit(record):
    fields, normalized = _fields(record)
    config = record.text_fields.get("configurations")
    clipped = set(record.truncated_fields)
    unresolved = not (config or "").strip() or bool(clipped & {"chunk_count", "configurations"})
    basis = dict(configuration=_hash([record.kind, config]))
    items = {}
    for name, value in fields.items():
        field = name.partition("/")[2] or name
        complete = not unresolved and field not in clipped and bool(value)
        if name.startswith("property/") and clipped & {"document_text", "description", "project"}:
            complete = False
        items[name] = StudyItem(method="sw/index/v1/"+name, **basis,
                                sha256=_hash(value) if complete else None)
    # An omitted field is also a difference. A truncated field can even be
    # absent in the supplied text and must prevent reuse of the whole set.
    items["inventory"] = StudyItem(method="sw/index-set/v1", **basis,
                                   sha256=_hash(sorted(items)) if not clipped else None,
                                   depends_on={name: name for name in items})
    report = dict(source=record.source, file_sha256=record.file_sha256, normalized_rows=normalized,
                  truncated_fields=record.truncated_fields)
    return StudyUnit(source=record.source, items=items), fields, report


def plan_saved(request):
    known, candidates, reports, seen = [], [], [], {}
    references = {}
    if request.compare_to.keys() - {r.source for r in request.candidates}:
        raise ValueError("unknown candidate in compare_to")
    chars = 0
    for completed, records in ((True, request.completed), (False, request.candidates)):
        for record in records:
            chars += sum(len(k)+len(v) for data in (record.properties, record.text_fields)
                         for k, v in data.items()) + len(record.material)
            if chars > 4_194_304:
                raise ValueError("split the batch at 4 Mi characters of saved-index text")
            identity = _hash(record.model_dump(exclude={"source", "file_sha256"}))
            if seen.setdefault(record.file_sha256, identity) != identity:
                raise ValueError("different saved-index observations for the same file digest")
            unit, fields, report = _unit(record)
            if completed:
                known.append(unit)
                references[record.source] = (record, fields)
                continue
            source = request.compare_to.get(record.source)
            if source is not None and (source not in references or references[source][0].kind != record.kind):
                raise ValueError("compare_to requires a completed source of the same kind")
            if source is None and len(known) == 1 and request.completed[0].kind == record.kind:
                source = request.completed[0].source
            if source is not None:
                before, reference = references[source]
                report["baseline"] = dict(source=source, file_sha256=before.file_sha256)
                report["added"] = sorted(fields.keys()-reference.keys())
                report["removed"] = sorted(reference.keys()-fields.keys())
                report["changed"] = sorted(k for k in fields.keys() & reference.keys() if fields[k] != reference[k])
                report["order_only"] = sorted(name for name in report["normalized_rows"]
                                              if not before.truncated_fields and not record.truncated_fields
                                              and name in reference and reference[name] == fields[name]
                                              and before.text_fields[name[5:]] != record.text_fields[name[5:]])
                key = "text/component_text"
                if (fields.get(key) and reference.get(key) and not before.truncated_fields
                        and not record.truncated_fields):
                    report["component_rows"] = dict(added=dict(fields[key]-reference[key]),
                                                    removed=dict(reference[key]-fields[key]))
                report["field_deltas"] = _focus(before, record, report)
            candidates.append(unit)
            reports.append(report)
    plan = plan_delta(known, candidates)
    by_source = {r["source"]: r for r in reports}
    for batch in plan["study_batches"]:
        for task in batch:
            report = by_source[task["source"]]
            if task["item"] in report.get("field_deltas", {}):
                task["delta_from"] = report["baseline"]["source"]
    return dict(**plan, captures=reports, scope="supplied_saved_fields_only",
                native_files_checked=0, geometry_verified=False, interchangeable=False,
                motion_authorized=False, purchase_authorized=False)
