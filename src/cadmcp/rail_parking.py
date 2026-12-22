"""Conservative axial projection for one translating carriage and a fixed row of taps."""
from fractions import Fraction
from typing import Annotated

from pydantic import Field

from .ir.common import Strict
from .slot_layout import Allowance, Length
from .socket_sweep import SocketSweep, _profile, plan_socket_sweep


def _mm(x):
    return Fraction(str(x))


class RailMovement(Strict):
    recheck_order: list[Annotated[int, Field(strict=True, ge=0)]] | None = Field(
        None, min_length=1, max_length=256, description="试算复紧顺序，逐一列出所有 sites 下标，从零起")
    basis: str = Field(pattern=r"\S", max_length=1024)
    intrusion_mm: Allowance = Field(description="滑块及端罩在螺钉通道内低于轨顶的最大值，含偏差")
    clearance_mm: Allowance = Field(description="头顶与滑块之间额外要求的净距")
    temporary_lift_mm: Allowance = Field(description="换位前已装各螺钉头部未落座高度上界")
    temporary_overlap_mm: Length = Field(description="换位前要求的最小完整牙几何交集")


class RailParking(Strict):
    movement: RailMovement | None = None
    basis: str = Field(pattern=r"\S", max_length=1024)
    position_error_mm: Allowance = Field(description="相对板孔的滑块停位和外廓综合误差")
    gap_mm: Allowance = Field(description="工具扫掠外另留的滑块轴向净距")


def _stops(blocks, low, high):
    # Each closed interval forbids a single site. Its complement, when
    # nonempty, contains at least one endpoint of the permitted travel.
    def margin(i, x):
        a, b = blocks[i]
        return max(a-x, x-b)

    impossible = [i for i, (a, b) in enumerate(blocks) if a <= low and b >= high]
    if impossible:
        return [], impossible
    cursor = low
    candidates = []
    for a, b in sorted(blocks):
        if b < low or a > high:
            continue
        if a > cursor:
            candidates.append((cursor+a)/2)
        cursor = max(cursor, b)
    if cursor < high:
        candidates.append((cursor+high)/2)
    candidates.extend([low, high])
    sites = range(len(blocks))
    best = max(candidates, key=lambda x: min(margin(i, x) for i in sites))
    if all(margin(i, best) > 0 for i in sites):
        groups = [(best, list(sites))]
    else:
        # Prefer the widest initial locating span, then the most accessible
        # sites. This says nothing about preload or restraint during motion.
        def coverage(x):
            accessible = [blocks[i][0] for i in sites if margin(i, x) > 0]
            return max(accessible)-min(accessible), len(accessible)

        start, finish = sorted((low, high), key=coverage, reverse=True)
        groups = [(start, [i for i in sites if margin(i, start) > 0]),
                  (finish, [i for i in sites if margin(i, start) <= 0])]
    stages = []
    for point, indices in groups:
        # Recheck the actual serialized stop, including tangency.
        x = _mm(float(point))
        reserve = min(margin(i, x) for i in indices)
        if reserve <= 0 or not low <= x <= high:
            return [], []
        stages.append(dict(offset_mm=float(x), site_indices=indices, reserve_mm=float(reserve)))
    return stages, []


def _recheck(stages, blocks, order):
    """Minimize switches, then maximize the smallest reserve for the supplied order."""
    stops = [_mm(s["offset_mm"]) for s in stages]
    # For each final stop only the best prefix can improve a continuation.
    states = {stops[-1]: (0, None, ())}
    for i in order:
        a, b = blocks[i]
        options = {}
        for x in stops:
            gap = max(a-x, x-b)
            if gap > 0:
                options[x] = min(
                    (moves + (x != prev), -gap if neg is None else max(neg, -gap), path+(x,))
                    for prev, (moves, neg, path) in states.items())
        states = options
    _, _, path = min(states.values())
    groups = []
    for i, current in zip(order, path, strict=True):
        a, b = blocks[i]
        reserve = float(max(a-current, current-b))
        if not groups or groups[-1]["offset_mm"] != float(current):
            groups.append(dict(offset_mm=float(current), site_indices=[], reserve_mm=reserve))
        group = groups[-1]
        group["site_indices"].append(i)
        group["reserve_mm"] = min(group["reserve_mm"], reserve)
    return groups


def _movement(mount, report, sequence, blocks, sweep_radius):
    """Intersect every installed head with continuous carriage travel in support X."""
    parking = mount.parking
    motion = parking.movement
    trial = report["trial"]
    check = report["rail_catalog"]["mount"]
    first, last = map(_mm, trial["transfer"]["traverse"]["drive"]["carriage_mm"])
    middle = sum(map(_mm, trial["support_mm"]))/2
    screw = check["screws"]["options"][check["screws"]["selected"]]
    radius = _mm(mount.tooling.head_diameter_max_mm)/2 + _mm(mount.tooling.offset_max_mm)
    pad = radius + _mm(parking.position_error_mm)
    cover = _mm(screw["head_cover_mm"])
    vertical = cover - _mm(motion.intrusion_mm) - _mm(motion.clearance_mm)
    overlap = _mm(screw["overlap_min_mm"])
    required = _mm(motion.temporary_overlap_mm)

    def travel(kind, ends, indices, lift, seated=()):
        low, high = sorted(map(_mm, ends))
        hits = []
        for i in indices:
            x = middle - _mm(check["sites"][i]["entry_mm"][0])
            a, b = max(low, x-last-pad), min(high, x-first+pad)
            if a <= b:
                hits.append(dict(site_index=i, offsets_mm=[float(a), float(b)]))
        failures = []
        # Translating a thread interval by L loses at most L of intersection.
        shared = max(0, overlap-lift)
        if kind in ("reposition", "return") and shared < required:
            failures.append("temporary_overlap")
        crossing_lift = lift if any(h["site_index"] not in seated for h in hits) else 0
        if hits and vertical <= crossing_lift:
            failures.append("head_clearance")
        return dict(kind=kind, offsets_mm=list(ends), installed_indices=list(indices), crossings=hits,
                    overlap_lower_mm=float(shared), lift_mm=float(lift),
                    vertical_reserve_mm=float(vertical-crossing_lift) if hits else None, failures=failures)

    stages = sequence["stages"]
    rows = []
    if len(stages) == 2:
        rows.append(travel("reposition", [s["offset_mm"] for s in stages], stages[0]["site_indices"],
                           _mm(motion.temporary_lift_mm)))
    extra_issues = []
    if motion.recheck_order is not None:
        order = motion.recheck_order
        sequence["recheck"] = groups = _recheck(stages, blocks, order)
        lift = _mm(motion.temporary_lift_mm)
        if lift > _mm(mount.tooling.follow_mm):
            extra_issues.append("recheck_lift_outside_sweep")
        if overlap-lift < required:
            extra_issues.append("recheck_temporary_overlap")
        # Conservative full-height projection against every other installed head.
        xs = sorted(_mm(s["entry_mm"][0]) for s in check["sites"])
        if any(b-a <= radius+sweep_radius for a, b in zip(xs, xs[1:])):
            extra_issues.append("recheck_neighbor_head")
        current = stages[-1]["offset_mm"]
        seated = set()
        for group in groups:
            stop = group["offset_mm"]
            if current != stop:
                row = travel("return", [current, stop], range(len(order)), lift, seated)
                row["seated_indices"] = sorted(seated)
                rows.append(row)
            current = stop
            seated.update(group["site_indices"])
    for kind, ends in (("working", report["target_offsets_mm"]),
                       ("unrestrained", trial["unrestrained_offsets_mm"])):
        rows.append(travel(kind, ends, range(len(check["sites"])), 0))
    return dict(status="hold", production_release=False, basis=motion.basis, paths=rows,
                head_radius_bound_mm=float(radius), lift_below_mm=float(vertical),
                lift_for_overlap_max_mm=float(overlap-required) if len(stages) == 2 else None,
                issues=[row["kind"]+"_"+failure for row in rows for failure in row["failures"]] + extra_issues,
                assumptions=["driver_removed", "uninstalled_sites_empty", "all_heads_seated_in_service"],
                pending=["end_covers_and_profile", "temporary_restraint", "native_motion"])


def plan_parking(mount, report):
    spec = mount.parking
    trial = report["trial"]
    low, high = map(_mm, report["target_offsets_mm"])
    first, last = map(_mm, trial["transfer"]["traverse"]["drive"]["carriage_mm"])
    middle = sum(map(_mm, trial["support_mm"]))/2
    error = _mm(spec.position_error_mm)
    low, high = low+error, high-error
    result = dict(status="hold", production_release=False, projection="full_axial",
                  offset_range_mm=None, drivers=[], sequence=None,
                  pending=["temporary_location", "motion_between_stops", "torque_order", "native_assembly"])
    if error < _mm(report["request"]["budget"]["guide_error_mm"]):
        raise ValueError("parking position error must cover the guide error")
    if low > high:
        result["reason"] = "position_error_exhausts_travel"
        return result
    result["offset_range_mm"] = [float(low), float(high)]
    check = report["rail_catalog"]["mount"]
    if spec.movement and spec.movement.recheck_order is not None:
        if sorted(spec.movement.recheck_order) != list(range(len(check["sites"]))):
            raise ValueError("recheck order must include every rail site exactly once")
    tools = check["tooling"]
    if tools is None:
        result["reason"] = ("preload_" + check["screws"]["preload"]["status"]
                            if check["screws"].get("geometry_selected") is not None else "no_screw")
        return result
    choices = []
    for driver, row in zip(mount.tooling.drivers, tools["drivers"], strict=True):
        if not row["installed"]["feasible"]:
            continue
        sweep = SocketSweep(sites=check["sites"], access=tools["request"], driver_code=driver.code,
                            prefix=mount.screws.prefix, head_height_mm=mount.screws.head_height_mm,
                            face_error_mm=mount.screws.recess_allowance_mm, offset_mm=mount.tooling.offset_max_mm)
        if plan_socket_sweep(sweep)["status"] != "review_only":
            continue
        radius = max(_mm(d) for _, d in _profile(sweep, driver))/2
        pad = radius + error + _mm(spec.gap_mm)
        # Support X points toward the low end. A positive stroke reduces local X.
        holes = [middle-_mm(s.entry_mm[0]) for s in sweep.sites]
        blocks = [(x-last-pad, x-first+pad) for x in holes]
        stages, impossible = _stops(blocks, low, high)
        result["drivers"].append(dict(driver=driver.code, sweep_radius_mm=float(radius),
                                      excluded_mm=[[float(a), float(b)] for a, b in blocks],
                                      unreachable_indices=impossible, stages=stages))
        if stages:
            choices.append((driver.cost, len(stages), driver.code, stages, blocks, radius))
    for _, _, code, stages, blocks, radius in sorted(choices):
        sequence = dict(screw=check["candidate_pair"]["screw"], driver=code, stages=stages)
        if spec.movement:
            movement = _movement(mount, report, sequence, blocks, radius)
            result.setdefault("movement", movement)
            if movement["issues"]:
                next(d for d in result["drivers"] if d["driver"] == code)["issues"] = movement["issues"]
                continue
            result["movement"] = movement
        if mount.preload:
            sequence["process_index"] = check["screws"]["process_index"]
        result["sequence"] = sequence
        return result
    result["reason"] = "rail_movement_conflict" if choices else "no_common_driver_sequence"
    return result
