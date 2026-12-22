"""Build and verify CATIA DrawingTable parts lists against direct native occurrences."""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from ...detailing import BOM_COLS, _box_hit, bom_display, notes_origin
from ...errors import CAPABILITY_UNSUPPORTED, NATIVE_ERROR, CadError

BOM_NAME = "CADMCP_BOM"
BOM_SIGNATURE = "CADMCP_BomSignature"
TOP_LEFT = 0
MIDDLE_CENTER = 4
COMPUTE_OFF, COMPUTE_ON = 0, 1
ROW_HEIGHT = 7.
HEADERS = [label for label, _ in BOM_COLS]
WIDTHS = [width for _, width in BOM_COLS]


@dataclass(frozen=True)
class PartsList:
    cells: list[list[str]]
    anchor: tuple[float, float]
    signature: str


def _items(collection):
    return (collection.Item(i) for i in range(1, collection.Count + 1))


def _signature(cells, model):
    members = sorted((row["instance"], row["part_no"], Path(row["file"]).name.casefold())
                     for row in model["components"])
    identifiers = [[item, code, qty] for item, code, _, qty, _ in cells[1:]]
    return sha256(json.dumps([members, identifiers], ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def compile_table(plan, model):
    if not plan.bom:
        return None
    native = {row["instance"]: row["part_no"] for row in model["components"]}
    covered = set()
    cells = [HEADERS]
    for row in sorted(plan.bom, key=lambda row: row["item"]):
        instances = row["instances"]
        if (row["qty"] <= 0 or row["qty"] < len(instances) or len(set(instances)) != len(instances)
                or covered.intersection(instances) or any(native.get(name) != row["part_no"] for name in instances)):
            raise CadError(NATIVE_ERROR, "CATIA parts list does not match the saved assembly occurrences")
        covered.update(instances)
        cells.append(list(map(str, bom_display(row))))
    if covered != native.keys():
        raise CadError(NATIVE_ERROR, "CATIA parts list omits modeled assembly occurrences")
    width, height = plan.sheet_size
    _, y = notes_origin(plan)
    right = width - 5
    left = right - sum(WIDTHS)
    bottom = y + 5 * len(plan.notes) + 1
    top = bottom + ROW_HEIGHT * len(cells)
    if left < 5 or top > height - 5:
        raise CadError(CAPABILITY_UNSUPPORTED, "CATIA parts list does not fit on the planned drawing sheet")
    for view in plan.views:
        cx, cy = view.origin_on_sheet
        w, h = view.size_mm
        if _box_hit((left, bottom, right, top), (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)):
            raise CadError(CAPABILITY_UNSUPPORTED, f"CATIA parts list would overlap the {view.type} view")
    return PartsList(cells, (left, top), _signature(cells, model))


def author_table(drawing, background, plan):
    if plan is None:
        return
    # CATIA addresses rows from top to bottom. The GB layout has its header at the bottom.
    add_native_table(background, BOM_NAME, plan.anchor, WIDTHS, list(reversed(plan.cells)), ROW_HEIGHT, 3.)
    drawing.Parameters.CreateString(BOM_SIGNATURE, plan.signature)


def add_native_table(background, name, anchor, widths, cells, row_height, font_size):
    table = background.Tables.Add(*anchor, len(cells), len(widths), row_height, widths[0])
    table.Name = name
    table.ComputeMode = COMPUTE_OFF
    table.AnchorPoint = TOP_LEFT
    table.x, table.y = anchor
    for j, width in enumerate(widths, start=1):
        table.SetColumnSize(j, width)
    for i, row in enumerate(cells, start=1):
        for j, value in enumerate(row, start=1):
            table.SetCellString(i, j, value)
            table.SetCellAlignment(i, j, MIDDLE_CENTER)
            table.GetCellObject(i, j).SetFontSize(0, 0, font_size)
    table.ComputeMode = COMPUTE_ON


def read_table(drawing, background, sheet_size):
    tables = [table for table in _items(background.Tables) if str(table.Name) == BOM_NAME]
    markers = [str(param.Value) for param in _items(drawing.Parameters)
               if str(param.Name).rsplit("\\", 1)[-1] == BOM_SIGNATURE]
    if not tables and not markers:
        return None
    if len(tables) != 1 or len(markers) != 1:
        raise CadError(NATIVE_ERROR, "CATIA drawing has a missing or duplicate managed parts list")
    table = tables[0]
    rows, cols = int(table.NumberOfRows), int(table.NumberOfColumns)
    if (rows < 2 or cols != len(WIDTHS) or int(table.ComputeMode) != COMPUTE_ON
            or int(table.AnchorPoint) != TOP_LEFT or not math.isclose(table.Angle, 0, abs_tol=1e-8)):
        raise CadError(NATIVE_ERROR, "CATIA parts list has the wrong native grid or anchor")
    cells = [[str(table.GetCellString(i, j)) for j in range(1, cols + 1)] for i in range(rows, 0, -1)]
    x, y = float(table.x), float(table.y)
    width = math.fsum(float(table.GetColumnSize(j)) for j in range(1, cols + 1))
    height = math.fsum(float(table.GetRowSize(i)) for i in range(1, rows + 1))
    if (cells[0] != HEADERS or not all(math.isfinite(n) for n in (x, y, width, height))
            or min(width, height) <= 0 or min(x, y - height) < 0 or x + width > sheet_size[0] + .2 or y > sheet_size[1] + .2):
        raise CadError(NATIVE_ERROR, "CATIA parts list headers or paper bounds are invalid")
    return {"name": BOM_NAME, "cells": cells, "anchor_mm": [x, y], "size_mm": [width, height], "signature": markers[0]}


def verify_membership(table, model):
    if table is not None and table["signature"] != _signature(table["cells"], model):
        raise CadError(NATIVE_ERROR, "CATIA parts-list quantities or identifiers no longer match the saved assembly")


def verify_table(plan, actual):
    if plan is None and actual is None:
        return
    if (plan is None or actual is None or actual["cells"] != plan.cells or actual["signature"] != plan.signature
            or any(not math.isclose(value, expected, abs_tol=.2)
                   for value, expected in zip(actual["anchor_mm"], plan.anchor, strict=True))):
        raise CadError(NATIVE_ERROR, "CATIA saved parts list differs from the verified assembly drawing plan")
