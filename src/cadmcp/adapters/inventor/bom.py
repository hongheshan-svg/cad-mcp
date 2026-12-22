"""Render native parts lists and balloons and verify their BOM associations."""
from __future__ import annotations

import math

from ...detailing import TITLE_BLOCK_H, balloon_edge_anchor
from ...errors import NATIVE_ERROR, CadError
from .adapter import DESIGN_TRACKING, MM, _items


def _part_number(bom_row, constants):
    part_numbers = {str(definition.Document.PropertySets.Item(DESIGN_TRACKING).ItemByPropId(
        constants.kPartNumberDesignTrackingProperties).Value) for definition in _items(bom_row.ComponentDefinitions)}
    if len(part_numbers) != 1 or not all(part_numbers):
        raise CadError(NATIVE_ERROR, f"Inventor BOM row has ambiguous part numbers: {part_numbers}")
    return next(iter(part_numbers))


def _columns(table, c, *, create=False):
    columns = table.PartsListColumns
    result = {}
    for index, column in enumerate(_items(columns), 1):
        kind = column.PropertyType
        if kind == c.kItemPartsListProperty:
            result["item"] = index
        elif kind == c.kQuantityPartsListProperty:
            result["qty"] = index
        elif kind == c.kFileProperty:
            group, prop_id = column.GetFilePropertyId()
            if group.upper() == DESIGN_TRACKING and prop_id == c.kPartNumberDesignTrackingProperties:
                result["part_no"] = index
    if create:
        for name, args, label in (("item", (c.kItemPartsListProperty,), "序号"),
                                  ("part_no", (c.kFileProperty, DESIGN_TRACKING, c.kPartNumberDesignTrackingProperties), "图号"),
                                  ("qty", (c.kQuantityPartsListProperty,), "数量")):
            if name not in result:
                column = columns.Add(*args)
                result[name] = columns.Count
            else:
                column = columns.Item(result[name])
            column.Title = label
    return result


def _table_records(table, c):
    columns = _columns(table, c)
    if set(columns) != {"item", "part_no", "qty"}:
        return []
    return [[str(row.Item(columns[field]).Value).strip() for field in ("item", "part_no", "qty")]
            for row in _items(table.PartsListRows) if row.Visible]


def _balloon_item(value):
    return str(value.OverrideValue or value.Value).strip()


def read_parts_lists(sheet, c):
    rows = [row for table in _items(sheet.PartsLists) for row in _table_records(table, c)]
    balloons, detached = [], 0
    for balloon in _items(sheet.Balloons):
        if not balloon.Attached:
            detached += 1
            continue
        for value in _items(balloon.BalloonValueSets):
            balloons.append({"item": _balloon_item(value), "part_no": _part_number(value.ReferencedRow.BOMRow, c)})
    return rows, balloons, detached


def _make_parts_list(sheet, view, plan, adapter):
    tg, c = adapter.app.TransientGeometry, adapter.c
    x = plan.sheet_size[0] - 5
    y = 5 + TITLE_BLOCK_H + (len(plan.bom) + 2) * 7
    table = sheet.PartsLists.Add(view, tg.CreatePoint2d(x * MM, y * MM), c.kFirstLevelComponents)
    columns = _columns(table, c, create=True)
    expected = {row["part_no"]: row for row in plan.bom}
    for row in _items(table.PartsListRows):
        if not row.Visible:
            continue
        native = [part.BOMRow for part in _items(row.ReferencedRows)]
        if len(native) != 1:
            raise CadError(NATIVE_ERROR, "Inventor parts list row does not identify one BOM item")
        part_no = _part_number(native[0], c)
        planned = expected.pop(part_no, None)
        if planned is None or native[0].ItemQuantity != planned["qty"]:
            raise CadError(NATIVE_ERROR, f"Inventor BOM quantity differs from the drawing plan for {part_no}")
        cell = row.Item(columns["item"])
        if str(cell.Value) != str(planned["item"]):
            cell.Value = str(planned["item"])
    if expected:
        raise CadError(NATIVE_ERROR, f"Inventor parts list omits {sorted(expected)}")
    return table


def _line_anchors(curves, c, instance):
    for curve in curves:
        if curve.ProjectedCurveType != c.kLineSegmentCurve2d:
            continue
        model = curve.ModelGeometry
        occurrence = getattr(model, "ContainingOccurrence", None) if model is not None else None
        if occurrence is None:
            continue
        path = occurrence.OccurrencePath
        name = path.Item(1).Name if path.Count else occurrence.Name
        if name != instance:
            continue
        for segment in _items(curve.Segments):
            if segment.Visible and not segment.HiddenLine:
                start, end = segment.StartPoint, segment.EndPoint
                yield curve, (start.X / MM, start.Y / MM), (end.X / MM, end.Y / MM)


def _place_balloon(sheet, specification, curves, adapter):
    tg, c = adapter.app.TransientGeometry, adapter.c
    instance, anchor = specification["instance"], specification["anchor"]
    candidates = [(curve, balloon_edge_anchor(start, end, anchor)) for curve, start, end in _line_anchors(curves, c, instance)]
    if not candidates:
        raise CadError(NATIVE_ERROR, f"No visible Inventor model edge for BOM balloon on {instance}")
    curve, target = min(candidates, key=lambda candidate: math.dist(candidate[1], anchor))
    intent = sheet.CreateGeometryIntent(curve, tg.CreatePoint2d(*(n * MM for n in target)))
    leader = adapter.app.TransientObjects.CreateObjectCollection()
    leader.Add(tg.CreatePoint2d(*(n * MM for n in specification["pos"])))
    leader.Add(intent)
    balloon = sheet.Balloons.Add(leader)
    values = list(_items(balloon.BalloonValueSets))
    if not balloon.Attached or len(values) != 1 or _part_number(values[0].ReferencedRow.BOMRow, c) != specification["part_no"]:
        raise CadError(NATIVE_ERROR, f"Inventor balloon points to the wrong BOM item for {instance}")
    if _balloon_item(values[0]) != str(specification["item"]):
        values[0].OverrideValue = str(specification["item"])


def draw_assembly_bom(sheet, view, plan, curves, adapter):
    if plan.bom:
        _make_parts_list(sheet, view, plan, adapter)
    for balloon in plan.balloons:
        if "pos" not in balloon:
            raise CadError(NATIVE_ERROR, f"No position in the drawing plan for BOM balloon {balloon['item']}")
        _place_balloon(sheet, balloon, curves, adapter)
