"""Plan only new learning work. Never use learning identities to waive design checks."""
import hashlib
import json
from graphlib import TopologicalSorter

from pydantic import Field

from ..drawing_delivery import Digest, Label
from ..ir.common import Strict


class StudyItem(Strict):
    """One independently reusable design question and its complete evidence."""
    method: Label
    configuration: Label
    sha256: Digest | None
    depends_on: dict[Label, Label] = Field(default_factory=dict, max_length=256)


class StudyUnit(Strict):
    source: Label
    items: dict[Label, StudyItem] = Field(min_length=1, max_length=256)


def plan_delta(completed: list[StudyUnit], candidates: list[StudyUnit], *, archive=None) -> dict:
    """Content-addressed DAG. Edges retain pairing, quantity and dependency meaning."""
    units = [*completed, *candidates]
    if not candidates or any(len({u.source for u in batch}) != len(batch) for batch in (completed, candidates)):
        raise ValueError("need candidates and distinct source identifiers within each batch")
    known, queued, levels = {}, {}, {}
    batches = []
    rows = []
    for index, unit in enumerate(units):
        dependencies = {key: set(item.depends_on.values()) for key, item in unit.items.items()}
        if any(not deps.issubset(unit.items) for deps in dependencies.values()):
            raise ValueError(f"unknown dependency in {unit.source}")
        keys = {}
        for name in TopologicalSorter(dependencies).static_order():
            item = unit.items[name]
            inputs = {role: keys[child] for role, child in item.depends_on.items()}
            key = None
            if item.sha256 and all(inputs.values()):
                data = [item.method, item.configuration, item.sha256, inputs]
                key = hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            keys[name] = key
            ref = dict(source=unit.source, item=name)
            if index < len(completed):
                if key:
                    known.setdefault(key, ref)
                continue
            # A partial archive cannot vouch for missing or disputed prerequisites.
            if archive and key in archive and all(child in known for child in inputs.values()):
                known.setdefault(key, archive[key])
            if not key:
                action = "verify_input"
            elif key in known:
                action = "reuse"
            elif key in queued:
                action = "await_result"
            else:
                action = "study"
                queued[key] = ref
                # Dependencies already in known need no worker. A sibling
                # unit awaiting an identical input points at its first owner.
                waiting = sorted({v for v in inputs.values() if v in queued})
                stage = 1 + max((levels[v] for v in waiting), default=-1)
                levels[key] = stage
                if stage == len(batches):
                    batches.append([])
                batches[stage].append(dict(**ref, fingerprint=key, requires=waiting))
            rows.append(dict(**ref, action=action, fingerprint=key,
                             reuse_from=known.get(key) or (queued.get(key) if action == "await_result" else None),
                             dependencies=item.depends_on))
    return dict(items=rows, study_batches=batches, counts={k: sum(r["action"] == k for r in rows)
                                    for k in ("study", "reuse", "await_result", "verify_input")},
                design_checks_required=True, production_release=False)
