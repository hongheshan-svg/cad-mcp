"""Locate the earliest fastening step in a proposed bottom-up assembly tree."""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from .approach import check_approach, validate_boxes
from .pneumatic_screen import Source
from .socket_access import SocketAccess, plan_socket_access, removal_trials


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True,
                              allow_inf_nan=False, revalidate_instances="always")


class FinalContact(_Input):
    moving: Source
    stationary: Source
    plane_mm: float = Field(description="沿移动轴的终态贴合面世界坐标，须与两件边界一致")
    basis: Source = Field(description="指定贴合面及其依据，另验实体贴合")


class Join(_Input):
    id: Source
    children: list[Source] = Field(min_length=2)
    moving: Source | None = None
    offset_mm: list[float] | None = None
    final_contacts: list[FinalContact] = Field(default_factory=list)


def _contact_review(join, sweep, boxes):
    """Require face overlap and exact endpoint equality, never rounded interval_t."""
    pairs = {(p["moving"], p["stationary"]): p for p in sweep["pairs"]}
    axis = "xyz".index(sweep["axis"])
    side = int(join.offset_mm[axis] < 0)
    seen, matched, missing = set(), [], []
    for contact in join.final_contacts:
        key = contact.moving, contact.stationary
        if key not in pairs or key in seen:
            raise ValueError("each final contact must name a unique moving/stationary pair at this join")
        seen.add(key)
        a, b = boxes[key[0]], boxes[key[1]]
        transverse = all(min(a[i+1], b[i+1]) > max(a[i], b[i]) for i in (0, 2, 4) if i != 2*axis)
        p = pairs[key]
        if (transverse and p["start_state"] == "separated" and p["sweep_state"] == "touching"
                and a[2*axis+side] == contact.plane_mm == b[2*axis+1-side]):
            matched.append(contact.model_dump())
        else:
            missing.append(contact.model_dump())
    return dict(matched=matched, missing=missing, other_unresolved=sweep["unresolved"]-len(matched),
                native_contact_verified=False)


class Fastening(_Input):
    id: Source
    required: list[Source] = Field(min_length=2)
    blockers: list[Source]
    basis: Source
    socket_access: SocketAccess | None = None
    require_in_place: bool = Field(default=True, description="提供内六角通道时同时要求合装后可原位操作")


def plan_order(components: dict[str, list[float]], joins: list[Join],
               fastenings: list[Fastening]) -> dict:
    """Assume irreversible joins and fixed poses. Never infer missing tool trials."""
    if not joins or not fastenings:
        raise ValueError("provide both joins and fastening requirements")
    validate_boxes(components)
    available = {name: [name] for name in components}
    used = set(available)
    pending = {}
    for task in map(Fastening.model_validate, fastenings):
        names = task.required + task.blockers
        if task.id in used or len(set(names)) != len(names) or not set(names) <= components.keys():
            raise ValueError(f"duplicate ID, unknown or repeated occurrence in {task.id}")
        if task.socket_access is not None:
            access = task.socket_access
            if access.removal and access.layers[access.removal.seat_layer].owner not in task.required:
                raise ValueError("the recessed plate must be required at the fastening step")
            if any(x.owner not in components for x in task.socket_access.layers):
                raise ValueError("every permanent socket layer must name a component")
            if any(x.owner in components for x in task.socket_access.fixtures):
                raise ValueError("a temporary fixture cannot be a final component")
        used.add(task.id)
        pending[task.id] = task

    steps, issues = [], []
    for join in map(Join.model_validate, joins):
        children = join.children
        if (join.id in used or len(set(children)) != len(children)
                or not set(children) <= available.keys()):
            raise ValueError(f"duplicate ID, missing or reused child in {join.id}")
        used.add(join.id)
        if (join.moving is None) != (join.offset_mm is None) or (
                join.moving is not None and join.moving not in children):
            raise ValueError(f"specify one moving child and its offset together in {join.id}")
        parts = [part for child in children for part in available[child]]
        sweep = None
        if join.moving is not None:
            sweep = check_approach({p: components[p] for p in parts},
                                   available[join.moving], join.offset_mm)
        if join.final_contacts:
            if sweep is None:
                raise ValueError("final contacts require a moving child and approach")
            review = _contact_review(join, sweep, components)
            sweep["contact_review"] = review
            if review["missing"]:
                issues.append(dict(join=join.id, reason="final_contact_mismatch"))
            if review["other_unresolved"]:
                issues.append(dict(join=join.id, reason="path_unresolved"))
        elif sweep is None or sweep["unresolved"]:
            issues.append(dict(join=join.id, reason="path_missing" if sweep is None else "path_unresolved"))
        operations = []
        for key, task in list(pending.items()):
            if set(task.required).issubset(parts):
                blocked = sorted(set(task.blockers).intersection(parts))
                if blocked:
                    issues.append(dict(join=join.id, fastening=key, reason="access_blocked", by=blocked))
                operation = dict(**task.model_dump(exclude={"socket_access", "require_in_place"}), blocked_by=blocked)
                if task.socket_access is not None:
                    access = task.socket_access
                    # The join tree takes precedence over any standalone trial exclusions.
                    absent = sorted({p.owner for p in access.layers}.difference(parts))
                    result = plan_socket_access(access.model_copy(update={"preassembly_excludes": absent}))
                    operation.update(socket_access=result, require_in_place=task.require_in_place)
                    if access.removal and result["installed"] is None:
                        operation["removal_trials"] = removal_trials(access, result["candidates"], task.required)
                    if result["preassembly"] is None:
                        issues.append(dict(join=join.id, fastening=key, reason="socket_preassembly"))
                    if task.require_in_place and result["installed"] is None:
                        issues.append(dict(join=join.id, fastening=key, reason="socket_in_place"))
                operations.append(operation)
                del pending[key]
        for child in children:
            del available[child]
        available[join.id] = parts
        steps.append(dict(join=join.id, children=children, parts=parts, approach=sweep,
                          fastenings=operations))
    if len(available) != 1 or pending:
        raise ValueError("all occurrences must join one assembly")
    return dict(status="hold" if issues else "review_only", production_release=False,
                steps=steps, issues=issues)
