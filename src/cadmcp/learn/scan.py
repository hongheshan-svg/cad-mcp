"""扫描项目目录，逐个文件写一条学习记录到语料目录（records.jsonl，可中断续跑）。

原生文件（SLDPRT/SLDASM/SLDDRW、prt/asm/drw）交给对应 CAD 适配器只读回读，没有该 CAD 时跳过（记为 skipped）；
PDF/DXF/STEP 离线解析，任何机器都能跑。"""
from __future__ import annotations

import hashlib
import json
import re
import time
import traceback
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from . import offline
from .records import classify, from_native, new_record

SKIP_DIRS = {"_writeback_backup", "$recycle.bin", ".git", "__pycache__", "backup", "备份"}


def discover(roots: Iterable[Path]) -> list[tuple[Path, Path]]:
    """返回 (根目录, 文件)；Creo 同名多迭代只取最新，SolidWorks 临时文件 ~$ 跳过。"""
    found: dict[tuple[Path, str], tuple[int, Path, Path]] = {}
    for root in roots:
        root = root.resolve()
        for path in root.rglob("*"):
            if not path.is_file() or path.name.startswith(("~$", ".")):
                continue
            if any(part.casefold() in SKIP_DIRS for part in path.relative_to(root).parts[:-1]):
                continue
            if classify(path) is None:
                continue
            m = re.match(r"^(.*)\.(\d+)$", path.name)
            base, iteration = (m.group(1), int(m.group(2))) if m else (path.name, 0)
            key = (path.parent, base.casefold())
            if key not in found or iteration > found[key][0]:
                found[key] = (iteration, root, path)
    return sorted(((root, path) for _, root, path in found.values()), key=lambda item: str(item[1]))


def _legacy_step_assembly(record):
    # Earlier offline records guessed the root and children from PRODUCT order.
    return (record.get("source") == "step" and record.get("kind") == "assembly"
            and record.get("components") and not record.get("step_structure"))


OFFLINE_VERSION = 1


def offline_key(record):
    digest = record.get("offline_sha256")
    if (record.get("source") in offline.READERS and record.get("status") == "ok"
            and record.get("offline_version") == OFFLINE_VERSION and not record.get("errors")
            and isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest)):
        return record["source"], digest
    return None


def _done(corpus: Path, offsets=None, digests=None) -> dict[str, tuple[int, int]]:
    out = {}
    path = corpus / "records.jsonl"
    if path.is_file():
        with path.open("rb") as stream:
            while True:
                offset = stream.tell()
                line = stream.readline()
                if not line:
                    break
                try:
                    r = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if offsets is not None and r.get("source") in offline.READERS:
                    digests.pop(r["abs"], None)
                    if (key := offline_key(r)) and not _legacy_step_assembly(r):
                        offsets.setdefault(key, offset)
                        digests[r["abs"]] = key
                if r.get("status") in ("ok", "skipped"):
                    if _legacy_step_assembly(r):
                        out.pop(r["abs"], None)
                        continue
                    out[r["abs"]] = (r.get("size"), r.get("mtime"))
    return out


def scan(roots: list[Path], corpus: Path, adapters: dict[str, Any] | None = None,
         log: Callable[[str], None] = print, limit: int = 0, kinds: set[str] | None = None) -> dict[str, int]:
    """adapters: {"solidworks": 适配器, "creo": 适配器}；kinds 限定来源（solidworks/creo/pdf/dxf/step）。"""
    adapters = adapters or {}
    corpus.mkdir(parents=True, exist_ok=True)
    offsets, digests = {}, {}
    done = _done(corpus, offsets, digests)
    files = discover(roots)
    if kinds:
        files = [(r, p) for r, p in files if classify(p)[0] in kinds]
    stats = {"total": len(files), "ok": 0, "skipped": 0, "error": 0, "unchanged": 0, "reused": 0}
    todo = []
    for root, path in files:
        st = path.stat()
        if (classify(path)[0] not in offline.READERS
                and done.get(str(path.resolve())) == (st.st_size, int(st.st_mtime))):
            stats["unchanged"] += 1
        else:
            todo.append((root, path))
    log(f"{len(files)} 个文件，待核对 {len(todo)}")
    records = corpus / "records.jsonl"
    with records.open("ab") as out, records.open("rb") as cache:
        for i, (root, path) in enumerate(todo, 1):
            if limit and stats["ok"] + stats["error"] + stats["skipped"] >= limit:
                break
            source, kind = classify(path)
            rec = new_record(path, root, source, kind)
            t0 = time.monotonic()
            try:
                if source in offline.READERS:
                    stamp = path.stat()
                    with path.open("rb") as stream:
                        digest = hashlib.file_digest(stream, "sha256").hexdigest()
                    key = source, digest
                    if (digests.get(rec["abs"]) == key and done.get(rec["abs"]) == (rec["size"], rec["mtime"])
                            and path.stat().st_mtime_ns == stamp.st_mtime_ns):
                        stats["unchanged"] += 1
                        continue
                    if key in offsets:
                        # Keep offsets only. A large archive must not remain resident in RAM.
                        cache.seek(offsets[key])
                        prior = json.loads(cache.readline())
                        if offline_key(prior) != key:
                            raise ValueError("offline cache changed")
                        identity = {k: rec[k] for k in ("abs", "file", "name", "size", "mtime")}
                        rec = dict(prior, **identity, reused_from=prior.get("reused_from", prior["abs"]))
                    else:
                        offline.READERS[source](path, rec)
                    end = path.stat()
                    if (end.st_size, end.st_mtime_ns) != (stamp.st_size, stamp.st_mtime_ns):
                        raise ValueError("offline input changed during scan")
                    rec.update(offline_sha256=digest, offline_version=OFFLINE_VERSION)
                    if "reused_from" in rec:
                        stats["reused"] += 1
                    rec["status"] = "ok"
                elif source in adapters:
                    inspect, native, extras, errors = adapters[source].learn_survey(path)
                    from_native(rec, inspect, native, extras)
                    rec["errors"].extend(errors)
                    rec["status"] = "ok" if (inspect or native or extras) else "error"
                else:
                    rec["status"] = "skipped"
                    rec["errors"].append(f"没有可用的 {source} 目标，跳过原生文件")
            except Exception as exc:  # noqa: BLE001  单个文件出错不中断
                rec["status"] = "error"
                rec["errors"].append(f"{type(exc).__name__}: {exc}"[:500])
                rec["trace"] = traceback.format_exc(limit=3)[-1500:]
            rec["seconds"] = round(time.monotonic() - t0, 2)
            stats[rec["status"]] += 1
            if key := offline_key(rec):
                offsets.setdefault(key, out.tell())
            out.write((json.dumps(rec, ensure_ascii=False, default=str) + "\n").encode("utf-8"))
            out.flush()
            log(f"[{i}/{len(todo)}] {rec['status']:7s} {rec['file']}"
                + (f"  {rec['errors'][0][:100]}" if rec["status"] == "error" else ""))
    return stats


def load(corpus: Path) -> list[dict[str, Any]]:
    """每个文件只取最后一条成功记录。"""
    latest: dict[str, dict] = {}
    path = corpus / "records.jsonl"
    if not path.is_file():
        return []
    with path.open("rb") as stream:
        for line in stream:
            try:
                r = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if r.get("status") == "error" and r.get("source") in offline.READERS:
                latest.pop(r["abs"], None)
            if r.get("status") == "ok":
                if _legacy_step_assembly(r):
                    r.pop("components", None)
                    r.get("properties", {}).pop("product", None)
                    r["kind"] = "model"
                    r["step_structure"] = {"tree_verified": False, "needs_rescan": True}
                latest[r["abs"]] = r
    return list(latest.values())
