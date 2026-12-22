"""Compare disconnected overlap measurements across poses, without granting acceptance."""
import math
from itertools import product
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .axial_overlap import _measurement
from .ir.assembly_resolve import apply, invert_rigid, matmul

Scalar = Annotated[float, Field(strict=True, allow_inf_nan=False, ge=-1e6, le=1e6)]
Row = tuple[Scalar, Scalar, Scalar, Scalar]
Digest = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]


class PairMember(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instance: str = Field(pattern=r"\S", max_length=256)
    configuration: str = Field(pattern=r"\S", max_length=256)
    sha256: Digest
    pose: tuple[Row, Row, Row, Row]

    @model_validator(mode="after")
    def rigid(self):
        x, y, z, last = self.pose
        cross = (x[1]*y[2]-x[2]*y[1], x[2]*y[0]-x[0]*y[2], x[0]*y[1]-x[1]*y[0])
        if (last != (0, 0, 0, 1) or math.dist(cross, z[:3]) > 1e-10
                or any(abs(math.hypot(*r[:3])-1) > 1e-10 for r in (x, y, z))
                or abs(sum(a*b for a, b in zip(x[:3], y[:3]))) > 1e-10):
            raise ValueError("expected rigid part-to-assembly transform in mm")
        return self


class PairSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"\S", max_length=128)
    anchor: PairMember
    mate: PairMember
    report: dict[str, Any]
    report_sha256: Digest
    tree_sha256: Digest


def _extract(snapshot, transform):
    report = snapshot.report
    pair = {snapshot.anchor.instance, snapshot.mate.instance}
    rows = report.get("interferences")
    if (len({n.casefold() for n in pair}) != 2 or report.get("ok") is not True
            or report.get("method") != "exact" or report.get("unconfirmed_interferences") != []
            or report.get("placeholder_instances") or report.get("partial_occurrence_paths")
            or not isinstance(rows, list) or type(report.get("count")) is not int
            or len(rows) != report["count"]):
        raise ValueError("expected a complete exact report and two distinct top-level instances")
    regions, other = [], []
    for index, row in enumerate(rows):
        volume, center, bounds = _measurement(row)
        if set(row["components"]) != pair:
            other.append(index)
            continue
        if "component_paths" in row:
            raise ValueError("nested occurrence paths require independent instance binding")
        corners = [apply(transform, p) for p in product(*zip(bounds[:3], bounds[3:]))]
        low = [min(v) for v in zip(*corners)]
        high = [max(v) for v in zip(*corners)]
        regions.append(dict(index=index, volume_mm3=volume, centroid_mm=apply(transform, center),
                            box_mm=low+high))
        if len(regions) > 128:
            raise ValueError("split large overlap studies")
    return regions, other


def _same(a, b):
    # Fixed readback precision, never a manufacturing tolerance.
    return (abs(a["volume_mm3"]-b["volume_mm3"]) <= 1e-6
            and math.dist(a["centroid_mm"], b["centroid_mm"]) <= 1e-6
            and max(abs(x-y) for x, y in zip(a["box_mm"], b["box_mm"])) <= 1e-6)


def compare_pair_regions(snapshots, *, mate_variants=False):
    if not 2 <= len(snapshots) <= 64 or len({s.name for s in snapshots}) != len(snapshots):
        raise ValueError("expected 2 to 64 uniquely named snapshots")
    base = snapshots[0]
    results = []
    if mate_variants and len({(s.mate.sha256, s.mate.configuration) for s in snapshots}) < 2:
        raise ValueError("expected distinct mate files or configurations")
    for s in snapshots:
        fixed = [(base.anchor, s.anchor)]
        if not mate_variants:
            fixed.append((base.mate, s.mate))
        for a, b in fixed:
            if (a.sha256, a.configuration) != (b.sha256, b.configuration):
                raise ValueError("cannot pool different file versions or configurations")
        transform = matmul(base.anchor.pose, invert_rigid(s.anchor.pose))
        # World AABBs remain tight only under signed permutations of the axes.
        if any(abs(x-round(x)) > 1e-10 for row in transform[:3] for x in row[:3]):
            raise ValueError("relative rotation cannot preserve axis-aligned region bounds")
        aligned = matmul(transform, s.mate.pose)
        same_pose = all(abs(x-y) <= (1e-6 if j == 3 else 1e-10)
                        for row, ref in zip(aligned, base.mate.pose)
                        for j, (x, y) in enumerate(zip(row, ref)))
        regions, other = _extract(s, transform)
        if s is base:
            reference = regions
            if not reference:
                raise ValueError("no reference overlap measured for this pair")
        candidates = [[r["index"] for r in reference if _same(r, row)] for row in regions]
        unique = (len(regions) == len(reference) and all(len(c) == 1 for c in candidates)
                  and len({c[0] for c in candidates}) == len(reference))
        results.append(dict(name=s.name, same_pose=same_pose, regions=regions, reference_indices=candidates,
                            same_regions=unique, other_indices=other, report_sha256=s.report_sha256,
                            tree_sha256=s.tree_sha256, total_mm3=math.fsum(r["volume_mm3"] for r in regions)))
        if mate_variants:
            # Different part origins make relative pose comparisons meaningless.
            results[-1].update(same_pose=None, mate_sha256=s.mate.sha256,
                               mate_configuration=s.mate.configuration, mate_instance=s.mate.instance,
                               delta_mm3=results[-1]["total_mm3"]-results[0]["total_mm3"])
    if mate_variants:
        return dict(status="hold", production_release=False, source_verified=False, reference=base.name,
                    consistent=False, mode="mate_variants", anchor_sha256=base.anchor.sha256,
                    anchor_configuration=base.anchor.configuration,
                    matching_region_measurements=all(r["same_regions"] for r in results), comparisons=results)
    return dict(status="hold", production_release=False, source_verified=False, reference=base.name,
                consistent=all(r["same_pose"] and r["same_regions"] for r in results), comparisons=results)


def bind_pair_snapshot(name, pair, result):
    """Hash canonical measurement and occurrence data from the same native read."""
    from hashlib import sha256
    import json

    def digest(data):
        return sha256(json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                                 allow_nan=False).encode("utf8")).hexdigest()

    tree = result["pair_tree"]
    if set(tree) != set(pair) or result["method"] != "exact":
        raise ValueError("incomplete pair tree or non-exact measurement")
    report = {key: value for key, value in result.items() if key != "pair_tree"}

    def member(key):
        row = tree[key]
        if row["file"] not in result["references"]:
            raise ValueError("unverified pair reference")
        return PairMember(instance=key, sha256=result["native_sha256"][row["file"]],
                          configuration=row["configuration"], pose=row["pose"])

    snapshot = PairSnapshot(name=name, anchor=member(pair[0]), mate=member(pair[1]), report=report,
                            report_sha256=digest(report), tree_sha256=digest(tree))
    _extract(snapshot, [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]])
    return snapshot.model_dump(mode="json")
