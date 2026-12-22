"""Bind duplicate scan paths to verified SW readbacks without changing either record."""
import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from tempfile import NamedTemporaryFile

from .records import drawing_path_key

FILE = "part-links.json"
FIELDS = ("name", "bbox_mm", "feature_names", "feature_types", "model_dims", "material", "mass_kg", "properties")


def _digest(row):
    return hashlib.sha256(json.dumps(row, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _check_pair(row, source):
    if any(r.get("kind") != "part" or r.get("source") != "solidworks" or r.get("status") != "ok"
           or r.get("read_level") == "saved_index" or r.get("errors") for r in (row, source)):
        raise ValueError("incomplete_readback")
    snapshot = source.get("readback_snapshot") or {}
    sha = snapshot.get("source_sha256", "")
    if snapshot.get("method") != "standalone_part" or not re.fullmatch("[a-fA-F0-9]{64}", sha):
        raise ValueError("missing_source_snapshot")
    if any(row.get(k) != source.get(k) for k in FIELDS):
        raise ValueError("different_readback")
    return sha.lower()


def _check_file(root, row, digest):
    path = Path(row["abs"])
    if (not path.is_absolute() or path.suffix.lower() != ".sldprt" or ".." in path.parts
            or not path.resolve(strict=True).is_relative_to(root) or not path.is_file()):
        raise ValueError("outside_root")
    before = path.stat()
    if (before.st_size, before.st_mtime_ns // 10**9) != (row["size"], row["mtime"]):
        raise ValueError("version_changed")
    with path.open("rb") as stream:
        measured = hashlib.file_digest(stream, "sha256").hexdigest()
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or measured != digest:
        raise ValueError("content_changed")


def load_links(corpus):
    path = corpus / FILE
    return json.loads(path.read_text("utf8")) if path.is_file() else {}


def verify_links(corpus: Path, project: Path, archive: Path):
    """Only the explicit CLI reads the two roots. MCP reads the local evidence."""
    project, archive = project.absolute(), archive.absolute()
    if project == archive or not project.is_dir() or not archive.is_dir():
        raise ValueError("supply two distinct readable scan roots")
    targets, sources = {}, {}
    with (corpus / "records.jsonl").open("rb") as stream:
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            path = Path(row.get("abs", ""))
            if path.suffix.lower() != ".sldprt":
                continue
            for root, records in ((project, targets), (archive, sources)):
                if path.is_relative_to(root):
                    records[path.relative_to(root)] = row
    links = load_links(corpus)
    links = {key: item for key, item in links.items() if not Path(item["file"]).is_relative_to(project)}
    rejected = Counter()
    matched = 0
    real = project.resolve(strict=True), archive.resolve(strict=True)
    for relative, row in targets.items():
        if row.get("readback_snapshot"):
            continue
        source = sources.get(relative)
        if not source:
            rejected["no_counterpart"] += 1
            continue
        try:
            sha = _check_pair(row, source)
            _check_file(real[0], row, sha)
            _check_file(real[1], source, sha)
        except (OSError, ValueError) as exc:
            rejected["unreadable" if isinstance(exc, OSError) else str(exc)] += 1
            continue
        links[drawing_path_key(row["abs"])] = dict(file=row["abs"], source=source["abs"], sha256=sha,
                                                  target_record=_digest(row), source_record=_digest(source))
        matched += 1
    with NamedTemporaryFile("w", dir=corpus, encoding="utf8", delete=False) as stream:
        json.dump(links, stream, ensure_ascii=False, indent=2)
    Path(stream.name).replace(corpus / FILE)
    return dict(matched=matched, rejected=dict(rejected))


def verified_copy(row, source, link):
    sha = _check_pair(row, source)
    if (link["sha256"] != sha or link["target_record"] != _digest(row)
            or link["source_record"] != _digest(source) or row["abs"] != link["file"]
            or source["abs"] != link["source"]):
        raise ValueError("part link changed since verification")
    return dict(row, readback_snapshot=dict(method="standalone_part", source_sha256=sha,
                                            verified_from=source["abs"]))
