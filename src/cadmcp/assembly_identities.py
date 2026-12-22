"""Find reused assembly identifiers with different installed contents across projects."""
from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Iterable

from pydantic import Field

from .assembly_compare import Rows, _Tree
from .drawing_delivery import Digest, Label
from .ir.common import Strict


class NamedTree(Strict):
    source: Label
    sha256: Digest
    rows: Rows


class SavedInventory(Strict):
    source: Label
    scope_part_no: Label
    scope_configuration: Label
    scope_sha256: Digest
    inventory: dict[Label, tuple[Digest, Label]] = Field(min_length=1, max_length=100_000)


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _tree_groups(record):
    # Keep definition IDs local. Compare unordered full subtrees, including repeated children.
    tree = _Tree(record.rows, {})
    for path, (name, children) in tree.signatures.items():
        if children:
            yield name, _digest(children), path, Counter(child[0] for child in children)


def _saved_group(record):
    identities = Counter(record.inventory.values())
    paths = set()
    for path in record.inventory:
        if (path.count("/") >= 128 or path.casefold() in paths or "\\" in path
                or any(not p or p in (".", "..") or p != p.strip() for p in path.split("/"))):
            raise ValueError(f"invalid or ambiguous relative path: {path}")
        paths.add(path.casefold())
    if any(parent in paths for path in paths for parent in _parents(path)):
        raise ValueError("a leaf cannot also be a parent")
    # Ignore instance renumbering. A BOM multiset cannot establish positions or hierarchy.
    signature = _digest(sorted(identities.items()))
    return record.scope_part_no, signature, (), identities


def _parents(path):
    while "/" in path:
        path = path.rpartition("/")[0]
        yield path


def audit_assembly_identities(records: list[NamedTree | SavedInventory]) -> dict:
    if not 2 <= len(records) <= 128 or len({r.source for r in records}) != len(records):
        raise ValueError("expected 2 to 128 uniquely labelled sources")
    saved = isinstance(records[0], SavedInventory)
    if any(isinstance(r, SavedInventory) != saved for r in records):
        raise ValueError("compare named occurrence trees and saved inventories separately")
    if sum(len(r.inventory if saved else r.rows) for r in records) > 100_000:
        raise ValueError("split studies larger than 100000 occurrences")

    return _audit_records(records, saved)


def audit_tree_archive(records: Iterable[NamedTree]) -> dict:
    """Offline iterator of validated STEP trees. Retain per-signature evidence across input batches.

    The caller tracks unreadable files separately. A file digest is not proof that a
    supplied tree was extracted from the file, so keep source_verified false.
    """
    result = _audit_records(records, False)
    if len(result["sources"]) < 2:
        raise ValueError("expected at least two named trees")
    return result


def _audit_records(records, saved):
    groups = defaultdict(dict)
    sources = {}
    for record in records:
        if not isinstance(record, SavedInventory if saved else NamedTree) or record.source in sources:
            raise ValueError("expected unique sources of one type")
        sources[record.source] = (dict(sha256=record.scope_sha256, configuration=record.scope_configuration)
                                  if saved else dict(sha256=record.sha256))
        for name, signature, path, members in ([_saved_group(record)] if saved else _tree_groups(record)):
            variants = groups[name.casefold()]
            if signature not in variants:
                variants[signature] = dict(members=members, observations={})
            observations = variants[signature]["observations"]
            observation = observations.setdefault(record.source, dict(name=name, count=0, example_path=list(path)))
            observation["count"] += 1

    conflicts = []
    multiple_sources = 0
    multiple_files = 0
    for key, variants in sorted(groups.items()):
        observed = {s for v in variants.values() for s in v["observations"]}
        multiple_sources += len(observed) > 1
        multiple_files += len({sources[s]["sha256"] for s in observed}) > 1
        if len(variants) < 2:
            continue
        shared = None
        for variant in variants.values():
            members = variant["members"]
            shared = members.copy() if shared is None else shared & members
        rows = []
        for signature, variant in sorted(variants.items()):
            delta = variant["members"] - shared
            excess = [dict(**(dict(sha256=k[0], configuration=k[1]) if saved else dict(name=k)), quantity=n)
                      for k, n in sorted(delta.items())]
            rows.append(dict(signature=signature, observations=variant["observations"],
                             count=variant["members"].total(), beyond_common=excess))
        conflicts.append(dict(key=key, common_quantity=shared.total(), variants=rows))
    return dict(ok=True, scope="bom_leaf_digest_and_configuration" if saved else "named_subtrees",
                sources=sources, identifiers=len(groups), conflicts=conflicts, source_verified=False,
                identifiers_in_multiple_sources=multiple_sources, identifiers_in_distinct_files=multiple_files,
                requires_review=bool(conflicts), production_release=False)
