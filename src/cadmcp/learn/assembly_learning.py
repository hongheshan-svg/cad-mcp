"""Learn only changed file identities and local placement observations from native captures."""
import hashlib
import json
import math
from graphlib import TopologicalSorter
from pathlib import Path

from pydantic import Field

from ..drawing_delivery import Digest, Label
from ..guide_screw_check import RouteExport
from ..ir.assembly_resolve import invert_rigid, matmul
from ..ir.common import Strict
from .delta import StudyItem, StudyUnit, plan_delta
from .occurrences import installed_occurrences


class LayoutCapture(Strict):
    source: Label
    structure: Label
    structure_sha256: Digest
    assembly_sha256: Digest
    configuration: Label
    datum: Label
    relative_to: dict[Label, Label] = Field(default_factory=dict, max_length=4094)
    roles: dict[Label, Label] = Field(default_factory=dict, max_length=4095)


class AssemblyLearning(Strict):
    completed: list[LayoutCapture] = Field(default_factory=list, max_length=8)
    candidates: list[LayoutCapture] = Field(min_length=1, max_length=8)
    screen_distance_mm: float | None = Field(default=None, strict=True, ge=0, le=1e6,
                                             description="两静态快照中需比较的实体包围盒间距上限，单位 mm")
    neighbor_exports: list[RouteExport] = Field(default_factory=list, max_length=8,
                                                description="按原生摘要和构型匹配。只对变化相邻对做静态实体复算")


# Only a generated root can have thousands of dependencies. Keep the small
# limits of the general, user-supplied study graph.
class _Inventory(StudyItem):
    depends_on: dict[Label, Label] = Field(max_length=8192)


class _Layout(StudyUnit):
    items: dict[Label, StudyItem] = Field(min_length=2, max_length=8192)


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _pose_key(m):
    # Fixed bins avoid non-transitive comparisons. A boundary can cause extra
    # work, never a chain of increasingly different poses via fuzzy matches.
    return _digest([[round(value*(10**6 if k == 3 else 10**9)) for k, value in enumerate(row)]
                    for row in m[:3]])


def _layout(q, snapshot, distance=None):
    root, occurrences = installed_occurrences(q, snapshot)
    files = snapshot["native_sha256"]
    if (set(files) != {root, *(f for f, _, _ in occurrences.values())}
            or snapshot.get("file", root) != root or any(f == root for f, _, _ in occurrences.values())):
        raise ValueError("layout inventory differs from the assembly tree")
    if (q.datum not in occurrences or q.datum in q.relative_to or not q.roles.keys() <= occurrences.keys()
            or not q.relative_to.keys() <= occurrences.keys() or not set(q.relative_to.values()) <= occurrences.keys()):
        raise ValueError("require an active datum, members and local references")
    roles = {path: q.roles.get(path, path) for path in occurrences}
    if len(set(roles.values())) != len(roles):
        raise ValueError("each occurrence needs a distinct role")
    anchors = {p: q.relative_to.get(p, q.datum) for p in occurrences if p != q.datum}
    # A single connected datum tree is needed to retain the position of
    # every module. A closed loop could hide a whole module moving.
    TopologicalSorter({p: [ref] for p, ref in anchors.items()}).prepare()

    items, tree, observations = {}, {}, {}
    for path, (file, config, matrix) in occurrences.items():
        role = roles[path]
        kind = Path(file).suffix.lower()
        parent = path.rpartition("/")[0]
        ref = anchors.get(path)
        base = roles[ref] if ref else None
        tree[role] = [roles.get(parent), base]
        items["file/"+role] = StudyItem(method="layout/native"+kind+"/v1",
                                       configuration=config, sha256=files[file])
        local = None
        if ref:
            local = matmul(invert_rigid(occurrences[ref][2]), matrix)
            items["pose/"+role] = StudyItem(method="layout/relative/v1", configuration="mm-1e-6/rotation-1e-9",
                                            sha256=_pose_key(local),
                                            depends_on={"datum": "file/"+base, "member": "file/"+role})
        observations[role] = dict(path=path, kind=kind, configuration=config, sha256=files[file],
                                  relative_to=base, matrix_mm=local, assembly_parent=roles.get(parent))
    # Include every role, parent and quantity even for repeated identical
    # occurrences. Neither an assembly filename nor its save time is a layout.
    items["layout"] = _Inventory(method="layout/active-tree/v1", configuration=q.configuration,
                                 sha256=_digest(tree), depends_on={key: key for key in items})
    unit = _Layout(source=q.source, items=items)
    report = dict(source=q.source, structure_sha256=q.structure_sha256, assembly_sha256=q.assembly_sha256,
                  configuration=q.configuration, datum=roles[q.datum], observations=observations)
    screen = None
    if distance is not None:
        from .layout_neighbors import nearby
        screen = nearby(snapshot, occurrences, roles, distance)
    return unit, report, screen


def _rotation_deg(r):
    sine = math.hypot(r[2][1]-r[1][2], r[0][2]-r[2][0], r[1][0]-r[0][1])
    return math.degrees(math.atan2(sine, sum(r[i][i] for i in range(3))-1))


def _proposals(before, after, changed):
    """Identify coincident rigid displacements without inferring a mechanical connection."""
    old, new = before["observations"], after["observations"]
    groups, rotated = {}, {}

    def translation_key(ref, vector):
        return ref, tuple(round(x * 10**6) for x in vector)

    def has_rotation(shift):
        return any(round((shift[i][j] - int(i == j)) * 10**9) for i in range(3) for j in range(3))

    for row in changed:
        if row["fields"] != ["relative_pose"]:
            continue
        role = row["role"]
        shift = matmul(new[role]["matrix_mm"], invert_rigid(old[role]["matrix_mm"]))
        key = (new[role]["relative_to"], _pose_key(shift))
        groups.setdefault(key, []).append((role, shift))
        if has_rotation(shift):
            rotated.setdefault(translation_key(key[0], row["origin_change_mm"]), []).append(role)

    def relative_key(observations, anchor, role):
        frame = invert_rigid(observations[anchor]["matrix_mm"])
        return _pose_key(matmul(frame, observations[role]["matrix_mm"]))

    proposals = []
    for (ref, _), entries in groups.items():
        if len(entries) < 2:
            continue
        anchor, shift = entries[0]
        # Check every relative pose again. Tiny rotation differences can
        # give large errors at distance even in the same displacement bin.
        members = [role for role, _ in entries[1:]
                   if relative_key(old, anchor, role) == relative_key(new, anchor, role)]
        if not members:
            continue

        def mapping(obs):
            return {obs[role]["path"]: obs[anchor]["path"] for role in members}

        origin_errors, angle_errors = [], []
        for role in members:
            prediction = matmul(shift, old[role]["matrix_mm"])
            actual = new[role]["matrix_mm"]
            origin_errors.append(math.hypot(*(prediction[i][3]-actual[i][3] for i in range(3))))
            angle_errors.append(_rotation_deg(matmul(prediction, invert_rigid(actual))))
        exceptions = []
        if not has_rotation(shift):
            exceptions = rotated.get(translation_key(ref, [row[3] for row in shift[:3]]), [])
        proposals.append(dict(reference=ref, anchor=anchor, members=[anchor, *members], shift_mm=shift,
                              previous_relative_to=mapping(old), current_relative_to=mapping(new),
                              max_origin_residual_mm=max(origin_errors), max_rotation_residual_deg=max(angle_errors),
                              same_translation_different_rotation=exceptions,
                              mechanical_link_verified=False))
    return proposals


def _changes(before, after):
    a, b = before["observations"], after["observations"]
    changed = []
    for role in sorted(a.keys() & b.keys()):
        one, two = a[role], b[role]
        fields = [k for k in ("kind", "configuration", "sha256", "assembly_parent", "relative_to")
                  if one[k] != two[k]]
        row = dict(role=role, fields=fields)
        old, new = one["matrix_mm"], two["matrix_mm"]
        base = one["relative_to"]
        if base and base == two["relative_to"]:
            if any(a[base][k] != b[base][k] for k in ("kind", "configuration", "sha256")):
                fields.append("datum_definition")
            elif _pose_key(old) != _pose_key(new):
                fields.append("relative_pose")
                row["origin_change_mm"] = [new[i][3]-old[i][3] for i in range(3)]
                r = matmul(new, invert_rigid(old))
                row["rotation_deg"] = _rotation_deg(r)
        if fields:
            changed.append(row)
    return dict(previous=before["source"], current=after["source"],
                added=sorted(b.keys()-a.keys()), removed=sorted(a.keys()-b.keys()),
                changed=changed, unchanged=len(a.keys() & b.keys())-len(changed),
                grouping_proposals=_proposals(before, after, changed),
                configuration_changed=before["configuration"] != after["configuration"])


def plan_assembly_learning(request, load, *, load_part=None):
    """Keep local pose learning separate from machine-level motion and interference checks."""
    completed, candidates, reports = [], [], []
    distance = request.screen_distance_mm
    if distance is not None and len(request.completed) != 1:
        raise ValueError("neighbor comparison requires one completed layout")
    if request.neighbor_exports:
        if distance is None or load_part is None:
            raise ValueError("neighbor exports require a screen distance and a part loader")
        from .layout_neighbors import PairChecks
        checks = PairChecks(request.neighbor_exports, load_part)
    for q in request.completed:
        unit, reference, previous = _layout(q, load(q), distance)
        completed.append(unit)
    for q in request.candidates:
        unit, report, current = _layout(q, load(q), distance)
        if len(completed) == 1:
            report["changes"] = _changes(reference, report)
            if distance is not None:
                from .layout_neighbors import compare_neighbors
                neighbors = compare_neighbors(previous, current, distance, _pose_key)
                if request.neighbor_exports:
                    checks.inspect(neighbors, previous, current)
                report["changes"]["neighbors"] = neighbors
        candidates.append(unit)
        reports.append(report)
    if request.neighbor_exports and not checks.all_used():
        raise ValueError("unmatched export or no changed neighbor pair for that definition")
    return dict(**plan_delta(completed, candidates), captures=reports,
                scope="file_identity_and_datum_relative_layout_only", translation_bin_mm=1e-6,
                rotation_entry_bin=1e-9, geometry_verified=False, motion_authorized=False)
