"""Reconcile counted screw occurrences with individual rows of a purchase list."""
import math
import re
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Digest, Label
from .ir.common import Strict

Head = Literal["socket_cap", "external_hex", "unknown"]
_HEADS = {"内六角圆柱头螺钉": "socket_cap", "外六角螺丝": "external_hex", "外六角螺栓": "external_hex"}
_SIZE = re.compile(r"M([1-9][0-9]{0,2})\s*(?:[xX×*]|-L)\s*([1-9][0-9]{0,3})(?:\s+不锈钢)?")


class ScrewLine(Strict):
    workbook_sha256: Digest
    sheet: Label
    row: int = Field(strict=True, ge=1)
    title: Label
    specification: Label
    unit: Label
    quantity: int = Field(strict=True, ge=1)
    length_basis: Label | None = Field(None, description="证实第二数为头下长而非螺距的依据")
    trial_length: bool = Field(False, strict=True, description="仅将第二数假设为头下长作反例，禁止计入分配")
    assignments: list[Label] = Field(default_factory=list, max_length=512,
                                     description="有独立分配记录的实例，每个实例占一件")
    assignment_source: Label | None = None


class ScrewSupply(Strict):
    basis: Label
    heads: dict[Label, Head] = Field(min_length=1, max_length=512)
    lines: list[ScrewLine] = Field(max_length=512)

    @model_validator(mode="after")
    def distinct(self):
        sources, assigned = set(), set()
        for line in self.lines:
            if line.trial_length and line.length_basis:
                raise ValueError("choose documented or hypothetical length")
            key = (line.workbook_sha256, line.sheet.casefold(), line.row)
            if key in sources:
                raise ValueError("duplicate purchase row")
            sources.add(key)
            if bool(line.assignments) != bool(line.assignment_source):
                raise ValueError("assignments require an independent source")
            for instance in line.assignments:
                if instance not in self.heads or instance in assigned:
                    raise ValueError("unknown or duplicate screw allocation")
                assigned.add(instance)
        return self


def compare_supply(supply, screws):
    """A geometry and assignment cross-check, never supplier thread evidence."""
    groups = {}
    for screw in screws:
        length = round(math.dist(screw.shoulder_mm, screw.tip_mm), 6)
        key = (screw.major_mm, length, supply.heads[screw.instance])
        groups.setdefault(key, []).append(screw)
    results, unsupported, covered = [], [], set()
    parsed = []
    for i, line in enumerate(supply.lines):
        match = _SIZE.fullmatch(line.specification)
        if not match or line.title not in _HEADS or line.unit.casefold() not in ("pcs", "件", "个"):
            unsupported.append(i)
            continue
        major, length = map(int, match.groups())
        parsed.append((i, line, major, length))
    for (d, length, head), members in groups.items():
        instances = [s.instance for s in members]
        comparisons = []
        for i, line, major, offered in parsed:
            allocated = sorted(set(instances).intersection(line.assignments))
            if major != d and not allocated:
                continue
            issues = []
            if major != d:
                issues.append("diameter")
            if not line.length_basis:
                issues.append("length_unverified")
            if (line.length_basis or line.trial_length) and length != offered:
                issues.append("length")
            if head != _HEADS[line.title]:
                issues.append("head")
            if len(line.assignments) > line.quantity:
                issues.append("overallocated")
            if not allocated:
                issues.append("unassigned")
            if not issues:
                covered.update(allocated)
            comparison = dict(line=i, assigned=allocated, issues=issues, listed_quantity=line.quantity,
                              quantity_delta_if_sole_source=line.quantity-len(members))
            if major == d and (line.length_basis or line.trial_length):
                # Hypothetical substitution at the same shoulder, even if the head would not seat.
                comparison["min_thread_reserve_if_seated_mm"] = round(min(
                    s.thread_depth_mm+s.site.web_mm-offered for s in members), 6)
                comparison["length_delta_mm"] = offered-length
            comparisons.append(comparison)
        results.append(dict(major_mm=d, measured_length_mm=length, head=head, instances=instances,
                            by_plate={p: sum(s.site.plate == p for s in members)
                                      for p in sorted({s.site.plate for s in members})},
                            comparisons=comparisons))
    missing = sorted(set(supply.heads)-covered)
    return dict(basis=supply.basis, groups=results, unsupported_lines=unsupported, unmatched=missing,
                status="hold" if missing or unsupported else "allocation_only", production_release=False,
                pending=["supplier_identity", "external_thread", "material_and_grade", "actual_delivery"])
