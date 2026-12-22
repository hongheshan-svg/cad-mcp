"""Finite synchronous line replay with a cyclic bank and delayed result routing."""
from collections import Counter
from typing import Literal

from pydantic import Field, StrictInt

from .drawing_delivery import Label
from .ir.common import Strict


class BankTrace(Strict):
    slots: list[Label | None] = Field(min_length=2, max_length=512,
                                      description="从空线开始逐拍投件，场景名表示预期结果，null 留空拍，末拍投件")
    basis: Label = Field(description="结果延迟、互锁提前量、空拍轮访及独立缓存依据")
    result_delay_ms: StrictInt = Field(ge=0, le=10**9)
    guard_ms: StrictInt = Field(ge=0, le=10**9)
    deadline: Literal["unload", "branch"] = Field(
        description="卸件前锁存，或有独立逐件结果缓存时在首个分支站开拍前锁存")


def _branch(stations, routes, bank):
    """Require a common prefix and explicit causality, including across bypasses."""
    positions = {a: s["index"] for s in stations for a in s["anchors"]}
    origin = positions[bank]
    graphs, downstream = [], []
    for route in routes:
        ids = {s.id: s.anchor for s in route.steps}
        graph = {s.anchor: tuple(sorted(ids[p] for p in s.after)) for s in route.steps}
        graphs.append(graph)
        reached = {bank}
        while True:
            more = {a for a, deps in graph.items() if reached.intersection(deps)} - reached
            if not more:
                break
            reached.update(more)
        downstream.append(reached)
    changed = [a for a in positions if len({g.get(a) for g in graphs}) > 1]
    if not changed or len({tuple(sorted(g.items())) for g in graphs}) != len(graphs):
        raise ValueError("result routes must have distinct process graphs")
    if any(positions[a] <= origin or any(a in g and a not in reach
                                         for g, reach in zip(graphs, downstream, strict=True)) for a in changed):
        raise ValueError("each branch difference must follow and depend on the bank")
    # Also account for differing serial order of otherwise identical jobs.
    for station in stations:
        jobs = [tuple(j["anchors"]) for j in station["jobs"]]
        if len(set(jobs)) > 1 and station["index"] <= origin:
            raise ValueError("different work before result is available")
    branch = min(positions[a] for a in changed)
    for station in stations[origin:branch-1]:
        if len({tuple(j["anchors"]) for j in station["jobs"]}) > 1:
            raise ValueError("different work before the first branch")
    return origin, branch, sorted(changed)


def result_budget(trace, n, pitch, occupied, distance, timing_floor):
    lag = 0 if trace.deadline == "unload" else distance
    due = occupied + trace.result_delay_ms + trace.guard_ms
    minimum = max((occupied+pitch-1)//pitch, (due+pitch-1)//pitch-lag)
    required = max(timing_floor, (occupied+n-1)//n, (due+n+lag-1)//(n+lag))
    return dict(minimum_pitch_ms=required, within_budget=required <= pitch,
                minimum_active_at_pitch=minimum if timing_floor <= pitch else None,
                maximum_delay_ms=(n+lag)*pitch-occupied-trace.guard_ms,
                result_margin_ms=(n+lag)*pitch-due)


def _replay(trace, n, pitch, origin, branch, total, occupied, timing_floor):
    # Beat and slot numbers are one-based. Time is measured from beat 1 start.
    # Module 1 is visited at the first nominal arrival, including a blank.
    lag = 0 if trace.deadline == "unload" else branch-origin
    events, rows, exchanges = [], [], []
    nests = [None]*n
    exits = Counter()
    first = {}
    for j in range(len(trace.slots)+n):
        k = j % n
        beat = j + origin
        old = nests[k]
        new = j+1 if j < len(trace.slots) and trace.slots[j] is not None else None
        nests[k] = new
        events.append(dict(beat=beat, module=k+1, unload_slot=old, load_slot=new))
        if new is not None:
            first[new] = beat
        if old is None:
            continue
        if new is not None and trace.slots[old-1] != trace.slots[new-1]:
            exchanges.append(dict(beat=beat, module=k+1, outgoing=old, incoming=new))
        loaded = first[old]
        scenario = trace.slots[old-1]
        ready = (loaded-1)*pitch + occupied + trace.result_delay_ms
        deadline = (beat+lag-1)*pitch - trace.guard_ms
        exit_beat = beat+total-origin
        exits[scenario] += 1
        rows.append(dict(slot=old, scenario=scenario, module=k+1, load_beat=loaded, unload_beat=beat,
                         branch_beat=beat+branch-origin, exit_beat=exit_beat, result_ready_ms=ready,
                         latch_by_ms=deadline, slack_ms=deadline-ready))
    if [r["slot"] for r in rows] != list(first) or any(nests):
        raise RuntimeError("lost or reordered workpiece during cyclic exchange")
    last = rows[-1]["exit_beat"]
    wip, tracking = Counter(), Counter()
    for r in rows:
        wip[r["slot"]] += 1
        wip[r["exit_beat"]+1] -= 1
        # In branch mode a separate record follows the outgoing piece until
        # branch start, even if its nest is immediately loaded again.
        if lag:
            tracking[r["unload_beat"]] += 1
            tracking[r["branch_beat"]] -= 1
    peak = level = 0
    for t in sorted(wip):
        level += wip[t]
        peak = max(peak, level)
    records = current = 0
    for t in sorted(tracking):
        current += tracking[t]
        records = max(records, current)
    budget = result_budget(trace, n, pitch, occupied, branch-origin, timing_floor)
    if any(r["slack_ms"] != budget["result_margin_ms"] for r in rows):
        raise RuntimeError("cyclic timing disagrees with slot replay")
    return dict(active=n, events=events, pieces=rows, output_counts=dict(exits), empty_after_drain=True,
                first_exit_beat=rows[0]["exit_beat"], last_exit_beat=last, elapsed_ms=last*pitch,
                drain_beats=last-len(trace.slots), peak_in_line=peak,
                different_outcome_exchanges=exchanges, peak_post_unload_records=records,
                peak_in_modules=max(sum(e["load_slot"] is not None for e in events[i:i+n])
                                    for i in range(len(trace.slots))),
                **budget,
                late_slots=[r["slot"] for r in rows if r["slack_ms"] < 0])


def trace_bank(spec, routes, allocation):
    trace = spec.trace
    if trace.slots[-1] is None or {x for x in trace.slots if x is not None} != {r.name for r in routes}:
        raise ValueError("trace slots must cover all routes by name and end with a workpiece")
    stations = allocation["stations"]
    origin, branch, changed = _branch(stations, routes, spec.bank.operation_anchor)
    pitch = allocation["pitch_limit_ms"]
    occupied = allocation["bank"]["process_complete_ms"]
    n = spec.bank.active
    floor = max(s["peak_ms"] for s in stations)+spec.reserve_ms

    def replay(active):
        return _replay(trace, active, pitch, origin, branch, len(stations), occupied, floor)

    selected = replay(n)
    minimum = selected["minimum_active_at_pitch"]
    alternative = replay(minimum) if n < minimum <= 128 else None
    declared = allocation["bank"]["declared_count"]
    return dict(status="hold", bank_station=origin, branch_station=branch, differing_anchors=changed,
                branch_jobs={j["scenario"]: j["anchors"] for j in stations[branch-1]["jobs"]},
                branch_bypass=stations[branch-1]["bypass"], selected=selected,
                minimum_active_at_pitch=minimum, alternative=alternative,
                alternative_matches_declared=(minimum == declared if alternative and declared is not None else None),
                maximum_delay_ms=selected["maximum_delay_ms"],
                issues=[] if selected["within_budget"] else ["result_deadline_missed"],
                identity_tracking_verified=False, motion_authorized=False, production_release=False)
