"""Compare recorded feature dimensions without opening a CAD source or guessing mates."""
import math
import re
from collections import Counter, defaultdict
from pathlib import Path, PureWindowsPath

from .part_dependencies import annotate_versions, read_related
from .part_links import load_links, verified_copy
from .records import drawing_path_key


def _part_digest(row):
    snapshot = row.get("readback_snapshot") or {}
    if (row.get("status") != "ok" or row.get("kind") != "part" or row.get("source") != "solidworks"
            or row.get("errors") or row.get("read_level") == "saved_index"
            or snapshot.get("method") != "standalone_part"
            or not re.fullmatch("[a-fA-F0-9]{64}", snapshot.get("source_sha256") or "")):
        raise ValueError("requires a complete, hashed standalone SolidWorks part readback")
    return snapshot["source_sha256"].lower()


def _signature(row):
    features = row.get("feature_names")
    types = row.get("feature_types")
    if (not isinstance(features, list) or not features or not isinstance(types, dict) or not types
            or any(type(n) is not int or n < 0 for n in types.values()) or not row.get("model_dims")
            or not all(isinstance(name, str) and name for name in features)):
        raise ValueError("missing feature history or dimensions")
    groups = defaultdict(list)
    for dim in row["model_dims"]:
        feature, unit, value = dim.get("feature"), dim.get("unit"), dim.get("value")
        if (not isinstance(feature, str) or not feature.strip() or unit not in ("mm", "deg")
                or type(value) not in (int, float) or not math.isfinite(value)):
            raise ValueError("unresolved feature, unit or dimension")
        groups[feature, unit].append(value)
    # A repeated feature label is ambiguous. Never pair its dimensions by list index.
    counts = Counter(features)
    if any(counts[name] > 1 for name, _ in groups):
        raise ValueError("ambiguous dimension owner")
    key = (tuple(features), tuple(sorted(types.items())),
           tuple(sorted((k, len(v)) for k, v in groups.items())))
    return key, groups


def _compare(features, types, members, groups):
    common, changes = [], []
    for feature, unit in sorted(groups[0]):
        values = [Counter(group[feature, unit]) for group in groups]
        shared = values[0].copy()
        for other in values[1:]:
            shared &= other
        owner = dict(feature=feature, unit=unit,
                     owner_evidence="feature_list" if feature in features else "dimension_record_only")
        if shared:
            common.append(dict(**owner, values=sorted(shared.elements())))
        remaining = [sorted((v - shared).elements()) for v in values]
        if any(remaining):
            changes.append(dict(**owner, values_by_member=remaining))
    distinct = len({item["sha256"] for item in members})
    return dict(members=members, feature_names=list(features), feature_types=dict(types),
                distinct_files_by_hash=distinct, shared=common if distinct > 1 else [],
                differences=changes, comparison=distinct > 1)


def compare_family(corpus: Path, files: list[str]) -> dict:
    """Stream only the configured corpus. Paths in the request are lookup keys."""
    if len(files) < 2 or any(not (Path(f).is_absolute() or PureWindowsPath(f).is_absolute()) for f in files):
        raise ValueError("supply at least two absolute learned part paths")
    selected = {drawing_path_key(f): f for f in files}
    if len(selected) != len(files):
        raise ValueError("duplicate learned part path")
    links = {k: v for k, v in load_links(corpus).items() if k in selected}
    needed = set(selected) | {drawing_path_key(v["source"]) for v in links.values()}
    path = corpus / "records.jsonl"
    if not path.is_file():
        raise ValueError("missing learning corpus")
    parts, uses = read_related(path, selected, needed)
    families = defaultdict(list)
    rejected = []
    for key, file in selected.items():
        row = parts.get(key, {})
        try:
            if key in links and not row.get("readback_snapshot"):
                link = links[key]
                row = verified_copy(row, parts.get(drawing_path_key(link["source"]), {}), link)
            digest = _part_digest(row)
        except ValueError as exc:
            rejected.append(dict(file=file, reason=str(exc) if row else "not recorded",
                                 unbound_occurrences=uses[key]))
            continue
        annotate_versions(uses[key], digest)
        member = dict(file=row["abs"], sha256=digest,
                      bbox_xyz_mm=row.get("bbox_mm"), occurrences=uses[key])
        if verified := row["readback_snapshot"].get("verified_from"):
            member["verified_from"] = verified
        try:
            signature, groups = _signature(row)
        except ValueError as exc:
            # Imported solids can lack editable dimensions. Keep provenance separate from families.
            rejected.append(dict(**member, reason=str(exc)))
            continue
        families[signature].append((member, groups))
    compared = [_compare(key[0], key[1], [m for m, _ in rows], [g for _, g in rows])
                for key, rows in families.items()]
    members = [m for group in compared for m in group["members"]]
    summary = dict(requested=len(files), accepted=len(members),
                   distinct_hashes=len({m["sha256"] for m in members}),
                   recorded_occurrences=sum(len(m["occurrences"]) for m in members),
                   comparable_groups=sum(group["comparison"] for group in compared))
    traced = members + [r for r in rejected if "sha256" in r]
    versions = Counter(use["version_match"] for m in traced for use in m["occurrences"])
    provenance = dict(hashed_parts=len(traced), distinct_contents=len({m["sha256"] for m in traced}),
                      recorded_occurrences=sum(versions.values()), same_content=versions["same_content"],
                      different_content=versions["different_content"], path_only=versions["path_only"])
    return dict(families=compared, summary=summary, provenance=provenance,
                unbound_occurrences=sum(len(r.get("unbound_occurrences", [])) for r in rejected),
                rejected=rejected, basis="archived_feature_dimensions", geometry_verified=False,
                note="相同特征名、顺序、类型计数与尺寸数只用于分组。按特征与单位对照读数，未确认约束、配合、构型一致性或互换性。")
