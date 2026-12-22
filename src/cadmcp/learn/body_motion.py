"""Map independently moving solids in one native part back to the SW snapshot."""
import math
from typing import Literal

from pydantic import Field

from ..drawing_delivery import Label
from ..guide_screw_check import RouteExport
from ..ir.common import Strict
from ..slot_layout import Length, Position
from .cycle_solids import PairTrial, _measure, _partition
from .layout_neighbors import PairChecks


class SplitPart(Strict):
    basis: Label = Field(max_length=1024, description="各实体随动关系的依据或试算假设")
    body_groups: list[Label] = Field(min_length=2, max_length=256,
        description="按快照 part_bounds_mm 中的实体顺序列出各自随动组，含固定本体")


class BodySection(PairTrial):
    normal: Literal["X", "Y", "Z"]
    coordinate_mm: Position = Field(description="在装配坐标系中的固定剖切位置")


class BodyCheck(Strict):
    stages: list[Label] = Field(min_length=1, max_length=32)
    timing: Literal["independent", "synchronized"] = "independent"
    exports: list[RouteExport] = Field(default_factory=list, max_length=64)
    distance_error_mm: Length = Field(ge=.001, description="两实体相对测距误差上界")
    resolution_mm: Length = Field(ge=.0001)
    sample_limit: int = Field(default=33, ge=3, le=257, strict=True, description="每段每对实体的采样上限")
    section: BodySection | None = Field(default=None, description="候选零件的分动剖面图，按相同视窗比较各段起末位")


def group_bodies(boxes, owners, splits, names):
    result = {}
    if not splits.keys() <= owners.keys():
        raise ValueError("split only active part occurrences")
    for path, rows in boxes.items():
        if path in splits:
            groups = splits[path].body_groups
            if len(groups) != len(rows) or len(set(groups)) < 2 or owners[path] not in groups:
                raise ValueError("assign every split body, retaining the parent group and a moving group")
            if not set(groups) <= names:
                raise ValueError("unknown body group")
            if any(math.dist(a, b) < .002 for i, a in enumerate(rows) for b in rows[i+1:]):
                raise ValueError("ambiguous split body bounds")
        else:
            groups = [owners[path]]*len(rows)
        result[path] = groups
    if {g for groups in result.values() for g in groups} != names:
        raise ValueError("each group must own at least one body")
    return result


def _match(solids, boxes):
    from .step_pair import _bounds

    actual = [sum(_bounds(s), ()) for s in solids]
    mapping = []
    for box in boxes:
        matches = [j for j, row in enumerate(actual) if math.dist(box, row) < .001]
        if len(matches) != 1 or matches[0] in mapping:
            raise ValueError("cannot uniquely bind the SW body to an installed STEP solid")
        mapping.append(matches[0])
    if len(mapping) != len(solids):
        raise ValueError("unexpected STEP body count")
    return mapping


def _relative_weights(groups, start, end):
    # Exact Fraction comparisons. Opposed collinear moves have relative displacement
    # (a*u+b*v)*direction. Equal-progress samples span every such displacement,
    # even when one side waits. Equal-direction moves do not have this property.
    a, b = [tuple(y-x for x, y in zip(start[g], end[g])) for g in groups]
    axis = next((i for i, (x, y) in enumerate(zip(a, b)) if x*y < 0), None)
    if axis is None or any(x*b[axis] != y*a[axis] for x, y in zip(a, b)):
        return None
    return [float(x/(a[axis]-b[axis])) for x in (a[axis], -b[axis])]


def check_bodies(spec, scene, requests, gap, load, body_groups, initial):
    """Keep all candidates, including those between different bodies of the same occurrence."""
    checks = PairChecks(spec.exports, load)
    definitions, _, _, boxes = scene
    count = sum(len(issues) for _, _, issues in requests.values())
    if count*spec.sample_limit > 1024:
        raise ValueError("reduce the per-pair sample limit or choose fewer stages for body checks")
    paths = {path for _, _, issues in requests.values() for issue in issues for path in issue["paths"]}
    keys = {definitions[k][:2] for k in paths}
    if len(keys) > 64 or not checks.refs.keys() <= keys:
        raise ValueError("check body export scope and captured configurations")
    missing = [dict(native_sha256=digest, configuration=config,
                    paths=sorted(k for k in paths if definitions[k][:2] == (digest, config)))
               for digest, config in sorted(keys-checks.refs.keys())]
    stages = {name: dict(candidates=[dict(paths=r["paths"], body_indices=r["body_indices"],
                                          groups=r["groups"]) for r in issues], pairs=[])
              for name, (_, _, issues) in requests.items()}
    result = dict(stages=stages, timing=spec.timing, missing_exports=missing, bindings={}, initial_body_shifts_mm=initial,
                  distance_error_mm=spec.distance_error_mm, resolution_mm=spec.resolution_mm,
                  clearance_mm=gap, static_pairs_checked=False, production_release=False, motion_authorized=False)
    if missing or not paths:
        return dict(result, status="needs_exports" if missing else "no_box_candidates")
    if load is None:
        raise ValueError("body checks require verified STEP files")
    if spec.section and (len(requests) > 6 or sum(len(boxes[k]) for k in paths) > 64):
        raise ValueError("limit motion section to six stages and 64 bodies")
    placed = {}
    for k in sorted(paths):
        solids = checks.placed(scene, k)
        indices = _match(solids, boxes[k])
        placed[k] = [solids[j] for j in indices]
        result["bindings"][k] = dict(step_sha256=checks.refs[definitions[k][:2]].sha256,
                                     step_body_ids=[j+1 for j in indices])
    for name, (start, end, _) in requests.items():
        stage = stages[name]
        for pair in stage["candidates"]:
            indices = list(zip(pair["paths"], pair["body_indices"], strict=True))
            step_ids = [result["bindings"][path]["step_body_ids"][i] for path, i in indices]
            selected = [[placed[k][i]] for k, i in indices]
            first, last = ([[float(v)+(initial[k][i][axis] if k in initial else 0.)
                             for axis, v in enumerate(poses[g])]
                            for (k, i), g in zip(indices, pair["groups"])] for poses in (start, end))

            def measure(offsets):
                data = _measure(*selected, offsets)
                data["nearest_step_bodies"] = step_ids
                if data["overlapping_step_bodies"]:
                    data["overlapping_step_bodies"] = step_ids
                for conflict in data["conflicts"]:
                    conflict["step_bodies"] = step_ids
                return data

            weights = _relative_weights(pair["groups"], start, end) if spec.timing == "independent" else None
            if weights:
                row = _partition(spec.model_copy(update={"timing": "synchronized"}), first, last, gap, measure)
                row.update(progress_basis="relative_displacement", progress_weights=weights,
                           relative_tail=row.pop("separated_tail"))
            else:
                row = _partition(spec, first, last, gap, measure)
                row["progress_basis"] = "independent" if row["progress_dimensions"] == 2 else "stage"
            stage["pairs"].append(dict(pair, step_body_ids=step_ids, **row))
        states = {row["status"] for row in stage["pairs"]}
        stage["status"] = next((s for s in ("conflicting_zero", "overlap", "below_clearance",
                                             "unresolved", "separated") if s in states), "no_box_candidates")
    if spec.section:
        from ..body_sheet import motion_sections

        result["section"] = motion_sections(spec.section, requests, placed, scene[1], body_groups, result)
    return dict(result, status="review_required")
