"""Verify saved assembly occurrences against resolved component placements."""
from __future__ import annotations

from dataclasses import dataclass, field
from math import dist, isfinite

from .ir.assembly import AssemblySpec
from .ir.assembly_resolve import Mat, ResolvedAssembly, placement_datum_name, placement_frames, ref_frame, same_frame
from .ir.part import parameterized_coordinate_references


@dataclass(frozen=True)
class NativeOccurrence:
    id: int
    model: str
    identity: tuple
    transform: Mat | None
    instance: str | None = None


@dataclass(frozen=True)
class PlacementDatumUpdate:
    feature_id: int
    name: str
    frame: Mat
    driver_ids: tuple[int, tuple[tuple[int, ...], ...]] | None = None
    geometry_id: int | None = None

    def evidence(self) -> dict:
        proof = {"datum_feature_id": self.feature_id}
        if self.driver_ids is not None:
            proof["driving_sketch_id"], proof["driving_point_ids"] = self.driver_ids
        if self.geometry_id is not None:
            proof["datum_geometry_id"] = self.geometry_id
        return proof

    def record(self) -> dict:
        return {"name": self.name, "frame": self.frame, **self.evidence()}


def read_saved_datums(rows) -> tuple[PlacementDatumUpdate, ...]:
    if not isinstance(rows, list) or not rows:
        raise ValueError("invalid saved coordinate system inventory")

    def ids(values):
        return isinstance(values, (list, tuple)) and bool(values) and all(type(v) is int and v >= 0 for v in values)

    found = []
    for row in rows:
        name, frame, feature_id = row["name"], row["frame"], row["datum_feature_id"]
        if (not isinstance(name, str) or not name or not ids((feature_id,)) or len(frame) != 4
                or any(len(vector) != 4 or any(type(v) not in (int, float) or not isfinite(v) for v in vector) for vector in frame)
                or list(frame[3]) != [0, 0, 0, 1]):
            raise ValueError("invalid saved coordinate system frame or feature ID")
        geometry = row.get("datum_geometry_id")
        sketch = row.get("driving_sketch_id")
        points = row.get("driving_point_ids")
        driver = None
        if "datum_geometry_id" in row:
            if not ids((geometry,)) or {"driving_sketch_id", "driving_point_ids"} & row.keys():
                raise ValueError(f"invalid saved geometry ID for {name}")
        else:
            if not ids((sketch,)) or not isinstance(points, (list, tuple)) or len(points) != 3 or not all(map(ids, points)):
                raise ValueError(f"invalid saved sketch controls for {name}")
            encoded = tuple(map(tuple, points))
            if len(set(encoded)) != 3:
                raise ValueError(f"ambiguous saved sketch points for {name}")
            driver = (sketch, encoded)
        found.append(PlacementDatumUpdate(feature_id, name, frame, driver, geometry))
    if len({datum.name.casefold() for datum in found}) != len(found) or len({datum.feature_id for datum in found}) != len(found):
        raise ValueError("duplicate saved coordinate systems")
    return tuple(found)


@dataclass(frozen=True)
class AssemblyPlacementControls:
    followers: dict[int, int] = field(default_factory=dict)
    datums: dict[int, PlacementDatumUpdate] = field(default_factory=dict)


def _matches_placement(actual: Mat, expected: Mat) -> bool:
    return (dist([actual[i][j] for i in range(3) for j in range(3)],
                 [expected[i][j] for i in range(3) for j in range(3)]) <= 1e-5
            and dist([row[3] for row in actual[:3]], [row[3] for row in expected[:3]]) <= 0.01)


def plan_part_datums(spec, original, revised) -> dict[str, tuple[Mat, Mat]]:
    editable = parameterized_coordinate_references(spec)
    changes = {}
    for ref in spec.references:
        before, after = original.references[ref.name], revised.references[ref.name]
        if before == after:
            continue
        if ref.name not in editable:
            raise ValueError(f"native part revision would change unsupported reference {ref.name}")
        old_frame, new_frame = ref_frame(before), ref_frame(after)
        if not same_frame(old_frame, new_frame):
            changes[ref.name] = (old_frame, new_frame)
    return changes


def match_assembly_occurrences(assembly: ResolvedAssembly, occurrences: list[NativeOccurrence],
                               registered_models: dict[str, str]) -> dict[str, int]:
    active = [row for row in occurrences if row.transform is not None]
    if len(active) != len(assembly.instances) or len({row.id for row in occurrences}) != len(occurrences):
        raise ValueError("native occurrence inventory does not match the planned instance count")
    matched = {}
    # Resolve registered models first. Library replacements can have vendor-specific filenames.
    for instance in sorted(assembly.instances, key=lambda inst: inst.source.source not in registered_models):
        model = registered_models.get(instance.source.source)
        candidates = [row for row in active if row.transform is not None and (model is None or row.model == model)
                      and (row.instance is None or row.instance.casefold() == instance.id.casefold())
                      and _matches_placement(row.transform, instance.transform)]
        if len(candidates) != 1:
            raise ValueError(f"could not identify the original native placement of {instance.id}")
        row, = candidates
        active.remove(row)
        matched[instance.id] = row.id
    return matched


def plan_assembly_moves(spec: AssemblySpec, original: ResolvedAssembly, revised: ResolvedAssembly,
                        matched: dict[str, int]) -> tuple[dict[int, Mat], dict[int, int], dict[int, tuple[str, Mat]]]:
    before = {inst.id: inst for inst in original.instances}
    after = {inst.id: inst for inst in revised.instances}
    if before.keys() != after.keys():
        raise ValueError("native placement edits require the original instance count and IDs")
    def bom_quantities(assembly):
        return [(row["source"], row["qty"], row.get("note"), row["instances"]) for row in assembly.bom()]

    if bom_quantities(original) != bom_quantities(revised):
        raise ValueError("native placement edits require the original BOM quantities and sources")
    placements = {component.id: component.place for component in spec.components}
    moves, possible_followers, placement_datums = {}, {}, {}
    for index, inst in enumerate(revised.instances):
        old = before[inst.id]
        native_id = matched[inst.id]
        placement = placements[inst.component]
        moved = not same_frame(old.transform, inst.transform)
        if placement is not None and placement.mode == "offset_csys":
            _, aligned, _ = placement_frames(inst, placement, after)
            _, old_aligned, _ = placement_frames(old, placement, before)
            if not same_frame(old_aligned, aligned):
                moves[native_id] = inst.transform
                placement_datums[native_id] = (placement_datum_name(index), aligned)
            continue
        if not moved:
            continue
        moves[native_id] = inst.transform
        if placement is not None and placement.mode == "coordinate":
            target, aligned, frame = placement_frames(inst, placement, after)
            _, old_aligned, old_frame = placement_frames(old, placement, before)
            if target is not None and frame is not None and old_frame is not None and same_frame(aligned, frame) and same_frame(old_aligned, old_frame):
                possible_followers[native_id] = matched[target]
    return moves, possible_followers, placement_datums


def verify_assembly_placements(original: ResolvedAssembly, revised: ResolvedAssembly,
                               before: list[NativeOccurrence], after: list[NativeOccurrence],
                               matched: dict[str, int]) -> list[dict]:
    current = {row.id: row for row in after}
    if (len(current) != len(after) or {row.id: row.identity for row in before}
            != {row.id: row.identity for row in after}):
        raise ValueError("native assembly occurrence identities or placement status changed")
    old = {inst.id: inst.transform for inst in original.instances}
    if matched.keys() != {inst.id for inst in revised.instances}:
        raise ValueError("revised assembly has different planned instances")
    checked = []
    for inst in revised.instances:
        row = current[matched[inst.id]]
        if row.transform is None or not _matches_placement(row.transform, inst.transform):
            raise ValueError(f"saved native placement of {inst.id} differs from the revised specification; "
                             "面贴面、孔对孔的件会跟着相邻件的尺寸移动，请在同一次修改里把它在装配中的 offset 一起改")
        checked.append({"instance": inst.id, "native_id": row.id,
                        "transform": row.transform, "placement_changed": not same_frame(old[inst.id], inst.transform)})
    return checked
