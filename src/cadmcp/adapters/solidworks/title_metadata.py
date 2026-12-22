"""Bind drawing properties to their native title-block cells."""

import json

from ...learn.production_titles import quantity_cell, title_block_hint
from .executor import MM, OpFailed, drawing_sheets_in_order, view_notes
from .table_layout import _sheet_format_lines
from .title_treatment import _cell_at


FIELDS = ("Project", "Quantity")
_PROPERTY = "CADMCP_TITLE_METADATA"


def _sheet_notes(ex, view, links=None):
    for note in view_notes(ex, view):
        # Only replay can skip unrelated labels. When recording new cells we
        # still need every neighbour, including plain text such as units.
        link = (note.PropertyLinkedText or "") if links is not None else None
        if links is not None and link not in links:
            continue
        annotation = ex._qi(note.GetAnnotation(), "Annotation")
        if ex._native_annotation_visible(annotation):
            point = annotation.GetPosition()
            if point and len(point) == 3:
                if link is None:
                    link = note.PropertyLinkedText or ""
                yield annotation.GetName(), link, (note.GetText() or "").strip(), point[:2]


def _inside(point, cell):
    x, y = point
    left, bottom, right, top = cell
    return left < x < right and bottom < y < top


def _quantity_target(lines, notes):
    descriptions = [point for link, point in notes if link == '$PRP:"Description"']
    if len(descriptions) != 1 or any(link == '$PRP:"Quantity"' for link, _ in notes):
        raise OpFailed("Expected one GB description and no existing quantity field")
    x, y = descriptions[0]
    left, bottom, right, top = _cell_at(lines, x, y)
    template = quantity_cell()
    width, height = template.name_cell_mm
    above = template.cell_height_mm
    cell = _cell_at(lines, (left + right) / 2, top + above / 2 * MM)
    if (abs((top - bottom) / MM - height) > .05 or abs((right - left) / MM - width) > .05
            or any(abs(a - b) > .05 * MM for a, b in zip(cell, (left, top, right, top + above * MM)))):
        raise OpFailed(f"GB quantity cell is not the expected {width:g} x {above:g} mm cell above the description"
                       + title_block_hint("quantity"))
    if any(_inside(point, cell) for _, point in notes):
        raise OpFailed("GB quantity cell is occupied")
    return cell


def insert_gb_quantity(ex, value):
    """Use the blank cell in this new drawing only. Never write the shared format."""
    from .sheet_format import set_font

    model = ex.model
    drawing = ex._qi(model, "DrawingDoc")
    if len(drawing.GetSheetNames() or ()) != 1:
        raise OpFailed("GB quantity placement requires a single sheet")
    lines = list(_sheet_format_lines(ex, drawing.GetCurrentSheet()))
    model.ClearSelection2(True)
    model.EditTemplate()
    try:
        notes = []
        for note in view_notes(ex, ex._qi(drawing.GetFirstView(), "View")):
            point = ex._qi(note.GetAnnotation(), "Annotation").GetPosition()
            if not point:
                raise OpFailed("Cannot confirm GB title note position")
            notes.append((note.PropertyLinkedText, point[:2]))
        left, bottom, _, _ = _quantity_target(lines, notes)
        template = quantity_cell()
        for offset, text in zip(template.text_x_mm, ("单台用量", '$PRP:"Quantity"', "pcs")):
            model.ClearSelection2(True)
            note = model.InsertNote(text)
            if note is None:
                raise OpFailed("Cannot add the GB quantity note")
            annotation = ex._qi(note.GetAnnotation(), "Annotation")
            set_font(ex, annotation, 3 * MM)
            if not annotation.SetPosition2(left + offset * MM, bottom + template.text_y_mm * MM, 0) or annotation.GetLeaderCount():
                raise OpFailed("Cannot place the GB quantity note")
            if text.startswith("$") and note.GetText().strip() != value:
                raise OpFailed("GB quantity did not resolve to the specified value")
    finally:
        model.ClearSelection2(True)
        model.EditSheet()


def _record(ex, drawing, sheet, expected):
    links = {f'$PRP:"{field}"': (field, value) for field, value in expected.items()}
    if material := expected.get("Material"):
        # Keep embedded formats linked to the referenced model. Reopening
        # checks the resolved note and the drawing property independently.
        for key in ("材料", "Material", "SW-Material"):
            links[f'$PRPSHEET:"{key}"'] = ("Material", material)
    notes = list(_sheet_notes(ex, ex._qi(drawing.GetFirstView(), "View")))
    linked = [note for note in notes if note[1] in links]
    if expected.get("Revision") and getattr(ex, "require_revision_link", False):
        if sum(links[note[1]][0] == "Revision" for note in linked) != 1:
            raise OpFailed(f"SolidWorks sheet {sheet!r} requires exactly one visible Revision link")
    if expected.get("DrawnBy") == "AI" and not any(links[note[1]][0] in {"DrawnBy", "DesignedBy"} for note in linked):
        raise OpFailed(f"SolidWorks sheet {sheet!r} is missing the AI designer link")
    if not linked:
        return []
    lines = list(_sheet_format_lines(ex, drawing.GetCurrentSheet()))
    records = []
    for name, link, value, point in linked:
        field, required = links[link]
        if value != required:
            raise OpFailed(f"SolidWorks title block {field} does not resolve to {required!r}")
        bounds = _cell_at(lines, *point)
        printed = [(point, value)]
        for other, expression, text, anchor in notes:
            if other == name or not text or not _inside(anchor, bounds):
                continue
            if expression not in ("", text):
                raise OpFailed(f"SolidWorks title block {field} shares its cell with linked note {other!r}")
            printed.append((anchor, text))
        records.append({"sheet": sheet, "name": name, "property": field, "link": link, "native_value": value,
                        "text": " ".join(text for _, text in sorted(printed)),
                        "bounds_mm": [round(number / MM, 5) for number in bounds]})
    return records


def _collect(ex, expected):
    drawing = ex._qi(ex.model, "DrawingDoc")
    original = drawing.GetCurrentSheet().GetName()
    records = []
    try:
        for sheet in drawing.GetSheetNames() or ():
            if drawing.GetCurrentSheet().GetName() != sheet and not drawing.ActivateSheet(sheet):
                raise OpFailed(f"SolidWorks could not activate sheet {sheet!r} to check its title block")
            records.extend(_record(ex, drawing, sheet, expected))
    finally:
        if drawing.GetCurrentSheet().GetName() != original and not drawing.ActivateSheet(original):
            raise OpFailed(f"SolidWorks could not restore sheet {original!r} after checking its title block")
    if expected.get("DrawnBy") == "AI" and not records:
        raise OpFailed("SolidWorks did not record any AI designer cells")
    return records


def _save(ex, records):
    if records:
        ex.op_set_custom_properties({_PROPERTY: json.dumps(records, ensure_ascii=False, separators=(",", ":"))})


def record(ex, expected):
    records = _collect(ex, expected)
    _save(ex, records)
    return records


def restamp_revision(ex, previous, revision):
    """Refresh only previously verified revision cells, retaining labels from the sheet."""
    def identity(row):
        return row["sheet"], row["name"], row["link"], tuple(row["bounds_mm"])

    tracked = [row for row in previous if row["property"] == "Revision"]
    if not tracked:
        return
    fresh = _collect(ex, {"Revision": revision})
    by_cell = {identity(row): row for row in fresh}
    if len(fresh) != len(tracked) or len(by_cell) != len(fresh) or set(by_cell) != set(map(identity, tracked)):
        raise OpFailed("SolidWorks changed the linked Revision cells while stamping")
    _save(ex, [by_cell[identity(row)] if row["property"] == "Revision" else
               {k: v for k, v in row.items() if k != "page"} for row in previous])


def read(ex, *, sheets=None):
    extension = getattr(ex.model, "Extension", None)
    if extension is None:
        return []
    properties = extension.CustomPropertyManager("")
    names = set(properties.GetNames() or ())
    ai = all(field in names and properties.Get6(field, False)[1] == "AI" for field in ("DesignedBy", "DrawnBy"))
    if _PROPERTY not in names:
        if ai:
            raise OpFailed("SolidWorks lost the AI designer cell records")
        return []
    records = json.loads(properties.Get6(_PROPERTY, False)[1])
    drawing = ex._qi(ex.model, "DrawingDoc")
    links = {row["link"] for row in records}
    pages = {name: (number, list(_sheet_notes(ex, views[0], links)))
             for number, (name, views) in enumerate(drawing_sheets_in_order(drawing, view_groups=sheets), 1)}
    evidence = []
    for row in records:
        page, notes = pages.get(row["sheet"], (None, ()))
        link, value, field = row["link"], row["native_value"], row["property"]
        bounds = tuple(coordinate * MM for coordinate in row["bounds_mm"])
        matches = [point for name, expression, text, point in notes
                   if (name, expression, text) == (row["name"], link, value) and _inside(point, bounds)]
        if len(matches) != 1 or (properties.Get6(field, False)[1] or "").strip() != value:
            raise OpFailed(f"SolidWorks lost the linked title block {field} on sheet {row['sheet']!r}")
        evidence.append({**row, "page": page})
    if ai:
        covered = {r["sheet"] for r in evidence if r["property"] in {"DesignedBy", "DrawnBy"}
                   and r["native_value"] == "AI" and r["link"] == f'$PRP:"{r["property"]}"'}
        if not pages or covered != set(pages):
            raise OpFailed("SolidWorks lost an AI designer cell on one or more sheets")
    return evidence
