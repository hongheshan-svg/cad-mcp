"""Fit and read the linked surface treatment in a configured title block."""

import json

from .executor import MM, OpFailed, drawing_sheets_in_order, view_notes
from .sheet_format import CELL_INSET, FIT_TOLERANCE, set_font
from .table_layout import _sheet_format_lines


_LINKS = {"drawing": '$PRP:"SurfaceTreatment"', "model": '$PRPSHEET:"SurfaceTreatment"'}
_PROPERTY = "CADMCP_TITLE_TREATMENT"
_ROW_INSET = .2 * MM


def _linked_notes(ex, view):
    for note in view_notes(ex, view):
        if note.PropertyLinkedText in _LINKS.values():
            yield note


def _cell_at(lines, x, y):
    vertical = [x0 for x0, y0, x1, y1 in lines if x1 - x0 < FIT_TOLERANCE and y0 < y < y1]
    horizontal = [y0 for x0, y0, x1, y1 in lines if y1 - y0 < FIT_TOLERANCE and x0 < x < x1]
    left = max((v for v in vertical if v < x), default=x)
    right = min((v for v in vertical if v > x), default=x)
    bottom = max((v for v in horizontal if v < y), default=y)
    top = min((v for v in horizontal if v > y), default=y)
    if (left == x or right == x or bottom == y or top == y
            or right - left <= 2 * CELL_INSET or top - bottom <= 2 * _ROW_INSET):
        raise OpFailed("SolidWorks could not measure the linked title-block cell")
    return left, bottom, right, top


def _extent(note):
    box = note.GetExtent() or ()
    if len(box) != 6 or not (box[0] < box[3] and box[1] < box[4]):
        raise OpFailed("SolidWorks could not measure the linked surface treatment text")
    return box[0], box[1], box[3], box[4]


def _inner(cell):
    left, bottom, right, top = cell
    return left + CELL_INSET, bottom + _ROW_INSET, right - CELL_INSET, top - _ROW_INSET


def _fits(extent, inner):
    x0, y0, x1, y1 = extent
    left, bottom, right, top = inner
    return (left - FIT_TOLERANCE <= x0 < x1 <= right + FIT_TOLERANCE
            and bottom - FIT_TOLERANCE <= y0 < y1 <= top + FIT_TOLERANCE)


def _fit(ex, note, annotation, cell):
    inner = _inner(cell)
    left, bottom, right, top = inner
    for _ in range(3):
        extent = _extent(note)
        x0, y0, x1, y1 = extent
        height = annotation.GetTextFormat(0).CharHeight
        ratio = min((right - left) / (x1 - x0), (top - bottom) / (y1 - y0), 1.35 * height / (y1 - y0))
        if ratio >= 1:
            break
        candidate = .96 * height * ratio
        if candidate < 1.8 * MM:
            raise OpFailed("Surface treatment is too long for the title cell at a readable size")
        set_font(ex, annotation, candidate)
        ex.model.GraphicsRedraw2()
    extent = _extent(note)
    if not _fits(extent, inner):
        x0, y0, x1, y1 = extent
        x, y, z = annotation.GetPosition()
        if not annotation.SetPosition2(x + (left + right - x0 - x1) / 2,
                                       y + (bottom + top - y0 - y1) / 2, z):
            raise OpFailed("SolidWorks could not center the linked surface treatment")
        ex.model.GraphicsRedraw2()


def _measure(note, annotation, record):
    left, bottom, right, top = cell = tuple(value * MM for value in record["bounds_mm"])
    extent = _extent(note)
    link = _LINKS[record["scope"]]
    if (note.PropertyLinkedText != link or note.GetText().strip() != record["text"]
            or not _fits(extent, _inner(cell))
            or extent[3] - extent[1] > 1.5 * annotation.GetTextFormat(0).CharHeight):
        raise OpFailed(f"SolidWorks surface treatment does not match its linked title cell {record['name']!r}")
    x0, y0, x1, y1 = extent
    return {**record, "link": link, "text_extent_mm": [round(value / MM, 4) for value in extent],
            "minimum_clearance_mm": round(min(x0 - left, y0 - bottom, right - x1, top - y1) / MM, 4)}


def fit(ex, expected):
    model = ex.model
    drawing = ex._qi(model, "DrawingDoc")
    sheet = drawing.GetCurrentSheet()
    records = []
    model.EditTemplate()
    try:
        notes = list(_linked_notes(ex, model.GetFirstView()))
        if not notes:
            return []
        lines = list(_sheet_format_lines(ex, sheet))
        for note in notes:
            if note.GetText().strip() != expected:
                raise OpFailed("SolidWorks title-block treatment did not resolve to the specified property")
            annotation = ex._qi(note.GetAnnotation(), "Annotation")
            x, y, _ = annotation.GetPosition()
            cell = _cell_at(lines, x, y)
            _fit(ex, note, annotation, cell)
            scope = next(scope for scope, link in _LINKS.items() if note.PropertyLinkedText == link)
            record = {"sheet": sheet.GetName(), "name": annotation.GetName(), "scope": scope,
                      "text": expected, "bounds_mm": [round(value / MM, 5) for value in cell]}
            _measure(note, annotation, record)
            records.append(record)
    finally:
        model.EditSheet()
    ex.op_set_custom_properties({_PROPERTY: json.dumps(records, ensure_ascii=False, separators=(",", ":"))})
    return records


def read(ex, *, sheets=None):
    extension = getattr(ex.model, "Extension", None)
    if extension is None:
        return []
    properties = extension.CustomPropertyManager("")
    if _PROPERTY not in (properties.GetNames() or ()):
        return []
    # The evaluated property may expand literal SolidWorks property tokens inside the stored text.
    records = json.loads(properties.Get6(_PROPERTY, False)[1])
    drawing = ex._qi(ex.model, "DrawingDoc")
    locations = {name: (page, group[0])
                 for page, (name, group) in enumerate(drawing_sheets_in_order(drawing, view_groups=sheets), 1)}
    evidence = []
    for record in records:
        page, view = locations.get(record["sheet"], (None, None))
        candidates = _linked_notes(ex, view) if view is not None else ()
        for note in candidates:
            annotation = ex._qi(note.GetAnnotation(), "Annotation")
            if annotation.GetName() == record["name"]:
                evidence.append({"page": page, **_measure(note, annotation, record)})
                break
        else:
            raise OpFailed(f"SolidWorks drawing lost its linked surface treatment note {record['name']!r}")
    return evidence
