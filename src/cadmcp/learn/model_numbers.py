"""Compare saved model numbers without inferring which source is authoritative."""
from collections import defaultdict
import json
import math
from pathlib import Path, PureWindowsPath
import re

from .records import drawing_path_key

_FIELDS = {
    "solidworks": dict(number=("图号", "Part Number"), revision=("版本", "Revision"),
                       title=("名称", "Description"), material=("材料", "材质", "Material"),
                       treatment=("表面处理",)),
    "creo": dict(number=("PARTNO", "ARTICLE"), revision=("REVISION",),
                 title=("DESCRIPTION", "TITLE"), material=("MATERIAL",), treatment=("TREATMENT",)),
}


def _text(value):
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if value.startswith(("$", "“")) or value in ("材质 <未指定>", "未指定", "-", "N/A"):
        return ""
    return value


def _model(row, requested, check_names):
    source = row.get("source")
    if source not in _FIELDS or row.get("kind") not in ("part", "assembly"):
        return
    if (row.get("status") != "ok" or row.get("errors") or row.get("subtype")
            or row.get("read_level") == "saved_index"):
        return
    if source == "creo" and row.get("read_level") != "saved_metadata":
        return
    props = row.get("properties") or {}
    values = {k: {a: _text(props.get(a)) for a in aliases if _text(props.get(a))}
              for k, aliases in _FIELDS[source].items()}
    numbers = {v.casefold() for v in values["number"].values()}
    stem = re.sub(r"\.(sldprt|sldasm|prt|asm)(?:\.\d+)?$", "", PureWindowsPath(row["abs"]).name, flags=re.I)
    token = stem.split()[0] if check_names and stem.strip() else ""
    matches = (numbers | {token.casefold()}) & requested
    if not matches:
        return
    flags = []
    if not numbers:
        flags.append("missing_number")
    if len(numbers) > 1:
        flags.append("multiple_numbers")
    if token and numbers and token.casefold() not in numbers:
        flags.append("filename_number_difference")
    digest = (row.get("readback_snapshot") or {}).get("source_sha256") if source == "solidworks" else row.get("sha256")
    box = row.get("bbox_mm")
    if not (source == "solidworks" and isinstance(box, list) and len(box) == 3
            and all(type(v) in (int, float) and math.isfinite(v) and v > 0 for v in box)):
        box = None
    return matches, dict(path=row["abs"], kind=row["kind"], source=source, fields=values, bbox_mm=box,
                         sha256=digest if re.fullmatch("[0-9a-f]{64}", str(digest)) else None,
                         filename_token=token, flags=flags, issues=row.get("issues", []))


def _report(number, records, limit):
    # Only compare models declaring the queried number. A filename hit is a lead.
    declared = [r for r in records if number.casefold() in {v.casefold() for v in r["fields"]["number"].values()}]
    differences = []
    for key in ("kind", "revision", "title", "material", "treatment"):
        values = ({r["kind"] for r in declared} if key == "kind" else
                  {v for r in declared for v in r["fields"][key].values()})
        if len(values) > 1:
            differences.append(key)
    if len({tuple(r["bbox_mm"]) for r in declared if r["bbox_mm"]}) > 1:
        differences.append("bbox_mm")
    flags = sorted({f for r in records for f in r["flags"]})
    return dict(number=number, paths=len(records), declared_paths=len(declared), differences=differences,
                flags=flags, unique_known_hashes=len({r["sha256"] for r in records if r["sha256"]}),
                unhashed_paths=sum(not r["sha256"] for r in records),
                models=sorted(records, key=lambda r: (not r["flags"], r["path"]))[:limit])


def _assembly_paths(path, selected, limit):
    # Older records lack suppression state. Report references only, never BOM quantities.
    owners = {}
    with path.open(encoding="utf-8-sig") as stream:
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            key = drawing_path_key(row["abs"])
            owners.pop(key, None)
            if (row.get("kind") != "assembly" or row.get("source") != "solidworks" or row.get("errors")
                    or row.get("status") != "ok" or row.get("read_level") == "saved_index"):
                continue
            links = {}
            for item in row.get("components") or []:
                if not isinstance(item, dict) or not isinstance(item.get("file"), str):
                    continue
                target = drawing_path_key(item["file"])
                if target in selected:
                    links[target] = row["abs"]
            if links:
                owners[key] = links
    uses = defaultdict(list)
    for links in owners.values():
        for target, owner in links.items():
            uses[target].append(owner)
    for key, model in selected.items():
        model["assembly_paths"] = sorted(uses[key])[:limit]
        model["assembly_path_count"] = len(uses[key])


def review_numbers(corpus: Path, numbers: list[str], check_names=False, limit=5):
    requested = {_text(n).casefold() for n in numbers}
    if not 1 <= len(numbers) <= 128 or len(requested) != len(numbers) or "" in requested or not 1 <= limit <= 20:
        raise ValueError("需要 1 至 128 个不重复的有效图号，limit 为 1 至 20")
    groups = defaultdict(list)
    scanned = []
    for name in ("records.jsonl", "creo-metadata.jsonl"):
        path = corpus / name
        if not path.is_file():
            continue
        scanned.append(name)
        latest = {}
        with path.open(encoding="utf-8-sig") as stream:
            for line in stream:
                if not line.strip():
                    continue
                row = json.loads(line)
                if not isinstance(row, dict) or not isinstance(row.get("abs"), str) or not row["abs"]:
                    raise ValueError("学习记录缺少路径")
                key = drawing_path_key(row["abs"])
                latest.pop(key, None)
                hit = _model(row, requested, check_names)
                if hit:
                    latest[key] = hit
        for matches, model in latest.values():
            for number in matches:
                groups[number].append(model)
    if not scanned:
        raise ValueError("缺少本地模型学习清单")
    results = [_report(n.strip(), groups[n.strip().casefold()], limit) for n in numbers]
    selected = {drawing_path_key(m["path"]): m for r in results for m in r["models"] if m["source"] == "solidworks"}
    if selected and "records.jsonl" in scanned:
        _assembly_paths(corpus / "records.jsonl", selected, limit)
    return dict(ledgers=scanned, results=results,
                identity_verified=False, interchangeable=False, production_release=False)
