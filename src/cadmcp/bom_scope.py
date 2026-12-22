"""Reconcile one saved assembly sheet against an independent occurrence and purchase schedule."""
from __future__ import annotations

import re
from pathlib import PureWindowsPath
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .drawing_delivery import Digest, Label
from .drawing_scope import spec_digest
from .ir.common import Strict

_Count = Annotated[int, Field(strict=True, gt=0)]


class OrderLine(Strict):
    basis: Label
    vendor: Label
    quantity: _Count
    machine_paths: list[Label] = Field(min_length=1)


class ScopeItem(Strict):
    role: Literal["buy", "make", "trial"]
    part_no: Label
    title: Label
    material: Label | None = None
    basis: Label
    instances: list[Label] = Field(min_length=1)
    order: OrderLine | None = None


class SheetScope(Strict):
    """One flat sheet. Never sum copies of the same assembly at different poses."""
    basis: Label
    drawing: Label
    pdf_sha256: Digest
    expected: dict[Label, ScopeItem] = Field(min_length=1)
    observed: dict[Label, Label] = Field(min_length=1)
    review: dict

    @model_validator(mode="after")
    def check_assignments(self):
        paths, orders, codes = set(), set(), set()
        for line in self.expected.values():
            if (line.role == "buy") != bool(line.order):
                raise ValueError("only purchased items must have an order line")
            if line.part_no.casefold() in codes:
                raise ValueError("part numbers must be unique on the sheet")
            codes.add(line.part_no.casefold())
            for instance in line.instances:
                if instance in paths:
                    raise ValueError("duplicate sheet instance")
                paths.add(instance)
            if line.order:
                if len(line.instances) > len(line.order.machine_paths):
                    raise ValueError("local count exceeds total installed count")
                for path in line.order.machine_paths:
                    if path in orders:
                        raise ValueError("duplicate machine occurrence")
                    orders.add(path)
        return self


def verified_sheet_rows(row, drawing, pdf_sha256, observed):
    """Resolve each printed row through native balloon occurrences, independent of part numbers."""
    native, pdf = row["native"], row["pdf"]
    digests = native["native_sha256"]
    if (row["name"] != drawing or pdf["sha256"] != pdf_sha256
            or PureWindowsPath(row["file"]).stem != drawing or row["file"] != pdf["drawing_file"]
            or not isinstance(digests, dict) or row["file"] not in digests
            or not all(re.fullmatch(r"[a-f0-9]{64}", value) for value in digests.values())
            or native["status"] != "verified" or pdf["status"] != "verified"
            or native["dangling"] != 0
            or native["native_sha256"] != pdf["native_sha256"]
            or native["external_native_sha256"] or pdf["external_native_sha256"]):
        raise ValueError("expected matching, verified, self-contained native and PDF evidence")
    table, = native["native_bom"]["tables"]
    check, = pdf["bom_print_checks"]
    if check["status"] != "clear" or table["cells"][-1][:5] != ["序号", "代号", "名称", "数量", "材料"]:
        raise ValueError("expected a single checked standard assembly table")
    fields = ("item", "part_no", "title", "qty", "material")
    rows, printed = {}, {}
    for values in table["cells"][:-1]:
        number = values[0]
        if not number or number in rows or not all(isinstance(x, str) for x in values):
            raise ValueError("invalid or duplicate native BOM row")
        rows[number] = dict(zip(fields, values[:5], strict=True))
    for cell in check["content"]["cells"]:
        if cell["header"]:
            continue
        key = cell["item"], cell["field"]
        if (key in printed or cell["status"] != "verified" or cell["printed"] != cell["expected"]
                or rows[key[0]][key[1]] != cell["printed"]):
            raise ValueError("native and printed cells disagree")
        printed[key] = cell["printed"]
    if not rows or len(printed) != len(rows)*len(fields):
        raise ValueError("missing printed cells")
    sources = {}
    for balloon in native["native_bom"]["balloons"]:
        number = balloon["item"]
        if not isinstance(balloon["occurrences"], list):
            raise ValueError("invalid native leader list")
        bound = {observed[path] for path in balloon["occurrences"]}
        if number not in rows or len(bound) != 1 or sources.setdefault(number, bound) != bound:
            raise ValueError("ambiguous balloon occurrence")
    if rows.keys() != sources.keys():
        raise ValueError("unbound native row")
    return [(next(iter(sources[number])), values) for number, values in rows.items()]


def check_bom_scope(request: SheetScope | dict) -> dict:
    """Use native leaders as the identity link, even if a printed code is wrong."""
    req = SheetScope.model_validate(request)
    try:
        rows = verified_sheet_rows(req.review, req.drawing, req.pdf_sha256, req.observed)
    except (KeyError, TypeError, IndexError, ValueError) as exc:
        raise ValueError(f"incomplete or inconsistent assembly drawing evidence: {exc}") from exc
    issues, excluded, purchased = [], [], []
    for source in sorted(set(req.expected) | set(req.observed.values())):
        item = req.expected.get(source)
        if not item:
            issues.append(dict(source=source, reason="unexpected_source"))
            continue
        actual = sorted(k for k, v in req.observed.items() if v == source)
        if sorted(item.instances) != actual:
            issues.append(dict(source=source, reason="instances", expected=sorted(item.instances), actual=actual))
        matches = [r for s, r in rows if s == source]
        if len(matches) != 1:
            issues.append(dict(source=source, reason="row_count", actual=len(matches)))
        else:
            expected = dict(part_no=item.part_no, title=item.title, qty=str(len(item.instances)))
            if item.material:
                expected["material"] = item.material
            for field, value in expected.items():
                if matches[0][field] != value:
                    issues.append(dict(source=source, reason=field, expected=value, actual=matches[0][field]))
            if not item.material:
                issues.append(dict(source=source, reason="material_unconfirmed", actual=matches[0]["material"]))
        if item.role == "trial":
            excluded.append(source)
        if item.order:
            installed = len(item.order.machine_paths)
            delta = item.order.quantity-installed
            purchased.append(dict(source=source, part_no=item.part_no, vendor=item.order.vendor,
                                  basis=item.order.basis, sheet_qty=len(actual), installed=installed,
                                  ordered=item.order.quantity, difference=delta))
            if delta:
                issues.append(dict(source=source, reason="unexplained_quantity", difference=delta))
    return dict(status="hold", production_release=False, request_sha256=spec_digest(req.model_dump(mode="json")),
                issues=issues, purchased=purchased, trial_exclusions=excluded)
