"""Bound the clearance of two exported part occurrences on a translation stage."""
from heapq import heappop, heappush
from itertools import product
import math
from typing import Literal

from pydantic import Field

from ..drawing_delivery import Label
from ..guide_screw_check import RouteExport
from ..ir.assembly_resolve import translate
from ..ir.common import Strict
from ..slot_layout import Length
from .layout_neighbors import PairChecks


class PairTrial(Strict):
    prefix: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,19}$")
    revision: Label


class CycleSolids(Strict):
    stage: Label
    paths: tuple[Label, Label] = Field(description="两个不同随动组的零件实例完整路径，逐实体交叉核对")
    exports: list[RouteExport] = Field(min_length=1, max_length=2, description="每个原生摘要和构型组合一份局部坐标 STEP")
    timing: Literal["independent", "synchronized"] = "independent"
    distance_error_mm: Length = Field(ge=.001, description="另扣的两件相对测距误差上界，含导出、位姿与计算误差")
    resolution_mm: Length = Field(ge=.0001, description="细分停止的相对位移跨度，未证实的区间保留待核")
    sample_limit: int = Field(default=33, ge=3, le=257, strict=True)
    pair_trial: PairTrial | None = Field(default=None, description="按两个零件各自的装配位姿另出局部复核规格")


class CycleSweep(Strict):
    stage: Label
    distance_error_mm: Length = Field(ge=.001, description="相对误差上界，同时用于扩大邻件搜索范围和扣减测距")
    resolution_mm: Length = Field(ge=.0001)
    sample_limit: int = Field(default=33, ge=3, le=257, strict=True, description="每对实例的采样上限")
    exports: list[RouteExport] = Field(default_factory=list, max_length=64, description="留空可先查所需定义")
    trial: PairTrial | None = Field(default=None, description="移动组与全部候选邻件的局部装配、图纸规格")
    sections: bool = Field(default=False, strict=True, description="过起末位最近点对作两件的局部剖切轮廓，仅供审图")


def _measure(left, right, offsets):
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape

    from .step_pair import ConflictingZero, _common, _mounted

    a, b = ([_mounted(body, translate(*xyz)[:3], copy=False) for body in group]
            for group, xyz in zip((left, right), offsets))
    nearest, peak, conflicts = None, None, []
    for i, x in enumerate(a, 1):
        for j, y in enumerate(b, 1):
            distance = BRepExtrema_DistShapeShape(x, y)
            if not distance.IsDone() or not distance.NbSolution():
                raise ValueError("incomplete STEP distance")
            d = distance.Value()
            if not math.isfinite(d) or d < 0:
                raise ValueError("invalid STEP distance")
            try:
                volume = _common(x, y)
            except ConflictingZero as exc:
                conflicts.append(dict(step_bodies=[i, j], witness=exc.witness))
                volume = 0.
            if volume or distance.InnerSolution():
                d = 0.
            if nearest is None or d < nearest[0]:
                points = None
                if d > 0:
                    points = [list(p.Coord()) for p in (distance.PointOnShape1(1), distance.PointOnShape2(1))]
                    if not math.isclose(math.dist(*points), d, abs_tol=1e-6):
                        raise ValueError("STEP nearest points disagree with distance")
                nearest = d, [i, j], points
            if peak is None or volume > peak[0]:
                peak = volume, [i, j]
    return dict(distance_mm=None if conflicts else nearest[0], nearest_step_bodies=nearest[1],
                nearest_points_mm=None if conflicts else nearest[2],
                largest_body_overlap_mm3=None if conflicts else peak[0],
                overlapping_step_bodies=peak[1] if peak[0] else None, conflicts=conflicts)


def _partition(spec, start, end, gap, evaluate):
    """Cover the whole progress domain. Never clear an unmeasured cell on budget exhaustion."""
    vectors = [tuple(y-x for x, y in zip(a, b)) for a, b in zip(start, end)]
    separate = spec.timing == "independent" and all(any(v) for v in vectors)
    directions = [vectors[0], tuple(-d for d in vectors[1])] if separate else [
        tuple(a-b for a, b in zip(*vectors))]
    samples, cells, pending = {}, [], []
    error = spec.distance_error_mm

    def sample(point):
        if point not in samples:
            progress = point if separate else point*2
            xyz = [[a+t*d for a, d in zip(base, v)] for base, v, t in zip(start, vectors, progress)]
            result = evaluate(xyz)
            distance = result["distance_mm"]
            if result["conflicts"]:
                state = "conflicting_zero"
            elif result["largest_body_overlap_mm3"]:
                state = "overlap"
            elif distance+error < gap:
                state = "below_clearance"
            elif distance-error >= gap:
                state = "separated"
            else:
                state = "uncertain"
            samples[point] = dict(progress=list(progress), offsets_mm=xyz, status=state, **result)
        return samples[point]

    def enqueue(bounds):
        # Distance between any two rigid sets is 1-Lipschitz in their relative
        # displacement. Maximum displacement from the centre occurs at a corner.
        spans = [tuple((hi-lo)*x for x in v) for (lo, hi), v in zip(bounds, directions)]
        diameter = max(math.hypot(*(sum(s*x for s, x in zip(signs, axis)) for axis in zip(*spans)))
                       for signs in product((-1, 1), repeat=len(spans)))
        heappush(pending, (-diameter, bounds, max(range(len(spans)), key=lambda i: math.hypot(*spans[i]))))

    n = len(directions)
    sample((0.,)*n)
    sample((1.,)*n)
    enqueue(((0., 1.),)*n)
    while pending:
        negative, bounds, axis = heappop(pending)
        centre = tuple((a+b)/2 for a, b in bounds)
        cell = dict(progress_ranges=[list(pair) for pair in bounds])
        if len(samples) >= spec.sample_limit:
            cells.append(dict(cell, status="budget_exhausted"))
            continue
        row = sample(centre)
        if row["conflicts"]:
            cells.append(dict(cell, status="conflicting_zero"))
            continue
        radius = -negative/2
        low = max(0., row["distance_mm"]-error-radius)
        high = row["distance_mm"]+error+radius
        cell.update(lower_mm=low, upper_mm=high)
        if low >= gap:
            cells.append(dict(cell, status="separated"))
        elif high < gap:
            cells.append(dict(cell, status="below_clearance"))
        elif -negative <= spec.resolution_mm:
            cells.append(dict(cell, status="unresolved"))
        else:
            lo, hi = bounds[axis]
            for half in ((lo, centre[axis]), (centre[axis], hi)):
                enqueue(bounds[:axis]+(half,)+bounds[axis+1:])

    values = [samples[k] for k in sorted(samples)]
    states = {s["status"] for s in values}
    unresolved = [c for c in cells if c["status"] != "separated"]
    if "conflicting_zero" in states:
        status = "conflicting_zero"
    elif "overlap" in states:
        status = "overlap"
    elif "below_clearance" in states:
        status = "below_clearance"
    elif unresolved or "uncertain" in states:
        status = "unresolved"
    else:
        status = "separated"
    tail = None
    if not separate and "conflicting_zero" not in states and values[-1]["status"] == "separated":
        t = max((c["progress_ranges"][0][1] for c in unresolved), default=0.)
        if t < 1 and all(r["status"] == "separated" for r in values if r["progress"][0] >= t):
            tail = dict(from_progress=t, offsets_mm=[[a+t*d for a, d in zip(base, v)]
                                                     for base, v in zip(start, vectors)],
                        lower_mm=min(c["lower_mm"] for c in cells if c["progress_ranges"][0][0] >= t))
    return dict(status=status, samples=values, cells=sorted(cells, key=lambda c: c["progress_ranges"]),
                progress_dimensions=n, separated_tail=tail, sample_count=len(values))


def check_cycle_solids(spec, scene, owners, start, end, gap, load, *, checks=None, section_budget=None):
    if load is None or any(k not in owners for k in spec.paths):
        raise ValueError("require both installed part paths and a verified STEP loader")
    groups = [owners[k] for k in spec.paths]
    if groups[0] == groups[1] or not any(start[g] != end[g] for g in groups):
        raise ValueError("choose a moving inter-group pair")
    definitions = scene[0]
    keys = [definitions[k][:2] for k in spec.paths]
    if checks is None:
        checks = PairChecks(spec.exports, load)
        if set(keys) != checks.refs.keys():
            raise ValueError("STEP exports must match both captured digests and configurations exactly")
    if math.prod(definitions[k][2] for k in spec.paths)*spec.sample_limit > 1024:
        raise ValueError("reduce the sample limit for this multi-body pair")
    a, b = (checks.placed(scene, k) for k in spec.paths)
    initial, final = ([[float(x) for x in poses[g]] for g in groups] for poses in (start, end))
    result = _partition(spec, initial, final, gap, lambda xyz: _measure(a, b, xyz))
    if section_budget is not None:
        from .gap_section import gap_section

        result["sections"] = {key: gap_section((a, b), result["samples"][index], section_budget)
                              for key, index in (("Start", 0), ("End", -1))}
    return dict(stage=spec.stage, paths=list(spec.paths), groups=groups, timing=spec.timing,
                step_sha256=[checks.refs[key].sha256 for key in keys],
                body_counts=[len(a), len(b)], distance_error_mm=spec.distance_error_mm,
                resolution_mm=spec.resolution_mm, production_release=False, motion_authorized=False, **result)


def check_sweep(spec, scene, owners, start, end, group, pairs, gap, load):
    """Each ordered pair uses the moving instance first, so progress has one common meaning."""
    definitions = scene[0]
    keys = {definitions[k][:2] for pair in pairs for k in pair}
    checks = PairChecks(spec.exports, load)
    if not checks.refs.keys() <= keys:
        raise ValueError("unexpected STEP export outside the sweep candidates")
    required = [dict(native_sha256=digest, configuration=config,
                     paths=sorted({k for pair in pairs for k in pair if definitions[k][:2] == (digest, config)}))
                for digest, config in sorted(keys-checks.refs.keys())]
    result = dict(stage=spec.stage, moving_group=group, candidate_pairs=[list(pair) for pair in pairs],
                  missing_exports=required, pairs=[], common_tail=None, production_release=False,
                  motion_authorized=False, static_pairs_checked=False)
    if not pairs:
        return dict(result, status="no_box_candidates")
    count = sum(definitions[a][2]*definitions[b][2] for a, b in pairs)
    if len(keys) > 64 or count*spec.sample_limit > 1024:
        raise ValueError("split the sweep or reduce its per-pair sample limit")
    if required:
        return dict(result, status="needs_exports")
    if spec.sections and len(pairs) > 16:
        raise ValueError("limit section generation to 16 candidate pairs")
    section_budget = [50000] if spec.sections else None
    for pair in pairs:
        exports = [checks.refs[key] for key in sorted({definitions[k][:2] for k in pair})]
        query = CycleSolids(stage=spec.stage, paths=pair, exports=exports, sample_limit=spec.sample_limit,
                            resolution_mm=spec.resolution_mm, distance_error_mm=spec.distance_error_mm)
        row = check_cycle_solids(query, scene, owners, start, end, gap, load,
                                 checks=checks, section_budget=section_budget)
        result["pairs"].append(row)
    rows = result["pairs"]
    tails = [r["separated_tail"] for r in rows]
    if all(tails):
        t = max(tail["from_progress"] for tail in tails)
        result["common_tail"] = dict(from_progress=t, moving_offset_mm=[
            float(x)+t*float(y-x) for x, y in zip(start[group], end[group])],
            limiting_pairs=[r["paths"] for r in rows if r["separated_tail"]["from_progress"] == t],
            lower_mm=min(tail["lower_mm"] for tail in tails))
    states = {r["status"] for r in rows}
    result["status"] = next(s for s in ("conflicting_zero", "overlap", "below_clearance",
                                         "unresolved", "separated") if s in states)
    return result
