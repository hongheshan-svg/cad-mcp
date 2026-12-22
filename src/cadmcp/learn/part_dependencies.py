"""Compare saved references and historical assembly uses without resolving targets."""
import json
import ntpath
import re
from collections import defaultdict
from pathlib import PureWindowsPath

from .records import drawing_path_key


def _loaded_versions(row, selected):
    """Mirror snapshots bind full paths. A name or an assembly hash alone cannot bind a part."""
    snap = row.get("readback_snapshot") or {}
    field = {"flat_assembly_mirror": "loaded_part_sha256",
             "nested_assembly_mirror": "loaded_model_sha256",
             "reused_assembly_mirror": "loaded_model_sha256"}.get(snap.get("method"))
    hashes = snap.get(field) if field else None
    if not isinstance(hashes, dict) or not re.fullmatch("[a-fA-F0-9]{64}", str(snap.get("source_sha256"))):
        return {}
    versions = {}
    for file, digest in hashes.items():
        key = drawing_path_key(file)
        if key not in selected:
            continue
        if not isinstance(digest, str) or not re.fullmatch("[a-fA-F0-9]{64}", digest):
            versions[key] = None
        elif versions.setdefault(key, digest.lower()) != digest.lower():
            versions[key] = None
    return versions


def annotate_versions(occurrences, digest):
    for item in occurrences:
        loaded = item.get("loaded_sha256")
        item["version_match"] = ("path_only" if not loaded else
                                 "same_content" if digest.lower() == loaded else "different_content")


def read_related(path, selected, needed):
    """Stream latest records and enabled occurrences, indexed by full recorded path."""
    records, assemblies = {}, {}
    with path.open("rb") as stream:
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            if not row.get("abs"):
                continue
            key = drawing_path_key(row["abs"])
            if key in needed:
                records[key] = row
            # A later failed scan must invalidate the old links as well.
            assemblies.pop(key, None)
            if (row.get("kind") != "assembly" or row.get("source") != "solidworks"
                    or row.get("status") != "ok" or row.get("errors") or row.get("read_level") == "saved_index"):
                continue
            versions = None
            for occurrence in row.get("components", ()):
                source = drawing_path_key(occurrence.get("file") or "")
                if source in selected and occurrence.get("suppressed") is False:
                    if versions is None:
                        versions = _loaded_versions(row, selected)
                    assemblies.setdefault(key, []).append((source, dict(
                        loaded_sha256=versions.get(source),
                        assembly=row["abs"], assembly_configuration=row.get("configuration"),
                        instance=occurrence.get("name"), configuration=occurrence.get("configuration"),
                        reference_scope=row.get("reference_scope"))))
    uses = defaultdict(list)
    for occurrences in assemblies.values():
        for source, link in occurrences:
            uses[source].append(link)
    return records, uses


def _reverse_paths(owner, target, context):
    # Compare in the archive's saved directory as well as its current location.
    # Never resolve a path read from a document against the live filesystem.
    matches = []
    for link in context["references"]:
        saved = PureWindowsPath(link["saved_path"])
        if saved.name.casefold() != owner.name.casefold():
            continue
        if saved.is_absolute() and saved == owner:
            basis = "current_path"
        elif target is not None and target.is_absolute() and saved.is_absolute() and saved == target.with_name(owner.name):
            basis = "saved_sibling_path"
        elif not saved.drive and not saved.root and ntpath.normpath(str(saved)).casefold() == owner.name.casefold():
            basis = "relative_sibling_path"
        else:
            basis = "name_only"
        matches.append(dict(saved_path=str(saved), basis=basis))
    return dict(file=context["file"], sha256=context["sha256"], matches=matches)


def _shared_paths(occurrences):
    # Two instances in one assembly do not establish cross-assembly reuse.
    groups = defaultdict(dict)
    for use in occurrences:
        for match in use.get("assembly_check", {}).get("matches", ()):
            path = PureWindowsPath(match["saved_path"])
            if path.is_absolute() and ".." not in path.parts:
                groups[path][drawing_path_key(use["assembly"])] = use["assembly"]
    return [dict(saved_path=str(path), assemblies=sorted(parents.values()))
            for path, parents in groups.items() if len(parents) > 1]


def compare_part_links(rows, corpus, assemblies=()):
    by_path = {PureWindowsPath(a["file"]): a for a in assemblies}
    candidates = {}
    for row in rows:
        owner = PureWindowsPath(row["file"])
        for ref in row["references"]:
            target = PureWindowsPath(ref["saved_path"])
            if target.name and target.name not in (".", "..") and ":" not in target.name:
                key = drawing_path_key(str(owner.with_name(target.name)))
                candidates[key] = None
    path = corpus / "records.jsonl" if corpus else None
    available = bool(path and path.is_file())
    selected = {drawing_path_key(row["file"]) for row in rows}
    candidates, uses = read_related(path, selected, candidates) if available else ({}, {})
    for row in rows:
        owner = PureWindowsPath(row["file"])
        occurrences = row["recorded_occurrences"] = uses.get(drawing_path_key(row["file"]), [])
        annotate_versions(occurrences, row["sha256"])
        targets = {}
        for ref in row["references"]:
            target = PureWindowsPath(ref["saved_path"])
            if target.suffix.casefold() == ".sldasm" and ":" not in target.name:
                targets.setdefault(owner.with_name(target.name), []).append(target)
        for use in occurrences:
            parent = PureWindowsPath(use["assembly"])
            possible = targets.get(parent, [])
            use["saved_context_candidate"] = bool(possible)
            context = by_path.get(parent)
            if context:
                target = possible[0] if len(possible) == 1 else None
                use["assembly_check"] = _reverse_paths(owner, target, context)
        for ref in row["references"]:
            target = PureWindowsPath(ref["saved_path"])
            ref["status"] = "unresolved"
            if not target.name or target.name in (".", "..") or ":" in target.name:
                continue
            context = by_path.get(owner.with_name(target.name))
            if context:
                ref["assembly_check"] = _reverse_paths(owner, target, context)
            record = candidates.get(drawing_path_key(str(owner.with_name(target.name))))
            if not record or record.get("status") != "ok" or record.get("source") != "solidworks":
                continue
            ref.update(status="same_folder_candidate", candidate=record["abs"])
            if (record.get("kind") != "assembly" or record.get("read_level") == "saved_index"
                    or record.get("errors")):
                continue
            matches = [dict(instance=item["instance"], configuration=item["configuration"])
                       for item in occurrences if drawing_path_key(item["assembly"]) == drawing_path_key(record["abs"])]
            if matches:
                ref.update(status="possible_context_cycle", occurrences=matches,
                           assembly_configuration=record.get("configuration"))
        row["shared_saved_paths"] = _shared_paths(occurrences)
        row["requires_context_review"] = bool(row["references"])
    return dict(parts=rows, corpus_available=available, assemblies_checked=len(assemblies), standalone_verified=False, references_rebound=False,
                note="历史启用实例不证明当前装配状态。同目录同名文件仅供复核。反向实例可能形成上下文引用，须检查原生构型和关联。空列表不能证明独立。")
