"""Audit explicit purchase boundaries in a single installed product tree."""
from typing import Annotated

from pydantic import Field

from .assembly_breakdown import plan_breakdown
from .assembly_split import LocatedTree
from .drawing_delivery import Digest, Label
from .ir.common import Strict

Path = Annotated[list[Label], Field(max_length=128)]
Positive = Annotated[int, Field(strict=True, gt=0)]


class SupplyLine(Strict):
    document_sha256: Digest
    sheet: Label
    row: Positive
    number: Label
    title: Label
    revision: Label
    unit: Label
    quantity: Positive
    definition: Label
    paths: list[Path] = Field(min_length=1, max_length=100_000)


class SupplyCheck(Strict):
    master: LocatedTree
    lines: list[SupplyLine] = Field(min_length=1, max_length=10_000)


def check_supply(request: SupplyCheck) -> dict:
    """One unit per installed occurrence. Never infer spares, exclusions or make/buy."""
    if sum(len(line.paths) for line in request.lines) > 100_000:
        raise ValueError("too many supply assignments")
    plan = plan_breakdown(request.master)
    if plan["structure_conflicts"]:
        raise ValueError("resolve inconsistent definitions before mapping order lines")
    nodes = {tuple(r.path): r for r in request.master.rows}
    parents = {path[:-1] for path in nodes if path}
    assigned, sources, codes, identities = {}, set(), {}, {}
    entries = []
    for line in request.lines:
        source = line.document_sha256, line.sheet.casefold(), line.row
        if source in sources:
            raise ValueError("duplicate source line")
        sources.add(source)
        code = line.number.casefold(), line.revision.casefold()
        identity = line.definition, line.title, line.unit
        if (codes.setdefault(code, identity) != identity
                or identities.setdefault(line.definition, code) != code):
            raise ValueError("conflicting supply identity")
        for p in line.paths:
            path = tuple(p)
            if path not in nodes or nodes[path].definition != line.definition:
                raise ValueError("missing installation path or incorrect definition")
            if path in assigned:
                raise ValueError("duplicate installation path")
            assigned[path] = len(entries)
        installed_name = nodes[tuple(line.paths[0])].name
        entries.append(dict(**line.model_dump(), installed=len(line.paths), installed_name=installed_name,
                            exact_label=installed_name == f"{line.number} {line.title}",
                            quantity_delta=line.quantity - len(line.paths), included_descendants=0))

    owners, uncovered, overlaps = {}, [], []
    for path in sorted(nodes):
        owner = owners.get(path[:-1]) if path else None
        if path in assigned:
            if owner is not None:
                overlaps.append(dict(path=list(path), ancestor=list(owner)))
            else:
                owner = path
        if owner is not None:
            owners[path] = owner
            if path != owner:
                entries[assigned[owner]]["included_descendants"] += 1
        elif path not in parents:
            uncovered.append(list(path))
    return dict(ok=True, scope="installed_supply_boundaries", master_sha256=request.master.sha256,
                coverage_consistent=not overlaps and not uncovered and not any(e["quantity_delta"] for e in entries),
                lines=entries, overlapping_paths=overlaps, uncovered_leaves=uncovered,
                review_task_count=len(plan["tasks"]), source_verified=False, production_release=False)
