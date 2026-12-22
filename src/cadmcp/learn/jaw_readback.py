"""Bind unloaded and loaded jaw trials to the saved assembly occurrences."""
from pathlib import Path

from .guide_travel import match_guide_trial
from .occurrences import installed_occurrences
from .step_pair import _mounted


def match_jaw_trial(components, capture, records, sources, solids):
    """Use the final file and configuration for each role, including both fingers."""
    if (len(components) != len(sources) or {r["id"] for r in components} != sources.keys()
            or any(row["source"] != "file:"+Path(sources[row["id"]].native).name for row in components)):
        raise ValueError("expected the registered contact files for each jaw trial role")
    files = {Path(ref.native).name: dict(sha256=ref.native_sha256, configuration=ref.configuration)
             for ref in sources.values()}
    trial = dict(files=files, assembly=dict(components=components))
    structure, check = records["structure"], records["interference"]
    names, digest = match_guide_trial(trial, capture, structure, check)
    root, parts = installed_occurrences(capture, structure)
    if "part_bounds_mm" in structure:
        from .body_motion import _match
        from .layout_neighbors import body_inventory

        # SW captures extrema in assembly coordinates. The three-solid drive
        # can be listed in a different order in the STEP export.
        _, frames, _, boxes = body_inventory(structure, parts, {name: role for role, name in names.items()})
        for role in sources:
            placed = [_mounted(body, frames[role][:3]) for body in solids[role]]
            try:
                _match(placed, boxes[role])
            except ValueError as exc:
                raise ValueError(f"{role}: jaw body bounds differ from the saved assembly") from exc
    pose_fields = {"assembly_configuration", "occurrences", "slot_observation"}
    if pose_fields.intersection(check):
        from ..interference_evidence import confirmed_hits

        if not pose_fields <= check.keys():
            raise ValueError("incomplete jaw interference pose evidence")
        confirmed_hits(check, parts, digest, capture.configuration,
                       {f: sha for f, sha in structure["native_sha256"].items() if f != root})
    return names, digest, parts
