"""Compare saved SolidWorks dependencies with an inventory without opening CAD files."""

import argparse
import json
import re
from collections import Counter
from pathlib import Path, PureWindowsPath


def absolute(value):
    if isinstance(value, str):
        path = PureWindowsPath(value)
        if path.is_absolute() and ".." not in path.parts and not path.drive.startswith(("\\\\?\\", "\\\\.\\")):
            return path
    raise ValueError(f"Expected an absolute drive or UNC path without traversal: {value!r}")


def _occurrences(index, rows):
    """Correlate index labels only. Renamed or ambiguous components need native resolution."""
    if "component_text" in index.get("truncated_fields", ()):
        raise ValueError("truncated component_text cannot establish occurrence counts")
    text = index.get("text_fields", {}).get("component_text")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("missing component_text")
    by_stem = {}
    for row in rows:
        by_stem.setdefault(PureWindowsPath(row["saved"]).stem.lower(), []).append(row)
    labels = [line.partition("\t")[0] for line in text.splitlines() if line.strip()]
    counts = Counter(label.lower() for label in labels)
    unresolved, missing = [], []
    for label in labels:
        match = re.fullmatch(r"(.+)-[0-9]+", label)
        candidates = by_stem.get(match[1].lower(), []) if match else []
        if len(candidates) != 1 or counts[label.lower()] != 1:
            unresolved.append(label)
            continue
        row = candidates[0]
        row.setdefault("index_labels", []).append(label)
        if row["status"] == "no_name_match":
            missing.append(label)
    return dict(total=len(labels), unresolved=unresolved, missing_from_inventory=missing)


def audit(dependencies, inventory, saved_root, inventory_root, *, saved_index=None):
    old, new = absolute(saved_root), absolute(inventory_root)
    if not isinstance(dependencies, list) or not dependencies:
        raise ValueError("Expected a non-empty list of saved references")
    saved = dict.fromkeys(absolute(row["path"]) for row in dependencies)
    by_name = {}
    for path in saved:
        if path.suffix.lower() not in (".sldasm", ".sldprt"):
            raise ValueError(f"Unsupported reference: {path}")
        by_name[path.name.lower()] = set()
    for row in inventory:
        if row["format"] != "solidworks":
            continue
        candidate = absolute(row["path"])
        key = candidate.name.lower()
        if key in by_name:
            by_name[key].add(candidate)
    results = []
    for path in saved:
        candidates = by_name[path.name.lower()]
        expected = new / path.relative_to(old) if path.is_relative_to(old) else None
        if expected in candidates:
            status = "relative_match"
        elif not candidates:
            status = "no_name_match"
        else:
            status = "ambiguous" if len(candidates) > 1 else "name_only"
        results.append(dict(saved=str(path), expected=str(expected) if expected else None,
                            status=status, candidates=sorted(map(str, candidates))))
    report = dict(saved_rows=len(dependencies), distinct_paths=len(results), native_verified=False,
                  counts=dict(Counter(row["status"] for row in results)), references=results)
    if saved_index is not None:
        report["index_occurrences"] = _occurrences(saved_index, results)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dependencies", type=Path, help='JSON array of {"path": "..."}')
    parser.add_argument("inventory", type=Path, help="JSONL inventory with format and path fields")
    parser.add_argument("--saved-root", required=True)
    parser.add_argument("--inventory-root", required=True)
    parser.add_argument("--saved-index", type=Path, help="Optional read_saved_index JSON with complete component_text")
    args = parser.parse_args()
    dependencies = json.loads(args.dependencies.read_text(encoding="utf-8-sig"))
    with args.inventory.open(encoding="utf-8-sig") as stream:
        result = audit(dependencies, (json.loads(line) for line in stream if line.strip()),
                       args.saved_root, args.inventory_root,
                       saved_index=json.loads(args.saved_index.read_text(encoding="utf-8-sig")) if args.saved_index else None)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
