"""Write a revision title and native editable table in the release copy."""
from __future__ import annotations

import json
import math
from hashlib import sha256

from ...detailing import REV_COLUMNS, _box_hit, revision_rows, revision_table_origin
from ...errors import NATIVE_ERROR, CadError
from .bom import COMPUTE_ON, TOP_LEFT, add_native_table
from .dimensioning import _items, _markers

REVIEW_NOTICE = "审阅图 / REVIEW ONLY"
REVISION_TITLE = "CADMCP_Revision"
REVISION_TABLE = "CADMCP_RevisionTable"
REVISION_SIGNATURE = "CADMCP_RevisionSignature"
HEADERS, WIDTHS = map(list, zip(*REV_COLUMNS, strict=True))


def _signature(cells):
    return sha256(json.dumps(cells, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _cells(plan):
    return [HEADERS, *[[str(row.get(key) or "").replace("\r\n", "\n") for key in ("rev", "description", "date", "by")]
                       for row in revision_rows(plan)]]


def _remove_table(background):
    for index, table in enumerate(_items(background.Tables), 1):
        if str(table.Name) == REVISION_TABLE:
            background.Tables.Remove(index)
            break


def _remove_status_text(background):
    for index, label in enumerate(_items(background.Texts), 1):
        if str(getattr(label, "Name", "")) == REVISION_TITLE or label.Text == REVIEW_NOTICE:
            background.Texts.Remove(index)
            break


def mark_review(drawing, background, paper):
    _remove_table(background)
    _remove_status_text(background)
    for index, param in enumerate(_items(drawing.Parameters), 1):
        if str(param.Name).rsplit("\\", 1)[-1] == REVISION_SIGNATURE:
            drawing.Parameters.Remove(index)
            break
    background.Texts.Add(REVIEW_NOTICE, 12., paper[1] - 11.)


def stamp_revision(drawing, background, plan):
    cells = _cells(plan)
    revision = plan.title_block.get("revision")
    if len(cells) < 2 or not revision or cells[1][0] != revision:
        raise CadError(NATIVE_ERROR, "CATIA release plan has no matching revision history")
    left, bottom = revision_table_origin(plan)
    height = 7.
    if left < 5:
        left, height = 10., min(height, 21. / len(cells))
    top = bottom + height * len(cells)
    anchor = (left, top)
    rectangle = (left, bottom, left + sum(WIDTHS), top)
    for view in plan.views:
        x, y = view.origin_on_sheet
        width, height_mm = view.size_mm
        if _box_hit(rectangle, (x - width / 2, y - height_mm / 2, x + width / 2, y + height_mm / 2)):
            raise CadError(NATIVE_ERROR, f"CATIA revision table would overlap its {view.type} view")
    _remove_table(background)
    _remove_status_text(background)
    label = background.Texts.Add(f"版本 {revision}", plan.sheet_size[0] - 175, 28.)
    label.Name = REVISION_TITLE
    label.SetFontSize(0, 0, 3.)
    add_native_table(background, REVISION_TABLE, anchor, WIDTHS, cells, height, min(3., height - .4))
    marks = [item for item in _items(drawing.Parameters) if str(item.Name).rsplit("\\", 1)[-1] == REVISION_SIGNATURE]
    if marks:
        marks[0].Value = _signature(cells)
    else:
        drawing.Parameters.CreateString(REVISION_SIGNATURE, _signature(cells))


def read_revision(drawing, background, paper):
    titles = [str(text.Text) for text in _items(background.Texts) if str(getattr(text, "Name", "")) == REVISION_TITLE]
    tables = [table for table in _items(background.Tables) if str(table.Name) == REVISION_TABLE]
    marks = _markers(drawing, REVISION_SIGNATURE)
    reviews = sum(text.Text == REVIEW_NOTICE for text in _items(background.Texts))
    if reviews == 1 and not (titles or tables or marks):
        return None
    if reviews or len(titles) != 1 or len(tables) != 1 or len(marks) != 1:
        raise CadError(NATIVE_ERROR, "CATIA drawing has a missing or conflicting review or revision mark")
    table = tables[0]
    rows, cols = int(table.NumberOfRows), int(table.NumberOfColumns)
    if (rows < 2 or cols != len(HEADERS) or int(table.ComputeMode) != COMPUTE_ON
            or int(table.AnchorPoint) != TOP_LEFT or not math.isclose(float(table.Angle), 0., abs_tol=1e-8)):
        raise CadError(NATIVE_ERROR, "CATIA revision table lost its native layout")
    cells = [[str(table.GetCellString(i, j)).replace("\r\n", "\n") for j in range(1, cols + 1)] for i in range(1, rows + 1)]
    x, y = float(table.x), float(table.y)
    widths = [float(table.GetColumnSize(i)) for i in range(1, cols + 1)]
    heights = [float(table.GetRowSize(i)) for i in range(1, rows + 1)]
    if (cells[0] != HEADERS or not cells[1][0] or titles[0] != f"版本 {cells[1][0]}" or _signature(cells) != marks[0]
            or not all(math.isclose(a, b, abs_tol=.05) for a, b in zip(widths, WIDTHS, strict=True))
            or not all(math.isfinite(item) and item > 0 for item in heights)
            or not math.isfinite(x) or not math.isfinite(y) or x < 4.95 or y - sum(heights) < 4.95
            or x + sum(widths) > paper[0] - 4.95 or y > paper[1] - 4.95):
        raise CadError(NATIVE_ERROR, "CATIA native revision contents or paper bounds do not match")
    return {"number": cells[1][0], "title": titles[0], "cells": cells, "anchor_mm": [x, y], "row_heights_mm": heights}


def verify_revision(plan, revision):
    if revision is None or revision["cells"] != _cells(plan) or revision["number"] != plan.title_block["revision"]:
        raise CadError(NATIVE_ERROR, "CATIA did not save the planned title and editable revision table")
