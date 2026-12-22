"""Continuous box checks for independently translating groups in a saved assembly."""
from fractions import Fraction
from graphlib import CycleError, TopologicalSorter
from itertools import permutations
from pathlib import Path

from pydantic import Field

from .drawing_delivery import Digest, Label
from .gripper_pose import GripperPose, assess_pose
from .ir import AssemblySpec, DrawingSpec
from .ir.assembly_resolve import euler_xyz, rotate_xyz
from .ir.common import Strict
from .learn.body_motion import BodyCheck, SplitPart, check_bodies, group_bodies
from .learn.cycle_solids import CycleSolids, CycleSweep, check_cycle_solids, check_sweep
from .learn.layout_neighbors import body_inventory
from .learn.occurrences import installed_occurrences
from .slot_layout import Length, Position


class TranslationStage(Strict):
    name: Label
    end_mm: dict[Label, tuple[Position, Position, Position]] = Field(
        description="各刚性组相对保存位的累计 XYZ 位移，含本段不动的组。各组在本段走直线")


class CycleTrial(Strict):
    stage: Label
    issue_index: int = Field(default=0, ge=0, strict=True)
    route_axes: str | None = Field(default=None, pattern="^[XYZ]{2,3}$")
    prefix: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,19}$")
    revision: Label


class TranslationCycle(Strict):
    basis: Label = Field(max_length=1024)
    structure: Label
    structure_sha256: Digest
    assembly_sha256: Digest
    configuration: Label
    groups: dict[Label, list[Label]] = Field(min_length=2, max_length=128,
        description="按刚性随动关系分组。所有活动零件实例完整路径恰好出现一次，包含固定组")
    stages: list[TranslationStage] = Field(min_length=1, max_length=32)
    clearance_mm: Length = Field(description="含误差的要求净距，至少一个装配坐标轴方向须达到此值")
    trial: CycleTrial | None = None
    solids: CycleSolids | None = None
    sweep: CycleSweep | None = Field(default=None, description="单组直移时，从全装配自动筛邻件并求共同净距尾段")
    split_parts: dict[Label, SplitPart] = Field(default_factory=dict, max_length=128,
        description="按完整实例路径分配多实体零件的运动，分动组仅带内部实体时可在 groups 中填空列表")
    body_check: BodyCheck | None = Field(default=None, description="按快照实体编号核对若干段中的全部包络疑点")
    gripper_trial: GripperPose | None = Field(default=None, description="将一个气爪、两指和产品在指定阶段终位转换成局部原生复装计划")


def _mm(x):
    return Fraction(str(x))


_ZERO = (_mm(0),)*3


def _region(constraints, gap):
    """Clip the unit square of independent progress (u,v) against six half-planes.

    A nonempty interior means all three projected gaps can be strictly below
    the limit. Equality at the clearance boundary is allowed. The average of
    vertices witnesses all strict inequalities unless one is always tight.
    """
    zero, one = Fraction(), Fraction(1)
    poly = [(zero, zero), (one, zero), (one, one), (zero, one)]
    for a, b, c in constraints:
        clipped = []
        p = poly[-1]
        d = a*p[0]+b*p[1]-c-gap
        for q in poly:
            e = a*q[0]+b*q[1]-c-gap
            if (d < 0 < e) or (e < 0 < d):
                clipped.append(tuple(x+(y-x)*d/(d-e) for x, y in zip(p, q)))
            if e <= 0:
                clipped.append(q)
            p, d = q, e
        if not clipped:
            return None
        poly = clipped
    u, v = (sum(values)/len(poly) for values in zip(*poly))
    if all(a*u+b*v < c+gap for a, b, c in constraints):
        return u, v
    return None


def _leg(constraints, gap, start=(0, 0), end=(1, 1)):
    """Intersect each strict projected inequality with a straight progress segment."""
    lo, hi = Fraction(), Fraction(1)
    for a, b, c in constraints:
        slope = a*(end[0]-start[0])+b*(end[1]-start[1])
        rhs = c+gap-a*start[0]-b*start[1]
        if slope > 0:
            hi = min(hi, rhs/slope)
        elif slope < 0:
            lo = max(lo, rhs/slope)
        elif rhs <= 0:
            return None
        if lo >= hi:
            return None
    return lo, hi


def _constraints(p, q):
    # SW part_bounds_mm is [xmin,ymin,zmin,xmax,ymax,zmax].
    a, da = p
    b, db = q
    return [(x, y, z) for i in range(3) for x, y, z in (
        (da[i], -db[i], b[i+3]-a[i]), (-da[i], db[i], a[i+3]-b[i]))]


def _pair(p, q, gap):
    cuts = _constraints(p, q)
    hit = _region(cuts, gap)
    if hit is None:
        return None
    sync = _leg(cuts, gap)
    overlap = _leg(cuts, 0)
    strict = _region(cuts, 0)
    if overlap:
        hit = ((overlap[0]+overlap[1])/2,)*2
    elif strict:
        hit = strict
    elif sync:
        hit = ((sync[0]+sync[1])/2,)*2

    def ordered(mid):
        return not (_leg(cuts, gap, end=mid) or _leg(cuts, gap, start=mid))

    return dict(witness_progress=list(map(float, hit)),
                positive_box_overlap=strict is not None,
                synchronized_interval=list(map(float, sync)) if sync else None,
                synchronized_overlap_interval=list(map(float, overlap)) if overlap else None,
                start_below=all(0 < c+gap for _, _, c in cuts),
                end_below=all(a+b < c+gap for a, b, c in cuts),
                first_then_second=ordered((1, 0)), second_then_first=ordered((0, 1)))


def _sub(a, b):
    return tuple(x-y for x, y in zip(a, b))


def _screen(bodies, start, end, gap, budget, *, probe=False):
    delta = {k: _sub(end[k], start[k]) for k in start}
    intervals = []
    for group, path, index, box in bodies:
        d = delta[group]
        b = tuple(x+start[group][i % 3] for i, x in enumerate(box))
        lo = tuple(b[i]+min(0, d[i]) for i in range(3))
        hi = tuple(b[i+3]+max(0, d[i]) for i in range(3))
        intervals.append((lo, hi, group, path, index, (b, d)))
    active, issues = [], []
    for item in sorted(intervals):
        lo, hi, g, path, index, motion = item
        active = [row for row in active if row[1][0]+gap > lo[0]]
        budget[0] -= len(active)
        if budget[0] < 0:
            raise ValueError("split dense cycle into smaller work zones")
        for low, high, h, other, j, neighbor in active:
            if g == h or delta[g] == delta[h] == _ZERO:
                continue
            if any(high[i]+gap <= lo[i] or hi[i]+gap <= low[i] for i in (1, 2)):
                continue
            budget[1] -= 1
            if budget[1] < 0:
                raise ValueError("too many close body pairs for one cycle")
            row = _pair(motion, neighbor, gap)
            if row:
                if probe:
                    return True
                issues.append(dict(groups=[g, h], paths=[path, other], body_indices=[index, j], **row))
                if len(issues) > 512:
                    raise ValueError("split the stage to review more than 512 conflicts")
        active.append(item)
    return False if probe else issues


def _batches(moving, issues):
    order = TopologicalSorter()
    for g in sorted(moving):
        order.add(g)
    for issue in issues:
        a, b = issue["groups"]
        ab, ba = issue["first_then_second"], issue["second_then_first"]
        if not ab and not ba:
            return None
        if ab and ba:
            # Either serial order can work. Avoid fixing an arbitrary direction
            # until all mandatory dependencies are known.
            continue
        if ab:
            order.add(b, a)
        else:
            order.add(a, b)
    try:
        order.prepare()
    except CycleError:
        return None
    batches = []
    while order.is_active():
        ready = []
        for g in sorted(order.get_ready()):
            for batch in ready:
                if not any(g in r["groups"] and set(batch).intersection(r["groups"]) for r in issues):
                    batch.append(g)
                    break
            else:
                ready.append([g])
        batches.extend(ready)
        order.done(*(name for batch in ready for name in batch))
    return batches


def _axis_routes(bodies, start, end, group, gap, budget):
    axes = [i for i in range(3) if end[group][i] != start[group][i]]
    routes = []
    if len(axes) > 1:
        for sequence in permutations(axes):
            current = start
            points = []
            for i in sequence:
                point = list(current[group])
                point[i] = end[group][i]
                target = current | {group: tuple(point)}
                if _screen(bodies, current, target, gap, budget, probe=True):
                    break
                points.append(list(map(float, point)))
                current = target
            else:
                routes.append(dict(group=group, axes="".join("XYZ"[i] for i in sequence), end_mm=points))
    return routes


def _pose_builder(t, snapshot, occurrences, owners, *, shifted_drive=None):
    sources, components = {}, []
    for i, k in enumerate(sorted(owners), 1):
        file, config, matrix = occurrences[k]
        name = Path(file).name
        ref = dict(file=file, sha256=snapshot["native_sha256"][file], configuration=config)
        if sources.setdefault(name.casefold(), ref) != ref:
            raise ValueError("ambiguous trial filenames or configurations")
        angles = euler_xyz(matrix)
        check = rotate_xyz(*angles)
        if any(abs(matrix[a][b]-check[a][b]) > 1e-9 for a in range(3) for b in range(3)):
            raise ValueError("cannot reproduce the captured orientation for "+k)
        if shifted_drive is not None and name.casefold() == "contactdrive.sldprt":
            raise ValueError("reserve ContactDrive.SLDPRT for the independent drive copy")
        components.append((k, f"Member{i}", "ContactDrive.SLDPRT" if k == shifted_drive else name,
                           angles, [row[3] for row in matrix[:3]]))

    def pose(suffix, offsets, *, title=None):
        name = t.prefix+suffix
        parts = []
        for k, member, file, angles, base in components:
            xyz = [float(_mm(x)+y) for x, y in zip(base, offsets[owners[k]])]
            parts.append(dict(id=member, source="file:"+file,
                              place=dict(mode="fixed", offset=xyz, rotate=angles)))
        notes = ["仅复核单一姿态和实例位置。", "不含动作授权，禁止投产。"]
        if title:
            notes.insert(0, "局部复装，未还原装配级加工。")
        else:
            title = "运动包络疑点复核" if suffix == "Probe" else "分轴移载转折位复核"
        spec = AssemblySpec(name=name, part_no=name, title=title, components=parts)
        sheet = DrawingSpec(model=name, name=name+"_Assembly", sheet="A3", sections="none",
                            title_block=dict(Project=t.prefix, designer="AI", revision=t.revision),
                            notes=notes).for_ai()
        return dict(assembly=spec.model_dump(mode="json"), drawing=sheet.planning_payload())

    return pose, dict(sources=list(sources.values()), occurrences={member: k for k, member, *_ in components},
                      requires_native_recheck=True)


def _sweep_trial(t, snapshot, occurrences, owners, result, start, end):
    group = result["moving_group"]
    paths = {k for k, g in owners.items() if g == group}
    paths.update(b for _, b in result["candidate_pairs"])
    if len(paths) > 128:
        raise ValueError("split the moving group before generating a local trial with over 128 parts")
    pose, info = _pose_builder(t, snapshot, occurrences, {k: owners[k] for k in paths})
    targets = [("Start", "邻件净距起始位", 0., start), ("End", "邻件净距终位", 1., end)]
    tail = result["common_tail"]
    if tail and tail["from_progress"] > 0:
        offsets = start | {group: tuple(map(_mm, tail["moving_offset_mm"]))}
        targets.append(("Tail", "共同净距区间起点", tail["from_progress"], offsets))
    poses = {key: dict(pose(key, offsets, title=title), progress=u) for key, title, u, offsets in targets}
    return dict(info, poses=poses, production_release=False)


def _pair_trial(spec, snapshot, occurrences, owners, result):
    """Use the original assembly frame even when the two files belong to different subassemblies."""
    pose, info = _pose_builder(spec.pair_trial, snapshot, occurrences, {k: owners[k] for k in spec.paths})
    samples = result["samples"]
    worst = min(samples, key=lambda r: (not r["conflicts"], -(r["largest_body_overlap_mm3"] or 0.),
                                        r["distance_mm"] or 0.))
    targets = [("Sample", "两件移载采样复核", worst), ("End", "两件移载终点复核", samples[-1])]
    if result["separated_tail"]:
        targets.append(("Tail", "两件净距区间起点复核", result["separated_tail"]))
    poses = {}
    for key, title, row in targets:
        offsets = {owners[k]: tuple(map(_mm, v)) for k, v in zip(spec.paths, row["offsets_mm"], strict=True)}
        poses[key] = dict(pose(key, offsets, title=title), offsets_mm=row["offsets_mm"])
    return dict(info, poses=poses, production_release=False)


def _trial(q, snapshot, occurrences, owners, start, end, stage):
    """Materialize one conflict and optionally all bends of one selected detour."""
    t = q.trial
    if t.issue_index >= len(stage["issues"]):
        raise ValueError("choose an existing zero-based issue index for the trial")
    issue = stage["issues"][t.issue_index]
    if len(owners) > 128 or occurrences.keys() != owners.keys():
        raise ValueError("trial specifications require at most 128 direct part occurrences")
    pose, info = _pose_builder(t, snapshot, occurrences, owners)
    progress = dict(zip(issue["groups"], issue["witness_progress"]))
    default = next(iter(progress.values())) if len(set(progress.values())) == 1 else 0.
    offsets = {g: tuple(x+_mm(progress.get(g, default))*(y-x) for x, y in zip(start[g], end[g]))
               for g in start}
    poses = {"Probe": pose("Probe", offsets)}
    if t.route_axes:
        route = next((r for r in stage["axis_routes"] if r["axes"] == t.route_axes), None)
        if not route:
            raise ValueError("choose a screened axis route for this stage")
        for i, point in enumerate(route["end_mm"][:-1], 1):
            key = t.route_axes+"Bend"+str(i)
            poses[key] = pose(key, start | {route["group"]: tuple(map(_mm, point))})
    return dict(info, stage=t.stage, issue_index=t.issue_index, poses=poses)


def plan_translation_cycle(request, snapshot, load=None, *, imprint=None):
    q = TranslationCycle.model_validate(request)
    if imprint is not None and (not q.gripper_trial or q.gripper_trial.pose_at != "start"
                                or q.gripper_trial.stage != q.stages[0].name):
        raise ValueError("finger imprint requires gripper_trial at the first stage start")
    root, occurrences = installed_occurrences(q, snapshot)
    if snapshot.get("file", root) != root:
        raise ValueError("capture root differs from assembly")
    roles = {k: k for k in occurrences}
    scene = body_inventory(snapshot, occurrences, roles)
    boxes = scene[3]
    members = [k for group in q.groups.values() for k in group]
    if (len(members) != len(set(members)) or set(members) != boxes.keys()
            or len({s.name for s in q.stages}) != len(q.stages)):
        raise ValueError("partition all active parts exactly once and use unique stage names")
    owners = {k: name for name, group in q.groups.items() for k in group}
    body_groups = group_bodies(boxes, owners, q.split_parts, set(q.groups))
    start = dict.fromkeys(q.groups, _ZERO)
    budget = [2_000_000, 20_000]
    gap, stages = _mm(q.clearance_mm), {}
    trial = {}
    body_requests = {}
    if q.split_parts:
        if q.trial or (q.solids and set(q.solids.paths).intersection(q.split_parts)):
            raise ValueError("cannot place a split occurrence as a rigid part; use body_check")
        trial["split_parts"] = {k: spec.model_dump(mode="json") for k, spec in q.split_parts.items()}
    if q.body_check:
        selected = q.body_check.stages
        if len(selected) != len(set(selected)) or not set(selected) <= {s.name for s in q.stages}:
            raise ValueError("choose unique known stages for body checks")
    if q.solids and q.sweep:
        raise ValueError("choose either a selected pair or an automatic sweep")
    if any(x and x.stage not in {s.name for s in q.stages} for x in (q.solids, q.sweep)):
        raise ValueError("unknown STEP verification stage")
    initial = {}
    if q.gripper_trial:
        spec = q.gripper_trial
        exports = {(r.native_sha256, r.configuration): r.sha256 for r in spec.exports}
        for check in (q.body_check, q.solids, q.sweep):
            if check and any(exports.get((r.native_sha256, r.configuration), r.sha256) != r.sha256
                             for r in check.exports):
                raise ValueError("use the same STEP export for each gripper definition throughout the cycle")
        ends = {s.name: s.end_mm for s in q.stages}
        if any(end.keys() != start.keys() for end in ends.values()):
            raise ValueError("specify every group on every stage")
        result = assess_pose(spec, scene, owners, body_groups, ends, load, imprint=imprint)
        pose, info = _pose_builder(spec, snapshot, occurrences, {k: owners[k] for k in spec.paths},
                                   shifted_drive=spec.drive)
        if not result["pose_blockers"]:
            offsets = {g: tuple(map(_mm, xyz)) for g, xyz in result["offsets_mm"].items()}
            result.update(pose("Pose", offsets, title="双滑块分动姿态复核"))
        trial["gripper_trial"] = dict(result, **info)
        if result["seating"]["slider_offset_mm"]:
            initial[spec.drive] = result["initial_body_shifts_mm"]
    bodies = []
    for k in sorted(boxes):
        for i, box in enumerate(boxes[k]):
            offset = tuple(map(_mm, initial[k][i])) if k in initial else _ZERO
            bounds = tuple(_mm(x)+offset[j % 3] for j, x in enumerate(box))
            bodies.append((body_groups[k][i], k, i, bounds))
    for stage in q.stages:
        end = {k: tuple(map(_mm, xyz)) for k, xyz in stage.end_mm.items()}
        if end.keys() != start.keys() or end == start:
            raise ValueError("specify every group and at least one displacement per stage")
        moving = sorted(k for k in start if start[k] != end[k])
        if q.body_check and stage.name in q.body_check.stages:
            expanded = _screen(bodies, start, end, gap+_mm(q.body_check.distance_error_mm), budget)
            body_requests[stage.name] = start, end, expanded
        issues = _screen(bodies, start, end, gap, budget)
        routes = _axis_routes(bodies, start, end, moving[0], gap, budget) if issues and len(moving) == 1 else []
        stages[stage.name] = dict(moving=moving, issues=issues, axis_routes=routes,
                                  proposed_batches=_batches(moving, issues),
                                  synchronized_clear=not any(r["synchronized_interval"] for r in issues),
                                  independent_clear=not issues)
        if q.trial and q.trial.stage == stage.name:
            trial["trial"] = _trial(q, snapshot, occurrences, owners, start, end, stages[stage.name])
        if q.solids and q.solids.stage == stage.name:
            result = stages[stage.name]["solids"] = check_cycle_solids(
                q.solids, scene, owners, start, end, q.clearance_mm, load)
            if q.solids.pair_trial:
                result["pair_trial"] = _pair_trial(q.solids, snapshot, occurrences, owners, result)
        if q.sweep and q.sweep.stage == stage.name:
            if len(moving) != 1:
                raise ValueError("automatic sweep requires exactly one moving group on this stage")
            group = moving[0]
            expanded = _screen(bodies, start, end, gap+_mm(q.sweep.distance_error_mm), budget)
            if (any(k in q.split_parts for row in expanded for k in row["paths"]) or
                    (q.sweep.trial and any(group in s.body_groups for s in q.split_parts.values()))):
                raise ValueError("use body_check for split sweep participants")
            pairs = sorted({tuple(row["paths"] if row["groups"][0] == group else row["paths"][::-1])
                            for row in expanded})
            sweep = check_sweep(q.sweep, scene, owners, start, end, group, pairs, q.clearance_mm, load)
            if q.sweep.trial and sweep["pairs"]:
                sweep["trial"] = _sweep_trial(q.sweep.trial, snapshot, occurrences, owners, sweep, start, end)
                if q.sweep.sections:
                    from .gap_sheet import sweep_sheets
                    sweep["trial"]["section_sheets"] = sweep_sheets(q.sweep, sweep, q.clearance_mm)
            stages[stage.name]["sweep"] = sweep
        start = end
    if q.trial and not trial:
        raise ValueError("unknown trial stage")
    if q.body_check:
        trial["body_check"] = check_bodies(q.body_check, scene, body_requests, q.clearance_mm, load,
                                           body_groups, initial)
    return dict(basis=q.basis, structure_sha256=q.structure_sha256, assembly_sha256=q.assembly_sha256,
                configuration=q.configuration, parts=len(boxes), bodies=len(bodies), stages=stages,
                clearance_mm=q.clearance_mm, method="independent_progress_aabb", status="review_required",
                static_pairs_checked=False, production_release=False, motion_authorized=False, **trial)
