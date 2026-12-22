"""Rebase a profiled gripper cycle onto a stationary receiver in the captured assembly."""
from itertools import combinations
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .guided_axis import HandoffVariant, plan_guided_axis, plan_guided_handoff
from .handoff_tools import HandoffTools, screen_handoff_tools
from .ir.assembly_resolve import translate
from .ir.common import Strict
from .learn.body_motion import _match
from .learn.contact_sweep import PrismMismatch, box_separation, contact_sweep, swept_bounds
from .learn.layout_neighbors import PairChecks
from .learn.step_pair import _bounds, _mounted
from .rod_coupling import RodSeat, RodStudy, study_coupling
from .slot_layout import Position


class FixedHandoff(Strict):
    basis: Label
    guide: HandoffVariant
    shift_mm: Position = Field(description="相对存档位的接料调位量，取料头、产品和承托一起调位")
    surroundings: dict[Label, list[Literal["frame", "head", "rod"]]] = Field(
        max_length=256, description="除气爪、双指与产品外每个实例按快照实体顺序指定固定、随头移动或从缩回位接合的活塞杆")
    exports: list[RouteExport] = Field(default_factory=list, max_length=64,
                                     description="可选的周边零件 STEP，用于复核包络疑点，按原生摘要和构型匹配")
    coupling: RodSeat | None = Field(default=None, description="按原缸伸入量核锁母与接头。试中点时改用新杆位复算扫掠")
    tool_access: HandoffTools | None = Field(default=None, description="在所选杆位试算双检具进退、反扭和松退空间")

    @model_validator(mode="after")
    def require_seat(self):
        if self.tool_access and not self.coupling:
            raise ValueError("tool access requires a measured coupling")
        return self


ZERO = (0., 0., 0.)


def _sub(a, b):
    return tuple(x-y for x, y in zip(a, b))


def _add(a, b):
    return tuple(x+y for x, y in zip(a, b))


def _path(cfg, spec, owners, stages, rows, signs):
    axis = cfg.guide.drive
    index = "XYZ".index(axis.axis)
    envelope = [0.]
    positions = {}
    for name, stage in stages.items():
        part = stage[owners[spec.product]]
        if any(stage[owners[spec.drive]]) or any(x for i, x in enumerate(part) if i != index):
            raise ValueError("start with a stationary drive and product travel along the specified guide")
        head = _sub(ZERO, part)
        envelope.append(head[index])
        fingers = [_add(head, row["ends"][name]["finger_from_imprint_mm"]) for row in rows]
        sliders = [fingers[0] if signs.get(i) == -1 else fingers[1] if signs.get(i) == 1 else head
                   for i in range(3)]
        positions[name] = [ZERO, *fingers, *sliders, ZERO]
    if axis.required_offsets_mm != [min(envelope), max(envelope)]:
        raise ValueError("guide travel must equal the entire relative head travel including pickup")
    setup = tuple(cfg.shift_mm if i == index else 0. for i in range(3))
    return setup, positions


def _outside(cfg, spec, owners, obstacles, setup, adjustment=None):
    axis = cfg.guide.drive
    extension = plan_guided_axis(axis)["reference_extension_mm"]
    rod = tuple((1 if axis.extends_toward == "+" else -1)*extension if c == axis.axis else 0.
                for c in "XYZ")
    required = {(k, i): (box, group) for k, i, box, group in obstacles if k not in spec.paths}
    assigned = {(k, i): role for k, roles in cfg.surroundings.items() for i, role in enumerate(roles)}
    if any(not roles for roles in cfg.surroundings.values()) or required.keys() != assigned.keys():
        raise ValueError("classify every surrounding body exactly once in snapshot order")
    result = []
    for (k, i), (box, group) in sorted(required.items()):
        if group != owners[spec.drive]:
            raise ValueError("surroundings must start in the stationary drive group")
        role = assigned[k, i]
        # Work in the shifted pickup frame. The original frame now lies at -setup.
        origin = {"frame": _sub(ZERO, setup), "head": ZERO, "rod": rod}[role]
        if adjustment and (k, i) == adjustment[:2]:
            origin = _add(origin, adjustment[2])
        result.append((dict(path=k, body_index=i, role=role, pickup_frame_offset_mm=origin),
                       (_add(box[:3], origin), _add(box[3:], origin))))
    return result


def _coupling(cfg, scene, load):
    c = cfg.coupling
    if cfg.surroundings.get(c.joint_path) != ["head"] or c.cylinder_path not in cfg.surroundings:
        raise ValueError("require a head-mounted joint and classified cylinder")
    if any("rod" in roles for k, roles in cfg.surroundings.items() if k != c.cylinder_path):
        raise ValueError("use one rod drive for a coupling study")
    refs = PairChecks(cfg.exports, load).refs
    try:
        cylinder, joint = [refs[scene[0][k][:2]] for k in (c.cylinder_path, c.joint_path)]
    except KeyError as exc:
        raise ValueError("supply matching cylinder and coupling exports") from exc
    request = RodStudy(**c.model_dump(), cylinder=cylinder, joint=joint, guide=cfg.guide,
                       shift_mm=cfg.shift_mm, body_roles=cfg.surroundings[c.cylinder_path])
    report = study_coupling(request, scene, load)
    adjustment = None
    if trial := report["midpoint"]:
        axis = cfg.guide.drive
        amount = trial["rod_change_along_extension_mm"] * (1 if axis.extends_toward == "+" else -1)
        adjustment = (c.cylinder_path, report["binding"]["rod_body_index"],
                      tuple(amount if key == axis.axis else 0. for key in "XYZ"))
    return report, adjustment


def _nearby(bounds, outside, start, end, gap, housing):
    # Each pair is compared in its own relative frame. Head and rod move
    # rigidly together after setup. Never reuse the moving-rest screen.
    frames = [ZERO if r["role"] == "frame" else start[housing] for r, _ in outside]
    final = [ZERO if r["role"] == "frame" else end[housing] for r, _ in outside]
    boxes = [*bounds, *(b for _, b in outside)]
    poses, targets = start + frames, end + final
    candidates, minimum, count = [], None, 0
    for j in range(len(bounds), len(boxes)):
        for i in range(j):
            if i >= len(bounds) and outside[i-len(bounds)][0]["role"] == outside[j-len(bounds)][0]["role"]:
                continue
            count += 1
            begin = _sub(poses[i], poses[j])
            delta = _sub(_sub(targets[i], targets[j]), begin)
            moving = tuple(_add(row, begin) for row in boxes[i])
            lower = box_separation(swept_bounds(moving, delta), boxes[j])
            row = dict(indices=[i, j], box_lower_mm=lower)
            if i < len(bounds) and (minimum is None or lower < minimum["box_lower_mm"]):
                minimum = row
            if lower <= gap + 1e-7:
                candidates.append(row)
                if len(candidates) > 2048:
                    raise ValueError("split dense receiver studies into smaller assemblies")
    return dict(pairs_screened=count, closest_to_local_box=minimum, candidates=candidates), poses, targets


def _placed(cfg, outside, scene, load):
    if not cfg.exports:
        return [None]*len(outside)
    checks = PairChecks(cfg.exports, load)
    if not checks.refs.keys() <= {scene[0][k][:2] for k in cfg.surroundings}:
        raise ValueError("surrounding export must match a captured definition and configuration")
    placed, solids = {}, []
    for member, _ in outside:
        k, i = member["path"], member["body_index"]
        key = scene[0][k][:2]
        if key not in checks.refs:
            solids.append(None)
            continue
        if k not in placed:
            raw = checks.placed(scene, k)
            placed[k] = raw, _match(raw, scene[3][k])
        raw, indices = placed[k]
        member.update(step_body_id=indices[i]+1, step_sha256=checks.refs[key].sha256)
        solids.append(_mounted(raw[indices[i]], translate(*member["pickup_frame_offset_mm"])[:3], copy=False))
    return solids


def _pair(solids, start, end, i, j, cache):
    # Prefer the moving member's faces, especially when leaving contact.
    if start[i] == end[i] and start[j] != end[j]:
        i, j = j, i
    begin = _sub(start[i], start[j])
    delta = _sub(_sub(end[i], end[j]), begin)
    key = i, j, begin, delta
    if key not in cache:
        if solids[i] is None or solids[j] is None:
            return dict(indices=[i, j], status="needs_exports")
        if len(cache) >= 256:
            return dict(indices=[i, j], status="unresolved", reason="pair_limit")
        try:
            moving = _mounted(solids[i], translate(*begin)[:3], copy=False)
            try:
                row = contact_sweep(moving, solids[j], delta)
            except PrismMismatch as exc:
                # Only a failed auxiliary prism can trigger a frame change.
                # Do not discard an observed clash or a conflicting boolean.
                reverse = tuple(-v for v in delta)
                row = contact_sweep(solids[j], moving, reverse)
                row.update(reverse_frame=True, first_attempt=str(exc))
                cache[key] = dict(indices=[j, i], **row)
                return cache[key]
        except (RuntimeError, ValueError) as exc:
            row = dict(status="unresolved", reason=str(exc))
        cache[key] = dict(indices=[i, j], **row)
    return cache[key]


def check_fixed_handoff(cfg, spec, owners, stages, candidate, signs, parts, obstacles, gap, scene, load):
    setup, path = _path(cfg, spec, owners, stages, candidate["fingers"], signs)
    guide = plan_guided_handoff(dict(basis=cfg.basis, allowed_shift_mm=[cfg.shift_mm]*2,
                                     variants={"station": cfg.guide}))
    coupling, adjustment = _coupling(cfg, scene, load) if cfg.coupling else (None, None)
    outside = _outside(cfg, spec, owners, obstacles, setup, adjustment)
    if len(outside) > 256:
        raise ValueError("limit fixed handoff studies to 256 surrounding bodies")
    housing, = [i+3 for i in range(3) if i not in signs]
    result = dict(status="hold", production_release=False, motion_authorized=False,
                  timing="synchronized_linear_per_stage", clearance_verified=False,
                  local_members=[spec.product, *(row["path"] for row in candidate["fingers"]),
                                 *(f"{spec.drive}#STEP{i+1}" for i in range(3)), "receiver"],
                  surroundings=[r for r, _ in outside], pickup_shift_mm=setup, guide=guide,
                  surrounding_clearance_mm=gap, stages={}, issues=[])
    if guide["nearest_shift_mm"] is None:
        result["issues"].append("outside_guide_window")
        return result
    if coupling:
        result["coupling"] = coupling
        result["setting"] = "midpoint" if adjustment else "original"
        if cfg.coupling.try_midpoint and not adjustment:
            result["issues"].append("no_verified_midpoint")
            return result
        if adjustment:
            result["guide"] = coupling["midpoint"]["guide"]
    start = [ZERO]*len(parts)
    bounds = [_bounds(s) for s in parts]
    solids = parts + _placed(cfg, outside, scene, load)
    cache = {}
    issues = {"coupling_threads_unverified"} if coupling else set()
    if cfg.tool_access:
        access = screen_handoff_tools(cfg, coupling, solids, outside, path, housing, setup)
        result["tool_access"] = access
        issues.update(access["issues"])
    for name, end in path.items():
        nearby, poses, targets = _nearby(bounds, outside, start, end, gap, housing)
        checks = [_pair(solids, poses, targets, i, j, cache) for i, j in combinations(range(len(parts)), 2)]
        for row in nearby["candidates"]:
            pair = _pair(solids, poses, targets, *row["indices"], cache)
            row["solid_check"] = pair
            if pair["status"] in ("overlap", "unresolved", "needs_exports"):
                issues.add("surrounding_" + pair["status"])
        if nearby["candidates"]:
            issues.add("surrounding_pairs_require_review")
        for pair in checks:
            if pair["status"] in ("overlap", "unresolved"):
                issues.add("local_" + pair["status"])
        result["stages"][name] = dict(local_pairs=checks, start_mm=start, end_mm=end, **nearby)
        start = end
    return dict(result, issues=sorted(issues), status="hold" if issues else "review_only")
