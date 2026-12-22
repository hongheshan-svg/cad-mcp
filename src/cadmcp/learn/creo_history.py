"""Compare saved drawing model tables, without assuming release order or model revision."""
from collections import Counter, defaultdict
import os
import re
from pathlib import Path

from .creo_metadata import read_creo_metadata
from .creo_trace import _NAME, _valid


def _snapshot(directory):
    entries = {}
    # Windows directory enumeration includes size and timestamps, even over SMB.
    with os.scandir(directory) as stream:
        for item in stream:
            if not _NAME.fullmatch(item.name) or not item.is_file(follow_symlinks=False):
                continue
            stat = item.stat(follow_symlinks=False)
            stamp = stat.st_birthtime_ns if hasattr(stat, "st_birthtime_ns") else stat.st_ctime_ns
            entries[item.name] = (stat.st_size, stat.st_mtime_ns, stamp)
    return entries


_INSTANCE = re.compile(r"([a-z0-9_-]{1,127})<([a-z0-9_-]{1,127})>\.prt")


def _family_evidence(row, match, hits, directory):
    instance, generic = match.groups()
    row.update(instance=instance, generic=generic, generic_files=[file for _, file in hits])
    if len(hits) != 1:
        row["reason"] = "multiple_generics" if hits else "missing_generic"
        return
    file = hits[0][1]
    data = read_creo_metadata(directory / file, family=True)
    row.update(observed_file=file, sha256=data["sha256"], issues=data["issues"])
    if not _valid(data, "part") or not data.get("family"):
        row["reason"] = "unusable_family"
        return
    family = data["family"]
    if family["generic"] != generic or instance not in family["members"]:
        row["reason"] = "reference_mismatch"
        return
    row.update(status="saved_instance_candidate", instance_count=len(family["members"]),
               section=data["evidence"]["sections"]["FamilyInf"], offsets=family["members"][instance])


def _external_candidates(names, directory, snapshot):
    requested = names | {m[2] + ".prt" for ref in names if (m := _INSTANCE.fullmatch(ref))}
    index = defaultdict(list)
    for file in sorted(snapshot):
        match = _NAME.fullmatch(file)
        key = (file.rsplit(".", 1)[0] if match[2] else file).lower()
        if key in requested:
            index[key].append((int(match[2]) if match[2] else None, file))
    rows = []
    for ref in sorted(names):
        hits = index[ref]
        numbers = [number for number, _ in hits if number is not None]
        row = dict(reference=ref, files=[file for _, file in hits], binding_verified=False)
        if "<" in ref or ">" in ref:
            row["status"] = "instance_review"
            if match := _INSTANCE.fullmatch(ref):
                _family_evidence(row, match, index[match[2] + ".prt"], directory)
        elif not hits:
            row["status"] = "not_found"
        elif len(hits) > 1 and (len(numbers) != len(hits) or len(set(numbers)) != len(numbers)):
            row["status"] = "ambiguous_iteration"
        else:
            _, file = max(hits)
            data = read_creo_metadata(directory / file)
            kind = "part" if ref.endswith(".prt") else "assembly"
            valid = _valid(data, kind) and data["read_level"] == "saved_metadata"
            row.update(status="candidate" if valid else "unusable", observed_file=file,
                       sha256=data["sha256"], issues=data["issues"],
                       properties=data["properties"] if valid else {})
        rows.append(row)
    return rows


def audit_directory(directory: Path, model_directory: Path | None = None) -> dict:
    directory = directory.resolve(strict=True)
    initial = _snapshot(directory)
    groups = defaultdict(list)
    models = defaultdict(list)
    for name in sorted(initial):
        match = _NAME.fullmatch(name)
        iteration = int(match[2]) if match[2] else None
        key = (name.rsplit(".", 1)[0] if match[2] else name).lower()
        if match[1].lower() == "drw":
            groups[key].append((iteration, name))
        else:
            models[key].append(name)
    if not groups:
        raise ValueError("未找到 Creo 工程图")
    reports = []
    missing = set()
    counts = Counter()
    for key, files in sorted(groups.items()):
        versions = []
        signatures = set()
        numbers = [n for n, _ in files if n is not None]
        ambiguous = len(set(numbers)) != len(numbers) or (len(files) > 1 and len(numbers) != len(files))
        for number, name in sorted(files, key=lambda pair: pair[0] if pair[0] is not None else -1):
            row = read_creo_metadata(directory / name)
            usable = bool(_valid(row, "drawing") and row["drawing_models"])
            refs = row["drawing_models"] if usable else []
            if usable:
                signatures.add(tuple(sorted(ref.lower() for ref in refs)))
            counts["read" if usable else "unusable"] += 1
            links = []
            for ref in refs:
                names = models.get(ref.lower(), [])
                status = "missing_local" if not names else "multiple_local" if len(names) > 1 else "name_only"
                links.append(dict(reference=ref, status=status, files=names))
            versions.append(dict(file=name, iteration=number, sha256=row["sha256"], usable=usable,
                                 issues=row["issues"], model_table=row["evidence"].get("sections", {}).get("Dwg_Models"),
                                 links=links))
        gaps = [[a+1, b-1] for a, b in zip(sorted(numbers), sorted(numbers)[1:]) if b-a > 1]
        complete = all(v["usable"] for v in versions)
        status = ("changed" if len(signatures) > 1 else "inconclusive" if not complete or ambiguous or gaps
                  else "single" if len(files) == 1 else "same_observed_references")
        counts[status] += 1
        latest = versions[-1] if not ambiguous and versions[-1]["usable"] else None
        if latest:
            for link in latest["links"]:
                counts["latest_" + link["status"]] += 1
                if link["status"] == "missing_local":
                    missing.add(link["reference"].lower())
        reports.append(dict(drawing=key, status=status, ambiguous_order=ambiguous, missing_ranges=gaps,
                            latest_observed=latest["file"] if latest else None, versions=versions))
    external = None
    if model_directory is not None:
        model_directory = model_directory.resolve(strict=True)
        snapshot = _snapshot(model_directory)
        rows = _external_candidates(missing, model_directory, snapshot)
        if snapshot != _snapshot(model_directory):
            raise ValueError("扫描期间模型目录内容发生变化，请重新核对")
        external = dict(directory=str(model_directory), references=rows,
                        counts=dict(Counter(row["status"] for row in rows)))
    if initial != _snapshot(directory):
        raise ValueError("扫描期间目录内容发生变化，请重新核对")
    return dict(directory=str(directory), drawings=len(groups), counts=dict(counts), reports=reports, external=external,
                native_verified=False, requires_review=True, production_release=False)
