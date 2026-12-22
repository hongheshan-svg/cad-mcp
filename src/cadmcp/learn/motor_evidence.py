"""Flag inconsistent motor technology labels without inferring installed hardware."""
from __future__ import annotations

import re
import unicodedata

_PATTERNS = {
    "induction": re.compile(r"(?:感应|异步)(?:式)?(?:减速)?(?:电机|马达)|\b(?:induction|asynchronous)[ -]+(?:gear[ -]*)?motor\b", re.I),
    "brushless_dc": re.compile(r"(?:无刷直流|直流无刷)(?:减速)?(?:电机|马达)|(?<![a-z0-9])BLDC(?![a-z0-9])|\bbrushless[ -]+DC[ -]+(?:gear[ -]*)?motor\b", re.I),
    "stepper": re.compile(r"步进(?:式)?(?:减速)?(?:电机|马达)|\b(?:stepper|stepping)[ -]+motor\b", re.I),
}


def motor_review(record: dict) -> dict | None:
    """Keep only the first example per field and type, even for imported multi-body parts."""
    if (record.get("kind") != "part" or record.get("source") != "solidworks"
            or record.get("read_level") == "drawing_reference" or record.get("errors")):
        return None
    saved = record.get("saved_index", {})
    props = record.get("properties", {})
    labels = {"filename": record.get("name", "")}
    labels.update({f"property.{k}": props.get(k) for k in ("名称", "Description", "型号", "MODEL")})
    evidence = {}

    def collect(field, text):
        for number, line in enumerate(str(text or "").splitlines(), 1):
            line = unicodedata.normalize("NFKC", line.strip())
            for family, pattern in _PATTERNS.items():
                if match := pattern.search(line):
                    item = evidence.setdefault((field, family), dict(
                        field=field, family=family, first_line=number, matching_lines=0,
                        excerpt=line[max(0, match.start()-80):match.end()+64]))
                    item["matching_lines"] += 1

    for field, value in labels.items():
        collect(field, value)
    if not evidence:
        return None
    indexed = record.get("read_level") == "saved_index"
    if indexed:
        collect("feature_text", saved.get("text_fields", {}).get("feature_text"))
    else:
        collect("feature_names", "\n".join(record.get("feature_names") or ()))
    if len({family for _, family in evidence}) < 2:
        return None
    return dict(status="review", basis="saved_index" if indexed else "native",
                evidence=list(evidence.values()),
                truncated_fields=saved.get("truncated_fields", []) if indexed else [],
                native_limit_reached=not indexed and len(record.get("feature_names") or ()) >= 400,
                selection_verified=False)
