"""Exact serial work budgets for synchronized stations on alternative product routes."""
from graphlib import TopologicalSorter
from itertools import product
from math import prod

from pydantic import Field, StrictInt

from .bank_trace import BankTrace, result_budget, trace_bank
from .drawing_delivery import Label
from .handling_case import HandlingCase
from .ir.common import Strict
from .station import StationBrief, StationProposal, _digest, plan_station
from .timed_cylinder import TimedCylinder, screen_station_axes


class OperationBudget(Strict):
    anchor: Label
    duration_ms: StrictInt = Field(gt=0, le=10**9)
    basis: Label
    resources: list[Label] = Field(max_length=16, description="独占实物编号，同一资源的动作必须同站")


class SeparateOperations(Strict):
    first: Label
    second: Label
    basis: Label


class IndependentBank(Strict):
    operation_anchor: Label
    module_name: Label
    count_anchor: Label | None = None
    active: StrictInt = Field(ge=1, le=128)
    basis: Label = Field(description="独立并行、满载逐拍交换、移位时自主处理不中断、出件追踪和缓冲依据")
    cases: list[HandlingCase] = Field(min_length=1, max_length=32)


class StationAllocation(Strict):
    cycle_anchor: Label
    basis: Label = Field(description="说明互斥路径、单件逐拍移位、站内串行、预留时间和资源边界")
    reserve_ms: StrictInt = Field(ge=0, le=10**9, description="每拍移位、稳定、互锁等总预留")
    operations: list[OperationBudget] = Field(max_length=128)
    separate: list[SeparateOperations] = Field(default_factory=list, max_length=256)
    bank: IndependentBank | None = None
    trace: BankTrace | None = None
    actuators: list[TimedCylinder] = Field(default_factory=list, max_length=16)


def _boundaries(keys, bits, routes, budgets):
    # A cut after an operation must also include all of its predecessors
    # and every user of the same physical asset, including on other routes.
    required = bits.copy()
    first_use = {}
    for key in keys:
        for name in budgets[key].resources:
            other = first_use.setdefault(name, key)
            required[key] |= bits[other]
            required[other] |= bits[key]
    for route in routes:
        ids = {s.id: s.anchor for s in route.steps}
        for s in route.steps:
            for parent in s.after:
                required[s.anchor] |= bits[ids[parent]]
    for k in keys:
        for other in keys:
            if required[other] & bits[k]:
                required[other] |= required[k]
    # All unions of principal downsets. Bound the quadratic transition table
    # before any station is emitted, including for very wide independent DAGs.
    states = {0}
    for mask in sorted(set(required.values())):
        states.update([s | mask for s in states])
        if len(states) > 1024:
            return None
    return sorted(states)


def _partition(states, forbidden, times, capacity):
    # Optimize station count, then worst single-station time. A shared cut
    # partitions every route, including a route which skips an entire station.
    totals = {mask: tuple(sum(t for bit, t in route if mask & bit) for route in times) for mask in states}
    best = {0: (0, 0)}
    parent = {}
    for end in states[1:]:
        for start in list(best):
            if start & end != start:
                continue
            span = end ^ start
            if any(pair & span == pair for pair in forbidden):
                continue
            peak = max(b-a for a, b in zip(totals[start], totals[end]))
            if peak > capacity:
                continue
            count, previous = best[start]
            score = (count+1, max(peak, previous))
            if end not in best or score < best[end]:
                best[end] = score
                parent[end] = start
    current = states[-1]
    groups = []
    while current in parent:
        groups.append(current ^ parent[current])
        current = parent[current]
    return groups[::-1]


def _job(index, order, scenario, budgets, allocation, source, available, request_hash):
    base = scenario["brief"]
    actions = {a["source"].split("#", 1)[1]: a for a in base["actions"]}
    local, plans = [], []
    for anchor in order:
        action, budget = actions[anchor], budgets[anchor]
        if allocation.bank and anchor == allocation.bank.operation_anchor:
            action = dict(action, objective=f"满载轮访卸件、装件并返回（跨拍独立处理） / {action['objective']}")
        local.append(dict(action, after=[local[-1]["id"]] if local else [], resources=budget.resources))
        plans.append(dict(action=action["id"], duration_s=budget.duration_ms/1000, timing_source=budget.basis))
    assets = sorted({r for a in local for r in a["resources"]})
    components = [dict(occurrence=r, role="unresolved", model=f"待选型 / {r}", configuration="待确认",
                       basis=allocation.basis) for r in assets]
    brief = StationBrief.model_validate(dict(
        base, station=f"{base['station']} / {index}", cycle_limit_s=available/1000,
        scope_source=f"{base['scope_source']} allocation_request={request_hash}",
        cycle_source=f"{source} reserve_ms={allocation.reserve_ms} {allocation.basis}",
        components=base["components"]+components, actions=local,
        unresolved=base["unresolved"]+["试排串行顺序，复查跨站交接、旁路、互锁、混流节拍与空间隔离"]))
    proposal = StationProposal(plans=plans)
    return dict(scenario=scenario["name"], anchors=order, brief=brief.model_dump(), proposal=proposal.model_dump(),
                review=plan_station(brief, proposal))


def _bank_capacity(spec, paragraphs, routes):
    # Use the same independent-nest timing model as cad_plan_process_line.
    from .line_plan import CyclicService, _capacity, _handoffs

    bank = spec.bank
    service = CyclicService(**bank.model_dump(exclude={"active"}), cycle_anchor=spec.cycle_anchor,
                            trial_counts=[bank.active])
    tasks, _ = _handoffs(routes, paragraphs)
    if set(tasks.get(bank.operation_anchor, {}).get("routes", [])) != {r.name for r in routes}:
        raise ValueError("bank must be visited on every route")
    capacity = _capacity(service, paragraphs, tasks)
    trial = next(t for t in capacity["trials"] if t["active"] == bank.active)
    declared = capacity["declared_count"]
    return dict(capacity, selected=trial, matches_declared=None if declared is None else bank.active == declared,
                handler_after_reserve_ms=capacity["handler_slack_ms"]-spec.reserve_ms,
                identity_tracking_verified=False, start_and_drain_verified=False)


def _retime_bank(spec, axes, pitch, peak, paragraphs, routes, trace):
    """Grow only undersized phases. Recheck all handlers and modules together."""
    bank = spec.bank
    pools = {}
    excluded = []
    for axis in spec.actuators:
        if not any(v.anchor == bank.operation_anchor for v in axis.visits):
            continue
        choices = pools[axis.occurrence] = []
        for row in axes[axis.occurrence]["candidates"]:
            if set(row["issues"]) - {"phase_overrun", "missing_evidence", "retention_unverified"}:
                excluded.append(dict(occurrence=axis.occurrence, model=row["model"], issues=row["issues"]))
            else:
                choices.append(row)
    if not pools:
        return None
    trials = []
    result = dict(status="hold", trials=trials, excluded=excluded, production_release=False,
                  purchase_authorized=False, motion_authorized=False)
    size = prod(map(len, pools.values()))
    if not size or size > 128:
        return dict(result, reason="search_limit" if size else "no_calculable_combination", combinations=size)
    for combination in product(*pools.values()):
        needed = {v["phase"]+"_ms": v["required_ms"] for row in combination for v in row["visits"]}
        # Keep the original phase allowances, including the unmodelled
        # portions of different timing cases. Never borrow autonomous time.
        cases = [c.model_copy(update={k: max(t, getattr(c, k)) for k, t in needed.items()}) for c in bank.cases]
        if any(t > 86_400_000 for t in needed.values()):
            trials.append(dict(models={k: r["model"] for k, r in zip(pools, combination)},
                               reason="duration_out_of_range"))
            continue
        trial = spec.model_copy(update=dict(bank=bank.model_copy(update=dict(cases=cases))))
        capacity = _bank_capacity(trial, paragraphs, routes)
        required = max(peak+spec.reserve_ms, capacity["handler_free_ms"]+spec.reserve_ms,
                       capacity["selected"]["pitch_required_ms"])
        extra = {}
        if trace:
            extra["result_timing"] = result_budget(
                spec.trace, bank.active, pitch, capacity["process_complete_ms"], trace["branch_station"]-trace["bank_station"],
                max(peak, capacity["handler_free_ms"])+spec.reserve_ms)
        trials.append(dict(models={k: r["model"] for k, r in zip(pools, combination)},
                           pending={k: [i for i in r["issues"] if i != "phase_overrun"]
                                    for k, r in zip(pools, combination)},
                           cases=[c.model_dump() for c in cases], operation_ms=capacity["process_complete_ms"],
                           handler_margin_ms=capacity["handler_after_reserve_ms"],
                           nest_margin_ms=capacity["selected"]["nest_slack_ms"],
                           partition_pitch_ms=required, pitch_margin_ms=pitch-required,
                           timing_changed=cases != bank.cases, **extra))
    return result


def allocation_digest(request):
    """One canonical station binding for intake and all downstream consumers."""
    exclude = {"allocation": {"trace"}} if request.allocation and request.allocation.trace is None else None
    return _digest(request, exclude=exclude)


def allocate_stations(request, routes, scenarios, seconds, draft, paragraphs):
    spec = request.allocation
    if spec.trace and not spec.bank:
        raise ValueError("result trace requires a bank")
    if request.feed_window and spec.cycle_anchor != request.feed_window.cycle_anchor:
        raise ValueError("allocation and feed window must use the same cycle anchor")
    if not seconds or not routes:
        raise ValueError("station allocation requires a line cycle upper bound and process routes")
    if any(len({s.anchor for s in r.steps}) != len(r.steps) for r in routes):
        raise ValueError("each operation needs a unique anchor within its route")
    keys = sorted({s.anchor for r in routes for s in r.steps})
    bits = {k: 1 << i for i, k in enumerate(keys)}
    budgets = {b.anchor: b for b in spec.operations}
    if len(budgets) != len(spec.operations) or budgets.keys() - bits.keys():
        raise ValueError("duplicate or unrouted operation budget")
    for b in budgets.values():
        if len(set(b.resources)) != len(b.resources) or "workpiece" in b.resources:
            raise ValueError("duplicate resource or reserved workpiece occurrence")
    forbidden = set()
    for pair in spec.separate:
        if pair.first == pair.second or {pair.first, pair.second} - bits.keys():
            raise ValueError("separation requires two distinct routed operations")
        forbidden.add(bits[pair.first] | bits[pair.second])
    source = f"{request.process_sha256}#{spec.cycle_anchor}"
    pitch = int(seconds*1000)  # never round an upper bound up
    available = pitch-spec.reserve_ms
    issues = []
    # Retain the evidence binding of previously issued station / seat design requests.
    omitted = {"trace"} if spec.trace is None else set()
    out = dict(status="hold", inputs=spec.model_dump(exclude=omitted),
               request_sha256=allocation_digest(request),
               cycle_source=source, pitch_limit_ms=pitch,
               available_ms=available, missing=sorted(bits.keys()-budgets.keys()), issues=issues,
               stations=[], handoffs=[], production_release=False, timing_verified=False)
    if draft is not None and (not draft["routes"] or draft.get("matches_explicit_topology") is False):
        issues.append("unresolved_topology")
    if out["missing"]:
        issues.append("missing_operation_budget")
    if available <= 0:
        issues.append("no_work_time")
    if spec.bank and not issues:
        bank = spec.bank
        key = bank.operation_anchor
        capacity = out["bank"] = _bank_capacity(spec, paragraphs, routes)
        if not budgets[key].resources or budgets[key].duration_ms != capacity["process_complete_ms"]:
            raise ValueError("bank needs a dedicated resource and duration equal to exchange plus autonomous time")
        if not capacity["selected"]["within_limit"]:
            issues.append("bank_cycle_exceeded")
        if capacity["handler_after_reserve_ms"] < 0:
            issues.append("handler_reserve_exceeded")
        # A full bank exchanges different parts. Its residence time and
        # the handler's visit time are separate, even on failure.
        forbidden.update(bits[key] | bits[k] for k in keys if k != key)
        budgets[key] = budgets[key].model_copy(update=dict(
            duration_ms=capacity["handler_free_ms"], basis=f"仅轮访时间 / {bank.basis}"))
    out["overruns"] = [dict(anchor=k, excess_ms=b.duration_ms-available) for k, b in budgets.items()
                       if b.duration_ms > available]
    if out["overruns"]:
        issues.append("indivisible_operation_exceeds_budget")
    if issues:
        return out
    states = _boundaries(keys, bits, routes, budgets)
    if states is None:
        issues.append("search_limit")
        return out
    conflicts = [[k for k in keys if bits[k] & pair] for pair in sorted(forbidden)
                 if not any((mask & pair) not in (0, pair) for mask in states)]
    if conflicts:
        issues.append("forced_together_and_separate")
        return dict(out, conflicts=conflicts)
    times = [[(bits[s.anchor], budgets[s.anchor].duration_ms) for s in r.steps] for r in routes]
    groups = _partition(states, forbidden, times, available)
    if not groups:
        issues.append("no_partition_with_constraints")
        return out
    positions = {k: i for i, group in enumerate(groups, 1) for k in keys if group & bits[k]}
    if spec.actuators:
        out["actuators"] = screen_station_axes(spec, positions)
    for i, group in enumerate(groups, 1):
        anchors = [k for k in keys if bits[k] & group]
        out["stations"].append(dict(index=i, anchors=anchors, resources=sorted(
            {name for k in anchors for name in budgets[k].resources}), jobs=[], bypass=[], peak_ms=0))
    for route, scenario in zip(routes, scenarios, strict=True):
        ids = {s.id: s.anchor for s in route.steps}
        graph = {s.anchor: [ids[k] for k in s.after] for s in route.steps}
        ordered = list(TopologicalSorter(graph).static_order())
        for key, parents in graph.items():
            for parent in parents:
                if positions[parent] != positions[key]:
                    out["handoffs"].append(dict(scenario=route.name, before=parent, after=key,
                                                upstream=positions[parent], downstream=positions[key]))
        for station in out["stations"]:
            order = [k for k in ordered if positions[k] == station["index"]]
            if not order:
                station["bypass"].append(route.name)
                continue
            job = _job(station["index"], order, scenario, budgets, spec, source, available, out["request_sha256"])
            if spec.actuators:
                job["actuator_keys"] = sorted({name for k in order for name in budgets[k].resources
                                               if name in out["actuators"]})
            station["jobs"].append(job)
            station["peak_ms"] = max(station["peak_ms"], sum(budgets[k].duration_ms for k in order))
    peak = max(station["peak_ms"] for station in out["stations"])
    if spec.trace:
        out["trace"] = trace_bank(spec, routes, out)
        issues.extend(out["trace"]["issues"])
    if spec.actuators and spec.bank:
        out["bank_retiming"] = _retime_bank(spec, out["actuators"], pitch, peak, paragraphs, routes, out.get("trace"))
    required = max(peak+spec.reserve_ms, out["bank"]["selected"]["pitch_required_ms"] if spec.bank else 0)
    return dict(out, minimum_stations=len(groups), work_margin_ms=available-peak,
                partition_pitch_ms=required, pitch_margin_ms=pitch-required,
                bottlenecks=[s["index"] for s in out["stations"] if s["peak_ms"] == peak])
