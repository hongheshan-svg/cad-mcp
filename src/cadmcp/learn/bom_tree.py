"""Trace recorded component paths for PDF BOM review. Never infer purchase quantities."""
from collections import Counter, defaultdict
from functools import lru_cache
import json
from pathlib import Path, PureWindowsPath

from .part_dependencies import _loaded_versions
from .records import drawing_path_key

_MAX_EDGES = 100_000
_MAX_DEPTH = 32


def _index(stream):
    # Only offsets survive the initial scan. Do not hold the whole assembly corpus.
    positions = {}
    while True:
        offset = stream.tell()
        line = stream.readline()
        if not line:
            break
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict) or not isinstance(row.get("abs"), str) or not row["abs"]:
            raise ValueError("missing path in learning record")
        key = drawing_path_key(row["abs"])
        positions.pop(key, None)
        if (row.get("source") == "solidworks" and row.get("kind") == "assembly"
                and row.get("status") == "ok" and not row.get("errors")
                and row.get("read_level") != "saved_index" and isinstance(row.get("components"), list)):
            positions[key] = offset

    @lru_cache(maxsize=64)
    def lookup(key):
        if key not in positions:
            return None
        stream.seek(positions[key])
        row = json.loads(stream.readline())
        parts = row["components"]
        keys = {drawing_path_key(c["file"]) for c in parts if isinstance(c, dict)
                and isinstance(c.get("file"), str)}
        return dict(abs=row["abs"], components=parts, configuration=row.get("configuration"),
                    unresolved=bool(row.get("unresolved_references")),
                    digest=(row.get("readback_snapshot") or {}).get("source_sha256"),
                    loaded=_loaded_versions(row, keys))

    return lookup


def _label(runs, wrap=False):
    text = ""
    for run in runs:
        if not wrap or not text.endswith("-"):
            text += " "
        text += run
    return " ".join(text.casefold().split())


def trace_components(report, ledger: Path, assembly: str):
    """Expand once per instance, detecting cycles on the current branch only."""
    with ledger.open("rb") as stream:
        return _expand(report, _index(stream), assembly)


def _expand(report, lookup, assembly):
    start = drawing_path_key(assembly)
    source = lookup(start)
    if not source:
        raise ValueError("assembly missing or superseded by an unsuccessful scan")
    wanted = defaultdict(set)
    for index, row in enumerate(report["rows"]):
        if "unresolved_filename" not in row["issues"]:
            for wrap in (False, True):
                wanted[_label(row["filename_runs"], wrap)].add(index)
    groups = defaultdict(dict)
    problems = Counter()
    visited = excluded = 0
    stack = [(start, (start,), (), False, False, False)]
    while stack:
        counted_owners = set()
        key, ancestors, route, unknown, uncertain_config, uncertain_version = stack.pop()
        owner = lookup(key)
        if owner["unresolved"]:
            problems["unresolved_references"] += 1
        for component in owner["components"]:
            visited += 1
            if visited > _MAX_EDGES:
                raise ValueError("assembly traversal exceeds 100000 recorded edges")
            if not isinstance(component, dict):
                problems["invalid_component"] += 1
                continue
            if component.get("suppressed") is True:
                excluded += 1
                continue
            file = component.get("file")
            if not isinstance(file, str) or not (PureWindowsPath(file).is_absolute() or Path(file).is_absolute()):
                problems["unresolved_path"] += 1
                continue
            target = drawing_path_key(file)
            path = PureWindowsPath(file)
            if path.suffix.lower() not in {".sldasm", ".sldprt"}:
                problems["unsupported_component"] += 1
                continue
            config = component.get("configuration") or None
            if config is not None and not isinstance(config, str):
                problems["invalid_configuration"] += 1
                continue
            unconfirmed = unknown or component.get("suppressed") is not False
            instance = route + (component.get("name") or path.name,)
            name = _label([path.stem])
            for index in wanted.get(name, ()):
                bucket = groups[index].setdefault((target, config), dict(
                    file=file, configuration=config, instances=0, parent_instances=0, unknown_suppression=0,
                    unknown_configuration=0, unverified_parent_version=0, examples=[]))
                if id(bucket) not in counted_owners:
                    bucket["parent_instances"] += 1
                    counted_owners.add(id(bucket))
                bucket["instances"] += 1
                bucket["unknown_suppression"] += int(unconfirmed)
                bucket["unknown_configuration"] += int(uncertain_config or not config)
                bucket["unverified_parent_version"] += int(uncertain_version)
                if len(bucket["examples"]) < 4:
                    bucket["examples"].append(list(instance))
            if path.suffix.lower() != ".sldasm":
                continue
            child = lookup(target)
            if target in ancestors:
                problems["cycle"] += 1
            elif len(ancestors) >= _MAX_DEPTH:
                problems["depth_limit"] += 1
            elif not child:
                problems["missing_assembly"] += 1
            elif config and child["configuration"] and config != child["configuration"]:
                problems["configuration_mismatch"] += 1
            elif target in owner["loaded"] and (not owner["loaded"][target] or (
                    child["digest"] and child["digest"].lower() != owner["loaded"][target])):
                problems["version_mismatch"] += 1
            else:
                stack.append((target, ancestors + (target,), instance, unconfirmed,
                              uncertain_config or not (config and child["configuration"]),
                              uncertain_version or not (owner["loaded"].get(target) and child["digest"])))

    for index, row in enumerate(report["rows"]):
        if "unresolved_filename" in row["issues"]:
            continue
        matches = list(groups[index].values())
        if not matches:
            status = "no_match"
        elif len(matches) > 1:
            status = "ambiguous_source"
        elif row["quantity"] is None:
            status = "missing_printed_quantity"
        elif matches[0]["instances"] != row["quantity"]:
            status = "candidate_difference"
            if matches[0]["parent_instances"] == row["quantity"] and matches[0]["parent_instances"] > 1:
                row["issues"].append("check_parent_unit")
        else:
            status = "candidate_agreement"
        row["tree_review"] = dict(status=status, groups=len(matches), candidates=matches[:8],
                                  quantity_verified=False)
    if problems:
        report["issues"].append("incomplete_component_tree")
    if any(r.get("tree_review", {}).get("status") == "candidate_difference" for r in report["rows"]):
        report["issues"].append("review_tree_quantities")
    report["tree_review"] = dict(visited=visited, excluded_suppressed=excluded,
                                 incomplete_branches=dict(problems), quantity_verified=False)
    return source
