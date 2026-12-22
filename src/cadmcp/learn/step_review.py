"""Local STEP evidence extraction. Never open arbitrary paths through MCP."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from ..assembly_compare import StructureCheck, compare_structures
from ..occurrence_poses import PoseCheck, check_occurrence_poses
from ..step_group_manifest import StepGroupManifest
from .step_placement import step_placements
from .step_structure import MAX_STEP_BYTES, read_step_tree, step_occurrences


def review_step(file: Path | bytes, *, poses=False, native: Path | None = None, aliases: Path | None = None) -> dict:
    hashes = {}

    def load(path, key):
        if isinstance(path, bytes):
            data = path
        else:
            with path.open("rb") as stream:
                data = stream.read(MAX_STEP_BYTES + 1)
        if len(data) > MAX_STEP_BYTES:
            raise ValueError(f"{key} input too large")
        hashes[key] = hashlib.sha256(data).hexdigest()
        return data

    if aliases and not native:
        raise ValueError("--aliases requires --native")
    if poses:
        data = load(file, "step")
        records = step_placements(data)
    elif isinstance(file, bytes):
        records = step_occurrences(load(file, "step"))
    else:
        records, hashes["step"] = read_step_tree(file)
    rows = [{k: v for k, v in row.items() if k != "matrix_mm"} for row in records]
    report = {"sha256": hashes, "exchange": rows, "production_release": False}
    if native:
        request = StructureCheck(native=json.loads(load(native, "native")), exchange=rows,
                                 aliases=json.loads(load(aliases, "aliases")) if aliases else {})
        report["structure"] = compare_structures(request)
    if poses:
        from .step_occurrence_identity import occurrence_identity

        report["occurrence_identity"] = occurrence_identity(data, records)
        report["root"] = next(row for row in records if not row["path"])
        report["locations"] = [row for row in records if row["path"]]
        report["pose_check"] = check_occurrence_poses(PoseCheck(exchange=report["locations"]))
    return report


def review_rigid_groups(file: Path | bytes, groups: dict[str, dict[str, list[str]]], *, reference: str, anchor: str,
                        expected_poses: dict[str, dict[str, list[list[float]]]] | None = None,
                        manifest: StepGroupManifest | None = None) -> dict:
    """Check NAUO paths, optional 4×4 poses in mm and independent occurrence expectations."""
    from .step_rigid_groups import compare_groups

    return compare_groups(review_step(file, poses=True), groups, reference=reference, anchor=anchor,
                          expected_poses=expected_poses, manifest=manifest)
