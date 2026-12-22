"""Incremental inventory of saved Creo fields, isolated from CAD survey records."""
from __future__ import annotations

import json
from pathlib import Path
from typing import BinaryIO

from .creo_metadata import read_creo_metadata
from .records import classify
from .scan import discover

# Refresh older inventories after adding 1835 model support and custom-unit flags.
_READER_REVISION = 2


def _resume(stream: BinaryIO) -> dict[str, tuple[int, int]]:
    """Index the last result per path and repair an interrupted final append."""
    stream.seek(0)
    done = {}
    while True:
        start = stream.tell()
        line = stream.readline()
        if not line:
            return done
        try:
            row = json.loads(line)
        except (UnicodeDecodeError, json.JSONDecodeError):
            if not line.endswith(b"\n"):
                stream.truncate(start)
                return done
            continue
        if not line.endswith(b"\n"):
            stream.write(b"\n")
            stream.flush()
        if not isinstance(row, dict) or not isinstance(row.get("abs"), str):
            continue
        path = row["abs"]
        if (row.get("reader_revision") == _READER_REVISION and row.get("status") in ("ok", "invalid", "unsupported")
                and type(row.get("size")) is int and type(row.get("mtime_ns")) is int):
            done[path] = (row["size"], row["mtime_ns"])
        else:
            done.pop(path, None)


def _failure(issue, *, status="error", kind=None, sha256=None):
    # A changed file or an incompatible suffix must not supply usable attributes.
    return dict(source="creo", status=status, kind=kind, sha256=sha256, read_level=None,
                geometry_verified=False, version=None, properties={}, drawing_models=[],
                unit_system=None, evidence={}, issues=[issue])


def scan_creo_metadata(roots: list[Path], corpus: Path, limit: int = 0) -> dict[str, int]:
    """Append one result per changed latest iteration. Retry I/O and unstable reads.

    The limit counts new attempts only. Stable unsupported and invalid files
    retain their own statuses until the file or reader revision changes.
    """
    if type(limit) is not int or limit < 0:
        raise ValueError("limit must be a non-negative integer")
    corpus.mkdir(parents=True, exist_ok=True)
    stats = dict(total=0, ok=0, invalid=0, unsupported=0, error=0, unchanged=0)
    attempts = 0
    with (corpus / "creo-metadata.jsonl").open("a+b") as stream:
        done = _resume(stream)
        for root, path in discover(roots):
            category = classify(path)
            if not category or category[0] != "creo":
                continue
            stats["total"] += 1
            absolute = str(path.absolute())
            size = mtime_ns = None
            try:
                before = path.stat()
                size, mtime_ns = before.st_size, before.st_mtime_ns
                if done.get(absolute) == (size, mtime_ns):
                    stats["unchanged"] += 1
                    continue
                if limit and attempts >= limit:
                    continue
                row = read_creo_metadata(path)
                after = path.stat()
                # The reader also stats the file. It may have observed a
                # different size even if it was restored before our post-check.
                changed = (before.st_dev, before.st_ino, size, mtime_ns) != (
                    after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                if changed or row["size"] not in (size, None) or "file_size_changed" in row["issues"]:
                    row = _failure("file_changed_during_read")
                elif row["status"] == "ok" and row["kind"] != category[1]:
                    row = _failure("suffix_kind_mismatch", status="invalid", kind=row["kind"], sha256=row["sha256"])
            except OSError as exc:
                if limit and attempts >= limit:
                    continue
                row = _failure(type(exc).__name__)
            row.update(reader_revision=_READER_REVISION, abs=absolute,
                       file=path.relative_to(root).as_posix(), expected_kind=category[1],
                       size=size, mtime_ns=mtime_ns)
            stream.write((json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"))
            stream.flush()
            stats[row["status"]] += 1
            attempts += 1
    return stats
