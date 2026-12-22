"""Plan bottom-up review work from one located export, without assigning make/buy."""
from collections import Counter, defaultdict
import math
import re
from typing import Annotated, Literal

from pydantic import Field

from .assembly_compare import Occurrence, _Tree
from .assembly_split import LocatedTree, _index
from .drawing_delivery import Digest
from .ir.common import Strict
from .ir.assembly_resolve import invert_rigid, matmul
from .occurrence_poses import PoseCheck, check_occurrence_poses


class DefinitionOccurrence(Occurrence):
    # STEP display labels may contain padding. Keep IDs and paths strict.
    name: str = Field(strict=True, pattern=r"^ *\S(.*\S)? *$")


Measure = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]


Coordinate = Annotated[float, Field(strict=True, allow_inf_nan=False)]


class SideBand(Strict):
    side: Literal["+x", "-x", "+y", "-y", "+z", "-z"]
    diameter_mm: Measure
    span_mm: Measure
    station_mm: Measure
    mouth_mm: tuple[Coordinate, Coordinate, Coordinate]


class CylinderFragment(Strict):
    normal: Literal["x", "y", "z"]
    diameter_mm: Measure
    axis_point_mm: tuple[Coordinate, Coordinate, Coordinate]
    station_mm: Coordinate
    min_mm: Coordinate
    max_mm: Coordinate
    faces: int = Field(strict=True, ge=1)
    area_mm2: Measure


class MemberCandidate(Strict):
    body_index: int = Field(strict=True, ge=1)
    axis: Literal["x", "y", "z"]
    center_mm: tuple[Coordinate, Coordinate, Coordinate]
    length_mm: Measure
    section_mm: tuple[Measure, Measure]
    end_area_mm2: Measure
    inner_loops: int = Field(strict=True, ge=1)
    end_margins_mm: tuple[Coordinate, Coordinate, Coordinate, Coordinate] | None
    volume_mm3: Measure
    volume_delta_mm3: Coordinate
    requires_feature_review: bool = Field(strict=True)
    side_bands: list[SideBand] | None = Field(default=None, max_length=512)
    cylinder_fragments: list[CylinderFragment] | None = Field(default=None, max_length=512)


def _member_row(member):
    row = member.model_dump(mode="json")
    if member.side_bands is None:
        row.pop("side_bands")
    if member.cylinder_fragments is None:
        row.pop("cylinder_fragments")
    axis = "xyz".index(member.axis)
    sizes = list(member.section_mm)
    sizes.insert(axis, member.length_mm)
    low = [c-s/2 for c, s in zip(member.center_mm, sizes)]
    seen = set()
    removed = 0.
    for fragment in member.cylinder_fragments or ():
        n = "xyz".index(fragment.normal)
        point = fragment.axis_point_mm
        span = fragment.max_mm - fragment.min_mm
        if (not member.requires_feature_review or n == axis or span <= 0
                or abs(point[n]-low[n]) > 1e-5
                or abs(point[axis]-low[axis]-fragment.station_mm) > 1e-5
                or fragment.min_mm < low[n]-1e-5 or fragment.max_mm > low[n]+sizes[n]+1e-5
                or fragment.area_mm2 > math.pi*fragment.diameter_mm*span*(1+1e-5)+1e-5
                or any(v+fragment.diameter_mm/2 < low[i]-1e-5
                       or v-fragment.diameter_mm/2 > low[i]+sizes[i]+1e-5 for i, v in enumerate(point))):
            raise ValueError("inconsistent member cylinder fragment")
    for band in member.side_bands or ():
        normal = "xyz".index(band.side[1])
        offset = [v-l for v, l in zip(band.mouth_mm, low)]
        edge = sizes[normal] if band.side[0] == "+" else 0.
        key = (band.side, *[round(x, 6) for x in band.mouth_mm])
        if (not member.requires_feature_review or normal == axis or key in seen
                or abs(offset[normal]-edge) > 1e-5 or abs(offset[axis]-band.station_mm) > 1e-5
                or band.span_mm >= sizes[normal]
                or any(min(v, sizes[i]-v) < band.diameter_mm/2-1e-5
                       for i, v in enumerate(offset) if i != normal)):
            raise ValueError("inconsistent member side band")
        seen.add(key)
        removed += math.pi * (band.diameter_mm/2)**2 * band.span_mm
    if member.side_bands:
        row["unexplained_volume_mm3"] = member.volume_delta_mm3 - removed
    return row


class LeafMeasurement(Strict):
    definition: str
    name: str
    local_size_mm: tuple[Measure, Measure, Measure]
    body_volumes_mm3: list[Measure] = Field(min_length=1, max_length=128)
    member_candidates: list[MemberCandidate] | None = Field(default=None, max_length=128)


class UnresolvedLeaf(Strict):
    definition: str
    name: str
    unresolved: str = Field(min_length=1)


class LeafReview(Strict):
    sha256: Digest
    solids: list[LeafMeasurement | UnresolvedLeaf] = Field(min_length=1, max_length=256)
    identity_verified: Literal[False]
    production_release: Literal[False]


class DefinitionTree(Strict):
    sha256: Digest
    geometry: LeafReview | None = None
    rows: list[DefinitionOccurrence] = Field(min_length=2, max_length=100_000)


def _collision_evidence(tasks, conflicts):
    """Compare direct usage in this export. Omitted quantities are zero."""
    if not tasks or not conflicts:
        return []
    parts = {t["definition"]: t["per_parent"] for t in tasks}
    parents = defaultdict(dict)
    for parent, inputs in parts.items():
        for child, count in inputs.items():
            parents[child][parent] = count

    evidence = []
    for ids in conflicts:
        # Sparse columns avoid expanding all pairs in a large name group.
        columns = defaultdict(dict)
        variants = defaultdict(list)
        for key in ids:
            inputs = parts[key]
            variants[tuple(sorted(inputs.items()))].append(key)
            for child, count in inputs.items():
                columns[child][key] = count
        changes = {child: counts for child, counts in sorted(columns.items())
                   if len(counts) != len(ids) or len(set(counts.values())) > 1}
        if not columns:
            status = "leaves_only"
        elif not all(parts[key] for key in ids):
            status = "mixed_depth"
        elif changes:
            status = "different_inputs"
        else:
            status = "same_inputs"
        evidence.append(dict(definitions=ids, status=status, input_groups=list(variants.values()),
                             differing_inputs=changes, used_by={key: parents[key] for key in ids}))
    return evidence


def _attach_geometry(tasks, review):
    leaves = {t["definition"]: t for t in tasks if t["kind"] == "leaf"}
    measured = unresolved = bodies = installed = 0
    for item in review.solids:
        task = leaves.get(item.definition)
        if task is None or task["name"] != item.name or "geometry" in task:
            raise ValueError("unmatched or repeated STEP leaf measurement")
        if isinstance(item, UnresolvedLeaf):
            task["geometry"] = dict(unresolved=item.unresolved)
            unresolved += 1
            continue
        volumes = sorted(item.body_volumes_mm3)
        task["geometry"] = dict(local_size_mm=list(item.local_size_mm), body_volumes_mm3=volumes)
        if item.member_candidates is not None:
            seen = set()
            for member in item.member_candidates:
                i = member.body_index
                if i in seen or i > len(volumes) or volumes[i-1] != member.volume_mm3:
                    raise ValueError("unmatched or repeated member body")
                seen.add(i)
                product = member.length_mm * member.end_area_mm2
                if (not math.isclose(product - member.volume_mm3, member.volume_delta_mm3, abs_tol=1e-7)
                        or member.end_area_mm2 > math.prod(member.section_mm)
                        or member.length_mm <= max(member.section_mm)
                        or (not member.requires_feature_review
                            and not math.isclose(product, member.volume_mm3, rel_tol=1e-7))):
                    raise ValueError("inconsistent member measurements")
            task["geometry"]["member_candidates"] = [_member_row(m) for m in item.member_candidates]
        measured += 1
        bodies += len(volumes)
        installed += len(volumes) * task["instances"]
    return dict(measured=measured, unresolved=unresolved, missing=len(leaves) - measured - unresolved,
                measured_bodies=bodies, measured_body_occurrences=installed)


def _number_candidates(labels):
    # A leading catalogue-like token is a review hint, never a confirmed number.
    groups = defaultdict(list)
    for key, name in labels.items():
        token = name.strip().split(maxsplit=1)[0]
        if (re.fullmatch(r"[A-Za-z0-9]+(?:[-.][A-Za-z0-9]+)+", token)
                and any(c.isdigit() for c in token) and any(c.isalpha() for c in token)):
            groups[token.upper()].append(key)
    return [dict(candidate=token, definitions=sorted(ids)) for token, ids in sorted(groups.items())
            if len({labels[k].strip().casefold() for k in ids}) > 1]


def _compare_geometry(groups, tasks):
    by_id = {t["definition"]: t for t in tasks}
    for group in groups:
        rows = [by_id[k] for k in group["definitions"]]
        if any(t["kind"] != "leaf" for t in rows):
            continue
        measurements = [t.get("geometry", {}) for t in rows]
        if not all("body_volumes_mm3" in m for m in measurements):
            group["geometry_comparison"] = dict(status="incomplete")
            continue
        volumes = [m["body_volumes_mm3"] for m in measurements]
        sizes = [m["local_size_mm"] for m in measurements]
        comparison = dict(local_size_span_mm=[max(a)-min(a) for a in zip(*sizes)])
        if len({len(v) for v in volumes}) > 1:
            comparison.update(status="body_count_differs")
        else:
            comparison.update(status="measures_only",
                              volume_span_mm3=[max(v)-min(v) for v in zip(*volumes)])
        group["geometry_comparison"] = comparison


def plan_definition_review(request: DefinitionTree) -> dict:
    """Keep file-local identities separate even when display names collide."""
    labels, groups = {}, defaultdict(set)
    for row in request.rows:
        if labels.setdefault(row.definition, row.name) != row.name:
            raise ValueError("multiple labels for the same definition")
        groups[row.name.strip().casefold()].add(row.definition)
    # Reuse hierarchy validation and signatures without treating names as IDs.
    tree = _Tree([r.model_copy(update={"name": r.definition}) for r in request.rows], {})
    root = next(r for r in request.rows if not r.path)
    result = _plan(request, tree, root, located=False)
    conflicts = [sorted(ids) for _, ids in sorted(groups.items()) if len(ids) > 1]
    candidates = _number_candidates(labels)
    affected = {key for group in conflicts for key in group}
    affected.update(k for group in candidates for k in group["definitions"])
    if request.geometry is not None:
        if request.geometry.sha256 != request.sha256 or not result["tasks"]:
            raise ValueError("geometry requires a matching digest and consistent tree")
        result["geometry_coverage"] = _attach_geometry(result["tasks"], request.geometry)
    for task in result["tasks"]:
        blocked = sorted(affected.intersection(task["per_parent"]))
        key = task["definition"]
        if blocked:
            affected.add(key)
        task.update(requires_identity_review=key in affected, blocked_by=blocked)
    result.update(scope="file_local_structure_only", identity_verified=False, poses_checked=False,
                  name_collisions=conflicts, definition_count=len(labels), number_candidates=candidates,
                  collision_evidence=_collision_evidence(result["tasks"], conflicts))
    if request.geometry is not None:
        _compare_geometry([*candidates, *result["collision_evidence"]], result["tasks"])
    return result


def plan_breakdown(request: LocatedTree) -> dict:
    return _plan(request, *_index(request), located=True)


def _plan(request, tree, root, *, located):
    children = defaultdict(list)
    occurrences = defaultdict(list)
    for row in sorted(request.rows, key=lambda row: row.path):
        occurrences[row.definition].append(row)
        if row.path:
            children[tuple(row.path[:-1])].append(row)

    affected = set()
    if located:
        global_poses = check_occurrence_poses(PoseCheck(exchange=[r for r in request.rows if r.path]))
        overlaps = global_poses["coincident"]
        affected = {tree.labels[p["name"]][0] for p in overlaps}
    conflicts = []
    for key, rows in occurrences.items():
        first = tree.signatures[tuple(rows[0].path)]
        for row in rows[1:]:
            if tree.signatures[tuple(row.path)] != first:
                conflicts.append(dict(definition=key, reference=rows[0].path, path=row.path))
    result = dict(ok=True, sha256=request.sha256, root=root.definition, structure_conflicts=conflicts,
                  source_verified=False, production_release=False, scope="definition_review",
                  occurrence_count=len(request.rows), tasks=[])
    if located:
        result["coincident"] = overlaps
    if conflicts:
        return result

    def local(row):
        inverse = invert_rigid(row.matrix_mm)
        return [child.model_copy(update={"matrix_mm": matmul(inverse, child.matrix_mm)})
                for child in children[tuple(row.path)]]

    # All copies have the same hierarchy. Deepest occurrence of any child
    # is strictly deeper than the deepest occurrence of its parent.
    tasks = {}
    for key in sorted(occurrences, key=lambda k: -max(len(r.path) for r in occurrences[k])):
        rows = occurrences[key]
        reference = local(rows[0]) if located else children[tuple(rows[0].path)]
        inputs = Counter(r.definition for r in reference)
        level = 1 + max((tasks[k]["level"] for k in inputs), default=-1)
        issues = []
        if located and reference:
            for i, row in enumerate(rows):
                poses = check_occurrence_poses(PoseCheck(exchange=local(row) if i else reference,
                                                         native=reference if i else None))
                if not poses["passed"]:
                    issues.append(dict(path=row.path, coincidences=len(poses["coincident"]),
                                       unresolved=len(poses["unresolved"])))
        tasks[key] = dict(definition=key, name=rows[0].name, level=level,
                          kind="assembly" if inputs else "leaf", paths=[r.path for r in rows],
                          instances=len(rows), per_parent=dict(sorted(inputs.items())))
        if located:
            blocked = sorted(k for k in inputs if tasks[k]["requires_pose_review"])
            tasks[key].update(pose_issues=issues, blocked_by=blocked,
                              requires_pose_review=bool(issues or blocked or key in affected))
    result["tasks"] = sorted(tasks.values(), key=lambda r: (r["level"], r["name"]))
    return result
