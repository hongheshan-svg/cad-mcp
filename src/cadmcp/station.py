"""Compile an independent station brief and a proposed design into review tasks.

One pass through an acyclic sequence. No overlap between successive cycles,
throughput of parallel test nests or collision-free motion is inferred here.
"""
from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from decimal import Decimal
from graphlib import CycleError, TopologicalSorter
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .pneumatic_candidates import Candidate, Demand, compare_duties
from .pneumatic_screen import Positive, Source


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, str_strip_whitespace=True,
                              revalidate_instances="always")


class Component(_Record):
    occurrence: Source
    model: Source
    configuration: Source
    role: Literal["part", "assembly", "buy", "cylinder", "reference", "unresolved"]
    part_no: Source | None = None
    basis: Source | None = None


class Action(_Record):
    id: Source
    objective: Source
    source: Source
    after: list[Source] = Field(default_factory=list)
    # These are exclusive resources, not all components visible in the scene.
    resources: list[Source] = Field(default_factory=list)


class StationBrief(_Record):
    project: Source
    station: Source
    revision: Source
    configuration: Source
    scope_source: Source
    input_state: Source | None = None
    output_state: Source | None = None
    safe_stop: Source | None = None
    safe_stop_source: Source | None = None
    cycle_limit_s: Positive | None = None
    cycle_source: Source | None = None
    components: list[Component]
    actions: list[Action]
    unresolved: list[Source] = Field(default_factory=list)


class ActionPlan(_Record):
    action: Source
    duration_s: Positive | None = None
    timing_source: Source | None = None
    verification: Source | None = None
    demands: list[Demand] = Field(default_factory=list)


class StationProposal(_Record):
    plans: list[ActionPlan] = Field(default_factory=list)
    candidates: dict[Source, list[Candidate]] = Field(default_factory=dict)

    @field_validator("candidates", mode="before")
    @classmethod
    def _occurrence_keys(cls, raw):
        if isinstance(raw, dict) and len({k.strip() for k in raw if isinstance(k, str)}) != len(raw):
            raise ValueError("duplicate or invalid candidate occurrence after stripping whitespace")
        return raw


def _index(rows, key):
    result = {getattr(item, key): item for item in rows}
    if len(result) != len(rows):
        raise ValueError(f"duplicate {key}")
    return result


def _digest(row, *, exclude=None):
    raw = json.dumps(row.model_dump(mode="json", exclude=exclude), sort_keys=True, ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _worklist(components, issues):
    groups = defaultdict(list)
    numbers = {}
    for item in components.values():
        if item.role == "unresolved" or not item.basis:
            issues.append(dict(reason="component_basis", occurrence=item.occurrence))
        if item.role in ("part", "assembly"):
            if not item.part_no:
                issues.append(dict(reason="missing_part_no", occurrence=item.occurrence))
            elif numbers.setdefault(item.part_no, item.model) != item.model:
                issues.append(dict(reason="conflicting_part_no", part_no=item.part_no))
        groups[item.model, item.configuration].append(item)
    rows = []
    for (model, configuration), group in groups.items():
        kinds = {(item.role, item.part_no) for item in group}
        if len(kinds) != 1:
            raise ValueError(f"conflicting classification for {model} / {configuration}")
        role, number = kinds.pop()
        rows.append(dict(model=model, configuration=configuration, role=role, part_no=number,
                         quantity=len(group), occurrences=[item.occurrence for item in group]))
    return rows


def _compare_scope(baseline, brief, components, actions):
    """Compare the proposed scope with a separately retained station brief, before CAD."""
    expected = _index(baseline.components, "occurrence")
    steps = _index(baseline.actions, "id")
    if not expected or not steps:
        raise ValueError("station baseline requires components and actions")
    rows = _worklist(expected, [])
    changes = []
    for field in StationBrief.model_fields:
        if field not in ("components", "actions") and getattr(baseline, field) != getattr(brief, field):
            changes.append(dict(reason="station_requirement_changed", field=field,
                                expected=getattr(baseline, field), actual=getattr(brief, field)))
    for kind, before, after in (("component", expected, components), ("action", steps, actions)):
        for key in sorted(before.keys() | after.keys()):
            old, new = before.get(key), after.get(key)
            if old == new:
                continue
            change = "missing" if new is None else "added" if old is None else "changed"
            changes.append(dict(reason=f"station_{kind}_{change}", key=key,
                                expected=old.model_dump() if old else None,
                                actual=new.model_dump() if new else None))
    return dict(baseline_sha256=_digest(baseline), changes=changes,
                baseline_drawing_tasks=[r for r in rows if r["role"] in ("part", "assembly")])


def plan_station(brief: StationBrief | dict, proposal: StationProposal | dict,
                 baseline: StationBrief | dict | None = None) -> dict:
    brief = StationBrief.model_validate(brief)
    proposal = StationProposal.model_validate(proposal)
    components = _index(brief.components, "occurrence")
    cylinders = {key: item for key, item in components.items() if item.role == "cylinder"}
    actions = _index(brief.actions, "id")
    plans = _index(proposal.plans, "action")
    if unknown := set(plans) - actions.keys():
        raise ValueError(f"unknown actions {sorted(unknown)}")
    if unknown := set(proposal.candidates) - cylinders.keys():
        raise ValueError(f"unknown cylinder occurrences {sorted(unknown)}")
    issues = [dict(reason="unresolved", detail=text) for text in brief.unresolved]
    scope = None
    if baseline is not None:
        scope = _compare_scope(StationBrief.model_validate(baseline), brief, components, actions)
        if scope["changes"]:
            issues.append(dict(reason="station_scope_changed", count=len(scope["changes"])))
    for key in ("input_state", "output_state", "safe_stop", "safe_stop_source", "cycle_limit_s",
                "cycle_source", "actions", "components"):
        if not getattr(brief, key):
            issues.append(dict(reason="missing_requirement", field=key))
    rows = _worklist(components, issues)
    for action in actions.values():
        if len(set(action.after)) != len(action.after) or set(action.after) - actions.keys():
            raise ValueError(f"duplicate or unknown predecessor for {action.id}")
        if len(set(action.resources)) != len(action.resources) or set(action.resources) - components.keys():
            raise ValueError(f"duplicate or unknown resource for {action.id}")
    try:
        order = list(TopologicalSorter({key: item.after for key, item in actions.items()}).static_order())
    except CycleError as exc:
        raise ValueError(f"cyclic station sequence {exc.args[1]}") from exc

    prior, finish, predecessor = {}, {}, {}
    users, cases = defaultdict(list), defaultdict(list)
    schedule = []
    for key in order:
        action = actions[key]
        prior[key] = set(action.after)
        for parent in action.after:
            prior[key].update(prior[parent])
        if not action.resources:
            issues.append(dict(reason="unassigned_action", action=key))
        plan = plans.get(key, ActionPlan(action=key))
        for field in ("duration_s", "timing_source", "verification"):
            if not getattr(plan, field):
                issues.append(dict(reason="missing_plan_input", action=key, field=field))
        demands = _index(plan.demands, "occurrence")
        required = set(action.resources) & cylinders.keys()
        if set(demands) - required:
            raise ValueError(f"demand outside action cylinder scope for {key}")
        for resource in action.resources:
            for other in users[resource]:
                if other not in prior[key]:
                    issues.append(dict(reason="unordered_resource", occurrence=resource, actions=[other, key]))
            users[resource].append(key)
            if resource in required:
                cases[resource].append(demands.get(resource, Demand(occurrence=resource)))
        start = None
        finish[key] = None
        if all(finish[parent] is not None for parent in action.after):
            parent = max(action.after, key=finish.get, default=None)
            predecessor[key] = parent
            start = finish[parent] if parent else Decimal(0)
            if plan.duration_s is not None and plan.timing_source:
                finish[key] = start + Decimal(str(plan.duration_s))
                if not math.isfinite(float(finish[key])):
                    raise ValueError("station timing overflow")
        schedule.append(dict(**action.model_dump(), start_s=float(start) if start is not None else None,
                             end_s=float(finish[key]) if finish[key] is not None else None,
                             plan=plan.model_dump()))

    duration, critical, margin = None, [], None
    if order and all(t is not None for t in finish.values()):
        last = max(order, key=finish.get)
        duration = finish[last]
        while last:
            critical.append(last)
            last = predecessor[last]
        critical.reverse()
        if brief.cycle_limit_s is not None and brief.cycle_source:
            margin = Decimal(str(brief.cycle_limit_s)) - duration
            if margin < 0:
                issues.append(dict(reason="cycle_limit_exceeded"))

    comparisons, costs = {}, []
    for key, item in cylinders.items():
        candidates = proposal.candidates.get(key, [])
        if not cases[key] or not candidates:
            issues.append(dict(reason="missing_cylinder_actions" if not cases[key] else "missing_candidates",
                               occurrence=key))
            continue
        result = compare_duties(cases[key], candidates)
        comparisons[key] = dict(**result, actions=users[key], current_model=item.model)
        if result["status"] != "review_only" or not result["recommendation"]:
            issues.append(dict(reason="cylinder_selection_pending", occurrence=key))
        else:
            chosen = next(c for c in candidates if c.model == result["recommendation"])
            costs.append(Decimal(str(chosen.cost_cny)))
            if chosen.model != item.model:
                issues.append(dict(reason="model_change_requires_review", occurrence=key))
    total = float(sum(costs)) if costs and len(costs) == len(cylinders) else None
    if total is not None and not math.isfinite(total):
        raise ValueError("cylinder subtotal overflow")
    return dict(status="hold" if issues else "review_only", production_release=False,
                project=brief.project, station=brief.station, revision=brief.revision,
                configuration=brief.configuration, scope_source=brief.scope_source,
                brief_sha256=_digest(brief), proposal_sha256=_digest(proposal), scope_comparison=scope,
                issues=issues, schedule=schedule, critical_path=critical, recommended_cylinders_cny=total,
                single_cycle_s=None if duration is None else float(duration),
                cycle_margin_s=None if margin is None else float(margin), cylinders=comparisons,
                component_groups=rows, drawing_tasks=[r for r in rows if r["role"] in ("part", "assembly")])
