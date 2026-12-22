"""Find and verify space for native tables on a saved SolidWorks sheet."""
from __future__ import annotations

import math
from dataclasses import dataclass

from ...detailing import _box_hit, text_width
from ...drawing_quality import rectangular_sheet_frame
from .executor import MM, OpFailed

FRAME = 5 * MM
CLEARANCE = 2 * MM
Box = tuple[float, float, float, float]


@dataclass(frozen=True)
class PageSpace:
    width: float
    height: float
    obstacles: tuple[Box, ...]
    frame_left: float = FRAME
    title_reserve: Box | None = None

    def contains(self, box):
        x0, y0, x1, y1 = box
        epsilon = 1e-9
        return (self.frame_left - epsilon <= x0 < x1 <= self.width - FRAME + epsilon
                and FRAME - epsilon <= y0 < y1 <= self.height - FRAME + epsilon
                and not any(_box_hit(box, other) > 1e-12 for other in self.obstacles))

    def place(self, preferred, width, height, *, label):
        max_x, max_y = self.width - FRAME - width, self.height - FRAME - height
        xs = {self.frame_left, max_x, preferred[0]}
        ys = {FRAME, max_y, preferred[1]}
        search_edges = (*self.obstacles, self.title_reserve) if self.title_reserve else self.obstacles
        for left, bottom, right, top in search_edges:
            xs.update((right, left - width))
            ys.update((top, bottom - height))
        candidates = ((x, y, x + width, y + height) for x in xs for y in ys)
        fitting = [box for box in candidates if self.contains(box)]
        if not fitting:
            raise OpFailed(f"SolidWorks has no free space for the {label} on the original sheet")
        if self.title_reserve:
            clear_of_title = [box for box in fitting if _box_hit(box, self.title_reserve) <= 1e-12]
            fitting = clear_of_title or fitting
        return min(fitting, key=lambda box: (math.dist(box[:2], preferred), -box[0], box[1]))


def _box(values, label):
    coords = tuple(values or ())
    if (len(coords) != 4 or not all(math.isfinite(value) for value in coords)
            or coords[0] >= coords[2] or coords[1] >= coords[3]):
        raise OpFailed(f"SolidWorks could not measure {label} for table placement")
    return coords


def table_size(table):
    width = sum(table.GetColumnWidth(i) for i in range(table.TotalColumnCount) if not table.ColumnHidden(i))
    height = sum(table.GetRowHeight(i) for i in range(table.TotalRowCount) if not table.RowHidden(i))
    _box((0., 0., width, height), "table size")
    return width, height


def table_box(ex, table):
    x, y, _ = table.GetAnnotation().GetPosition()
    anchor = table.AnchorType
    anchors = {ex._k("swBOMConfigurationAnchor_TopLeft", 1): (False, True),
               ex._k("swBOMConfigurationAnchor_TopRight", 2): (True, True),
               ex._k("swBOMConfigurationAnchor_BottomLeft", 3): (False, False),
               ex._k("swBOMConfigurationAnchor_BottomRight", 4): (True, False)}
    if anchor not in anchors:
        raise OpFailed("SolidWorks could not identify the table anchor for placement")
    right, top = anchors[anchor]
    width, height = table_size(table)
    x0, y0 = x - width if right else x, y - height if top else y
    return _box((x0, y0, x0 + width, y0 + height), "table bounds")


def bom_tables(ex, sheet):
    for view in sheet:
        for table in view.GetTableAnnotations() or ():
            if table.Type == ex._k("swTableAnnotation_BillOfMaterials", 2):
                yield view, table


def bom_print_cells(table, bounds_mm):
    from .bom import bom_column_field

    style, count = table.GetHeaderStyle(), table.GetHeaderCount()
    if style not in (1, 2) or count != 1:
        raise OpFailed("BOM cell measurement requires one displayed top or bottom header")
    if table.GetSplitInformation(0, 0, 0, 0)[0] != 0:
        raise OpFailed("BOM cell measurement could not register the rows of a split table")
    header = 0 if style == 1 else table.TotalRowCount - 1
    if table.RowHidden(header):
        raise OpFailed("BOM cell measurement requires a visible header")
    left, _, _, top = bounds_mm
    columns = []
    for column in range(table.TotalColumnCount):
        if table.ColumnHidden(column):
            continue
        right = left + table.GetColumnWidth(column) / MM
        field = bom_column_field(str(table.DisplayedText2(header, column, False)))
        if field:
            columns.append((column, field, left, right))
        left = right
    if not columns:
        raise OpFailed("BOM cell measurement found no recognized columns")
    item_columns = [column for column, field, _, _ in columns if field == "item"]
    cells = []
    for row in range(table.TotalRowCount):
        if table.RowHidden(row):
            continue
        bottom = top - table.GetRowHeight(row) / MM
        item = str(table.DisplayedText2(row, item_columns[0], False)).strip() if len(item_columns) == 1 and row != header else None
        for column, field, x0, x1 in columns:
            cells.append({"row": row + 1, "column": column + 1, "item": item, "field": field, "header": row == header,
                          "bounds_mm": list(_box((x0, bottom, x1, top), "BOM cell")),
                          "expected": str(table.DisplayedText2(row, column, False) or "").strip()})
        top = bottom
    return cells


def bom_table_layout(ex, table, page, view):
    layout = {"page": page, "view": view.Name}
    com_error = getattr(getattr(ex, "pythoncom", None), "com_error", OSError)
    try:
        annotation = ex._qi(table.GetAnnotation(), "Annotation")
        if annotation is None:
            raise OpFailed("SolidWorks did not expose the BOM table annotation")
        if not ex._native_annotation_visible(annotation):
            return None
        layout["bounds_mm"] = [value / MM for value in table_box(ex, table)]
    except (AttributeError, TypeError, ValueError, OpFailed, com_error) as error:
        return {**layout, "measurement_error": str(error)}
    try:
        layout["cells"] = bom_print_cells(ex._qi(table, "ITableAnnotation"), layout["bounds_mm"])
    except (AttributeError, IndexError, TypeError, ValueError, OpFailed, com_error) as error:
        layout["cell_measurement_error"] = str(error)
    return layout


def _sheet_format_lines(ex, sheet):
    sketch = ex._qi(sheet.GetTemplateSketch(), "Sketch")
    if sketch is None:
        return
    for raw in sketch.GetSketchSegments() or ():
        segment = ex._qi(raw, "SketchSegment")
        if segment.ConstructionGeometry or segment.GetType() != ex._k("swSketchLINE", 0):
            continue
        line = ex._qi(segment, "SketchLine")
        start = ex._qi(line.GetStartPoint2(), "SketchPoint")
        end = ex._qi(line.GetEndPoint2(), "SketchPoint")
        if start is None or end is None:
            raise OpFailed("SolidWorks could not measure a sheet-format line for table placement")
        yield min(start.X, end.X), min(start.Y, end.Y), max(start.X, end.X), max(start.Y, end.Y)


def sheet_frame_left_mm(lines, width_mm, height_mm):
    bounds = rectangular_sheet_frame((tuple(value / MM for value in line) for line in lines), (width_mm, height_mm))
    return round(bounds[0], 3) if bounds is not None else None


def _bom_right_limit(lines, frame, bounds):
    """Allow for short sheet-format centre marks protruding through the right border."""
    left, _, right, _ = frame
    _, bottom, _, top = bounds
    limit = right
    for x0, y0, x1, y1 in lines:
        if (abs(y1-y0) <= .05 and bottom-.05 <= y0 <= top+.05
                and left < x0 < right-.05 and x1 >= right-.05 and x1-x0 < (right-left)/4):
            limit = min(limit, x0-1.5)
    return limit


def fit_bom_to_sheet_frame(ex, table):
    sheet = ex._qi(ex.model, "DrawingDoc").GetCurrentSheet()
    _, width, height = sheet.GetSize()
    lines = [tuple(value / MM for value in line) for line in _sheet_format_lines(ex, sheet)]
    frame = rectangular_sheet_frame(lines, (width / MM, height / MM))
    if frame is None:
        return None
    left, bottom, right, top = (value * MM for value in frame)
    x0, y0, x1, y1 = table_box(ex, table)
    limit = _bom_right_limit(lines, frame, (x0/MM, y0/MM, x1/MM, y1/MM))*MM
    if x1 > limit + .05 * MM:
        if x0 - (x1 - limit) - .5 * MM < left - .05 * MM:
            raise OpFailed("SolidWorks BOM cannot clear the sheet frame marks")
        annotation = table.GetAnnotation()
        x, y, z = annotation.GetPosition()
        table.Anchored = False
        if not annotation.SetPosition2(x - (x1 - limit) - .5 * MM, y, z):
            raise OpFailed("SolidWorks could not move the BOM inside the sheet frame")
        x0, y0, x1, y1 = table_box(ex, table)
    epsilon = .05 * MM
    if not (left - epsilon <= x0 < x1 <= limit + epsilon and bottom - epsilon <= y0 < y1 <= top + epsilon):
        raise OpFailed("SolidWorks BOM table extends outside the measured sheet frame")
    return {"frame_mm": list(frame), "bounds_mm": [value / MM for value in (x0, y0, x1, y1)]}


def _general_surface_finish_boxes(ex, sheet_view):
    first = getattr(sheet_view, "GetFirstSFSymbol", None)
    mark = ex._qi(first(), "SFSymbol") if callable(first) else None
    while mark is not None:
        legend = mark.GetText(ex._k("swSFSymbolMaterialRemovalAllowance", 1))
        if legend == "其余" and ex._native_annotation_visible(mark.GetAnnotation()):
            points = []
            for i in range(mark.GetLineCount()):
                line = mark.GetLineAtIndex(i)
                points.extend((line[1:3], line[4:6]))
            for i in range(mark.GetTextCount()):
                x, y, _ = mark.GetTextPositionAtIndex(i)
                height = mark.GetTextHeightAtIndex(i)
                points.extend(((x, y), (x + text_width(mark.GetTextAtIndex(i), height), y + height)))
            if not points:
                raise OpFailed("SolidWorks could not measure the general surface finish for table placement")
            xs, ys = zip(*points, strict=True)
            yield _box((min(xs), min(ys), max(xs), max(ys)), "general surface finish")
        mark = ex._qi(mark.GetNext(), "SFSymbol")


def read(ex, sheet_views, *, frame_left=FRAME, exclude_table_type=None, include_frame=False, exclude_view_outline=None):
    drawing = ex._qi(ex.model, "DrawingDoc")
    sheet = drawing.GetCurrentSheet()
    _, width, height = sheet.GetSize()
    _box((0., 0., width, height), "sheet size")
    # Prefer the preview's title clearance. When the drawing exposes its frame
    # and title grid, their measured extents determine where a table can fit.
    title = (max(FRAME, width - FRAME - 180 * MM), FRAME, width - FRAME, FRAME + 56 * MM)
    frame = list(_sheet_format_lines(ex, sheet)) if include_frame else []
    boxes = frame or [title]
    for index, view in enumerate(sheet_views):
        if index and view.Name != exclude_view_outline:
            boxes.append(_box(view.GetOutline(), f"view {view.Name}"))
        if index == 0:
            boxes.extend(_general_surface_finish_boxes(ex, view))
        note = view.GetFirstNote()
        while note is not None:
            if (note.GetText() or "").strip() and ex._native_annotation_visible(note.GetAnnotation()):
                extent = note.GetExtent() or ()
                if len(extent) != 6:
                    raise OpFailed("SolidWorks could not measure an existing note for table placement")
                x0, y0, x1, y1 = extent[0], extent[1], extent[3], extent[4]
                # Linked title-block values can report a zero-width box during a property update.
                inside_title = title[0] <= x0 <= x1 <= title[2] and title[1] <= y0 <= y1 <= title[3]
                if not inside_title or (frame and x0 < x1 and y0 < y1):
                    boxes.append(_box((x0, y0, x1, y1), "drawing note"))
            note = note.GetNext()
        for table in view.GetTableAnnotations() or ():
            if exclude_table_type is not None and table.Type == exclude_table_type:
                continue
            if ex._native_annotation_visible(table.GetAnnotation()):
                boxes.append(table_box(ex, table))
    x0, y0, x1, y1 = title
    reserve = (x0 - CLEARANCE, y0 - CLEARANCE, x1 + CLEARANCE, y1 + CLEARANCE) if frame else None
    return PageSpace(width, height, tuple((x0 - CLEARANCE, y0 - CLEARANCE, x1 + CLEARANCE, y1 + CLEARANCE)
                                         for x0, y0, x1, y1 in boxes), frame_left, reserve)
