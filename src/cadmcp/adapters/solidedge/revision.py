"""Editable Solid Edge Draft revision tables and native readback."""
from __future__ import annotations

import math
from uuid import uuid4

from ...detailing import REV_COLUMNS, revision_rows, revision_table_origin
from ...errors import NATIVE_ERROR, CadError
from .adapter import MM, _items

LOWER_LEFT = 2  # TableAnchorPoint.igLowerLeft
HEADER = 0  # TitlePosition.igHeader
HEADERS = [label for label, _ in REV_COLUMNS]
ROW_KEYS = ("rev", "description", "date", "by")
TOLERANCE_MM = 0.025


def _position(plan, row_count):
    x, y = revision_table_origin(plan)
    if x >= 5:
        return (x, y), 7.0, plan.sheet_size[1] - 5
    # The portrait A4 title starts too far left for a table alongside it.
    # Put the table under the last title line (28 mm above the lower edge).
    return (10.0, y), min(7.0, 21.0 / (row_count + 1)), 27.0


def _owned_table(doc, layer):
    matches = [table for table in _items(doc.Tables) if any(page.Layer == layer for page in _items(table.Pages))]
    if len(matches) != 1 or matches[0].Pages.Count != 1:
        raise CadError(NATIVE_ERROR, f"Solid Edge did not find one native revision table on layer {layer!r}")
    return matches[0]


def _resize(collection, size):
    while collection.Count < size:
        count = collection.Count
        collection.Add(max(1, count), bool(count))
        if collection.Count != count + 1:
            raise CadError(NATIVE_ERROR, "Solid Edge did not add a revision table row or column")
    for index in range(collection.Count, size, -1):
        collection.Item(index).Delete()


def _value(text):
    return str(text or "").replace("\r\n", "\n")


def write_table(doc, sheet, plan, previous=None):
    rows = [[_value(row.get(key)) for key in ROW_KEYS] for row in revision_rows(plan)]
    if not rows:
        return None
    origin, height, ceiling = _position(plan, len(rows))
    if previous is None:
        layer = f"CADMCP Rev {uuid4().hex[:16]}"
        sheet.Layers.Add(layer)
        table = doc.Tables.Add()
    else:
        layer = previous["layer"]
        table = _owned_table(doc, layer)

    table.CreateNewSheetsForTable = table.FillEndOfTableWithBlankRows = False
    table.WrapDataCellsToNewRow = table.ReverseDisplayOrder = False
    table.ShowColumnHeader = True
    table.NumberOfHeaderRows = 1
    table.ColumnHeaderPosition = HEADER
    table.AnchorPoint = LOWER_LEFT
    table.HeaderFixedRowHeight = table.DataFixedRowHeight = height * MM
    for title in list(_items(table.Titles)):
        title.Delete()
    _resize(table.Columns, len(REV_COLUMNS))
    _resize(table.Rows, len(rows))
    for column, (label, width) in zip(_items(table.Columns), REV_COLUMNS, strict=True):
        column.Show = column.DataFitToWidth = True
        column.CurrentHeaderRow = 1
        column.HeaderRowValue = label
        column.Width = width * MM
        column.PropertyText = ""
    table.Update()
    for row_index, values in enumerate(rows, 1):
        table.Rows.Item(row_index).HideRow = False
        for column_index, value in enumerate(values, 1):
            cell = table.Cell(row_index, column_index)
            cell.AllowCellOverrides = True
            cell.value = value
    table.Update()
    if table.Pages.Count != 1:
        raise CadError(NATIVE_ERROR, "Solid Edge revision table must fit on one page")
    page = table.Pages.Item(1)
    page.Sheet = sheet.Name
    page.Layer = layer
    table.SetOrigin(*(coordinate * MM for coordinate in origin))
    return {"layer": layer, "sheet": sheet.Name, "rows": rows, "origin": origin,
            "ceiling": ceiling, "right_edge": plan.sheet_size[0] - 5}


def read_table(adapter, doc, contract):
    if contract is None:
        return [], False
    table = _owned_table(doc, contract["layer"])
    page = table.Pages.Item(1)
    origin = [value / MM for value in adapter.com.values(page, "GetOrigin", sizes=(0, 0))]
    columns = list(_items(table.Columns))
    rows = list(_items(table.Rows))
    header = [column.HeaderRowValue for column in columns if column.Show]
    if (not table.ShowColumnHeader or table.NumberOfHeaderRows != 1 or table.ColumnHeaderPosition != HEADER
            or table.ReverseDisplayOrder or table.AnchorPoint != LOWER_LEFT or page.Sheet != contract["sheet"]
            or math.dist(origin, contract["origin"]) > TOLERANCE_MM
            or not 0 < page.Height / MM <= contract["ceiling"] - origin[1] + TOLERANCE_MM
            or not 0 < page.Width / MM <= contract["right_edge"] - origin[0] + TOLERANCE_MM
            or header != HEADERS or len(columns) != len(header) or any(row.HideRow for row in rows)
            or any(not math.isclose(column.Width / MM, width, abs_tol=TOLERANCE_MM)
                   for column, (_, width) in zip(columns, REV_COLUMNS))):
        raise CadError(NATIVE_ERROR, "Solid Edge native revision table layout did not persist")
    cells = [[table.Cell(row.Index, column.Index) for column in columns] for row in rows]
    values = [[_value(cell.value) for cell in row] for row in cells]
    if values != contract["rows"] or not all(cell.AllowCellOverrides for row in cells for cell in row):
        raise CadError(NATIVE_ERROR, "Solid Edge native revision table contents or editability did not persist")
    return [header, *values], True


def other_tables(doc, contract):
    own_layer = contract["layer"] if contract else None
    tables = []
    for table in _items(doc.Tables):
        pages = [(page.Sheet, page.Layer) for page in _items(table.Pages)]
        if own_layer is not None and any(layer == own_layer for _, layer in pages):
            continue
        columns = list(_items(table.Columns))
        tables.append({
            "pages": pages,
            "headers": [column.HeaderRowValue for column in columns],
            "titles": [_value(title.value) for title in _items(table.Titles)],
            "rows": [[_value(table.Cell(row.Index, column.Index).value) for column in columns]
                     for row in _items(table.Rows)],
        })
    return tables
