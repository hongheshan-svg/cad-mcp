"""Match the exact native interference report to an independent occurrence readback."""
from pathlib import Path

from .ir.assembly_resolve import same_frame
from .slot_readback import SlotObservation
from .stepped_joint import _rigid_matrix


def confirmed_hits(report, parts, assembly_sha256, configuration, digests):
    """Cross-check both interference lists and the independently captured pose."""
    slot = SlotObservation.model_validate(report["slot_observation"])
    root = report["file"]
    occurrences = {n: dict(file=f, configuration=c) for n, (f, c, _) in parts.items()}
    if (report["ok"] is not True or report["method"] != "exact" or report["unconfirmed_interferences"] != []
            or slot.unconfirmed_count or not slot.parts or slot.name != Path(root).stem
            or report["assembly_configuration"] != configuration or report["occurrences"] != occurrences
            or report["native_sha256"] != {root: assembly_sha256, **digests}
            or set(report["references"]) != set(digests)
            or slot.parts.keys() != parts.keys() or slot.transforms_mm.keys() != parts.keys()
            or not (len(slot.hits) == slot.count == report["count"] == len(report["interferences"]))):
        raise ValueError("inconsistent interference sources or counts")
    for name, (file, config, matrix) in parts.items():
        identity = slot.parts[name]
        if (identity.sha256 != digests[file] or identity.configuration != config
                or not same_frame(_rigid_matrix(slot.transforms_mm[name]), matrix)):
            raise ValueError("interference pose or component changed")
    hits = {}
    for hit in slot.hits:
        pair = tuple(sorted(hit.components))
        if pair in hits or pair[0] == pair[1] or not set(pair) <= parts.keys() or hit.centroid_mm is None:
            raise ValueError("invalid or duplicate interference pair")
        hits[pair] = hit
    rows = {}
    for row in report["interferences"]:
        pair = tuple(sorted(row["components"]))
        hit = hits[pair]
        if (pair in rows or row["volume_mm3"] != hit.volume_mm3
                or tuple(row["location"]["centroid_mm"]) != hit.centroid_mm):
            raise ValueError("conflicting interference measurements")
        rows[pair] = row
    return rows
