"""Trace saved Creo drawing references in a local ledger without loading models."""
import json
from pathlib import Path, PureWindowsPath
import re

_NAME = re.compile(r"[^/\\:\x00-\x1f]+\.(drw|prt|asm)(?:\.([0-9]{1,12}))?", re.I)
_KIND = {"drw": "drawing", "prt": "part", "asm": "assembly"}


def _rows(stream, names):
    """Read only relevant names into memory. A failed rescan revokes a prior hit."""
    stream.seek(0)
    latest = {}
    for number, line in enumerate(stream, 1):
        row = json.loads(line)
        if not isinstance(row, dict) or not isinstance(row.get("abs"), str) or not row["abs"]:
            raise ValueError(f"第 {number} 行缺少来源路径")
        raw = row["abs"]
        path = PureWindowsPath(raw) if "\\" in raw or raw[1:2] == ":" else Path(raw)
        match = _NAME.fullmatch(path.name)
        if not match:
            continue
        base = re.sub(r"\.[0-9]+$", "", path.name).lower()
        if base in names:
            latest[path] = (base, row)
    return latest


def _valid(row, kind):
    return (row.get("source") == "creo" and row.get("status") == "ok"
            and row.get("kind") == kind and not row.get("subtype")
            and row.get("read_level") in ("saved_metadata", "saved_references")
            and re.fullmatch("[a-f0-9]{64}", str(row.get("sha256"))))


def _link(parent, name, candidates):
    local = [r for path, r in candidates if path.parent == parent]
    link = dict(reference=name, other_directory_paths=len(candidates)-len(local),
                same_directory_paths=len(local), candidate=None)
    if not local:
        return dict(link, status="missing_local")
    if len(local) > 1:
        return dict(link, status="ambiguous_iteration")
    row = local[0]
    if not _valid(row, _KIND[name[-3:].lower()]) or row["read_level"] != "saved_metadata":
        return dict(link, status="unusable_local")
    return dict(link, status="candidate", candidate=dict(
        path=row["abs"], sha256=row["sha256"], kind=row["kind"],
        properties=row.get("properties", {}), issues=row.get("issues", []),
        offsets=row.get("evidence", {}).get("properties", {})))


def trace_drawing(corpus: Path, drawing: str, limit: int = 5) -> dict:
    match = _NAME.fullmatch(drawing)
    if not match or match[1].lower() != "drw" or not 1 <= limit <= 10:
        raise ValueError("请输入工程图文件名（含 .drw，可带迭代号），limit 为 1 至 10")
    base = re.sub(r"\.[0-9]+$", "", drawing).lower()
    with corpus.open(encoding="utf-8-sig") as stream:
        drawings = _rows(stream, {base})
        hits = sorted(((p, r) for p, (_, r) in drawings.items()
                       if not match[2] or p.name.lower() == drawing.lower()), key=lambda pair: str(pair[0]))
        reports = []
        models = {}
        for path, row in hits[:limit]:
            names = row.get("drawing_models")
            if not (_valid(row, "drawing") and isinstance(names, list) and 1 <= len(names) <= 127
                    and all(isinstance(n, str) and re.fullmatch(r"[^/\\:\x00-\x1f]+\.(prt|asm)", n, re.I)
                            for n in names)):
                reports.append(dict(path=str(path), status="unusable_drawing", references=[]))
                continue
            reports.append(dict(path=str(path), sha256=row["sha256"], status="saved_references",
                                issues=row.get("issues", []), references=names))
            for name in names:
                models.setdefault(name.lower(), [])
        if models:
            for path, (key, row) in _rows(stream, models).items():
                models[key].append((path, row))
        for (path, _), report in zip(hits[:limit], reports, strict=True):
            report["references"] = [_link(path.parent, name, models[name.lower()])
                                    for name in report["references"]]
    return dict(drawing_paths=len(hits), drawings=reports, binding_verified=False,
                geometry_verified=False, production_release=False)
