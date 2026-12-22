"""Write release history to SolidWorks' editable native revision table."""
from __future__ import annotations

from pathlib import Path

from ...detailing import REV_W, revision_rows, revision_table_origin
from . import table_layout
from .executor import MM, OpFailed
from .sheet_format import CJK_PDF_FONT

_FIELDS = {302: "rev", 303: "description", 304: "date", 305: "by"}


def _sheet(ex):
    drawing = ex._qi(ex.model, "DrawingDoc")
    names = drawing.GetSheetNames() or ()
    if not names or not drawing.ActivateSheet(names[0]):
        raise OpFailed("could not activate the primary SolidWorks drawing sheet")
    return drawing.GetCurrentSheet()


def _page_space(ex, frame_left_mm):
    sheets = ex._qi(ex.model, "DrawingDoc").GetViews() or ()
    if not sheets or not sheets[0]:
        raise OpFailed("SolidWorks could not read the primary drawing sheet for revision table placement")
    return table_layout.read(ex, sheets[0], frame_left=frame_left_mm * MM,
                             exclude_table_type=ex._k("swTableAnnotation_RevisionBlock", 3), include_frame=True)


def _columns(table):
    found = {}
    for index in range(table.TotalColumnCount):
        field = _FIELDS.get(table.GetColumnType2(index, True))
        if field is not None and not table.ColumnHidden(index):
            if field in found:
                raise OpFailed(f"duplicate SolidWorks revision table column {field}")
            found[field] = index
    if found.keys() != set(_FIELDS.values()):
        raise OpFailed("SolidWorks revision table requires visible revision, description, date and approval columns")
    return found


def _row_index(table, revision_column):
    count = table.TotalRowCount
    header_count = table.GetHeaderCount()
    header_style = table.GetHeaderStyle()
    start, end = (header_count, count) if header_style == 1 else (0, count - header_count if header_style == 2 else count)
    by_revision = {}
    for index in range(start, end):
        label = str(table.DisplayedText2(index, revision_column, True)).strip()
        if label:
            if label in by_revision:
                raise OpFailed(f"duplicate SolidWorks revision table row {label}")
            by_revision[label] = index
    return by_revision


def set_localized_cell_fonts(ex, table):
    """Keep the standard revision template's Chinese cells printable in SolidWorks PDF."""
    for row in range(table.TotalRowCount):
        if table.RowHidden(row):
            continue
        for column in range(table.TotalColumnCount):
            if table.ColumnHidden(column):
                continue
            text = str(table.DisplayedText2(row, column, True))
            if not any("\u4e00" <= char <= "\u9fff" for char in text):
                continue
            fmt = ex._qi(table.GetCellTextFormat(row, column), "TextFormat")
            if str(fmt.TypeFaceName).casefold() != "century gothic":
                continue
            fmt.TypeFaceName = CJK_PDF_FONT
            if not table.SetCellTextFormat(row, column, False, fmt):
                raise OpFailed(f"SolidWorks could not set the font of revision table cell {row + 1}/{column + 1}")


def write_table(ex, sheet, origin, rows):
    revision = sheet.RevisionTable
    if revision is None:
        x, y = (coordinate * MM for coordinate in origin)
        template = ex.templates.get("revision_table", "")
        if not template:
            program = Path(ex.sw.GetExecutablePath())
            install = program.parent if program.suffix.casefold() == ".exe" else program
            standard = install / "lang" / "english" / "standard revision block.sldrevtbt"
            if standard.is_file():
                template = str(standard)
        revision = sheet.InsertRevisionTable2(False, x, y, ex._k("swBOMConfigurationAnchor_BottomLeft", 3),
                                              template, ex._k("swRevisionTable_CircleSymbol", 1), False)
    if revision is None:
        raise OpFailed("could not create a SolidWorks revision table")
    table = ex._qi(revision, "ITableAnnotation")
    columns = _columns(table)
    inserted = []
    for row in rows:
        label = row["rev"]
        existing = _row_index(table, columns["rev"])
        index = existing.get(label)
        if index is None:
            revision_id = revision.AddRevision(label)
            index = revision.GetRowNumberForId(revision_id)
            inserted.append(label)
        if index < 0 or table.RowHidden(index):
            raise OpFailed(f"SolidWorks revision row {label} is missing or hidden")
        for field in ("description", "date", "by"):
            value = str(row.get(field, ""))
            if str(table.DisplayedText2(index, columns[field], True)) != value:
                ex._set_cell(table, index, columns[field], value, include_hidden=True)
    set_localized_cell_fonts(ex, table)
    count = _verify_rows(ex, sheet, rows)
    positions = _row_index(table, columns["rev"])
    return count, [positions[label] for label in inserted]


def _verify_rows(ex, sheet, rows):
    if sheet.RevisionTable is None:
        raise OpFailed("SolidWorks drawing lost the native revision table")
    table = ex._qi(sheet.RevisionTable, "ITableAnnotation")
    if not ex._native_annotation_visible(table.GetAnnotation()):
        raise OpFailed("SolidWorks drawing revision table is hidden")
    columns = _columns(table)
    by_revision = _row_index(table, columns["rev"])
    for row in rows:
        index = by_revision.get(row["rev"])
        if index is None or table.RowHidden(index) or any(
            str(table.DisplayedText2(index, column, True)).replace("\r\n", "\n").strip() != str(row.get(field, "")).strip()
            for field, column in columns.items()
        ):
            raise OpFailed(f"SolidWorks revision table did not retain published row {row['rev']}")
    return len(rows)


def _property(ex, name):
    return ex.model.Extension.CustomPropertyManager("").Get6(name, False)[2]


def read(ex):
    properties = ex.model.Extension.CustomPropertyManager("")
    name = next((name for name in properties.GetNames() or () if name.casefold() == "revision"), None)
    if name is None:
        return {}
    label = properties.Get6(name, False)[2]
    if not label:
        return {}
    result = {"revision": label}
    drawing = ex._qi(ex.model, "DrawingDoc")
    original = drawing.GetCurrentSheet().GetName()
    try:
        sheet = _sheet(ex)
        if sheet.RevisionTable is None:
            return result
        table = ex._qi(sheet.RevisionTable, "ITableAnnotation")
        if not ex._native_annotation_visible(table.GetAnnotation()):
            return result
        try:
            columns = _columns(table)
            rows = _row_index(table, columns["rev"])
        except OpFailed:
            # Existing drawings can use a company-specific revision table.
            return result
        result["revision_rows"] = [[str(table.DisplayedText2(row, columns[field], True)).replace("\r\n", "\n").strip()
                                    for field in _FIELDS.values()] for row in rows.values() if not table.RowHidden(row)]
        return result
    finally:
        if drawing.GetCurrentSheet().GetName() != original and not drawing.ActivateSheet(original):
            raise OpFailed(f"could not restore the active SolidWorks drawing sheet {original!r}")


def write_placed_table(ex, origin, rows, frame_left_mm):
    sheet = _sheet(ex)
    created = sheet.RevisionTable is None
    count, inserted = write_table(ex, sheet, origin, rows)
    table = ex._qi(sheet.RevisionTable, "ITableAnnotation")
    space = _page_space(ex, frame_left_mm)
    box = table_layout.table_box(ex, table)
    if created or not space.contains(box):
        width, height = table_layout.table_size(table)
        preferred = ((origin[0] + REV_W) * MM - width, origin[1] * MM) if created else box[:2]
        try:
            x, y, _, _ = space.place(preferred, width, height, label="revision table")
        except OpFailed:
            if not (created or inserted) or not callable(set_height := getattr(table, "SetRowHeight", None)):
                raise
            # Preserve existing rows when adding history to a table that is already on the sheet.
            resize = ex._k("swTableRowColChange_TableSizeCanChange", 0)
            for index in range(table.TotalRowCount) if created else inserted:
                if not table.RowHidden(index):
                    set_height(index, 0.95 * table.GetRowHeight(index), resize)
            width, height = table_layout.table_size(table)
            x, y, _, _ = space.place(preferred, width, height, label="revision table")
        # Insertion can use a template anchor, and a new row can outgrow an existing position.
        table.AnchorType = ex._k("swBOMConfigurationAnchor_BottomLeft", 3)
        if not table.GetAnnotation().SetPosition2(x, y, 0.):
            raise OpFailed("SolidWorks could not move the revision table into free space")
    if not space.contains(table_layout.table_box(ex, table)):
        raise OpFailed("SolidWorks revision table is outside free space on the primary drawing sheet")
    return count


def stamp(ex, plan):
    from . import title_metadata

    previous = title_metadata.read(ex)
    values = {"Revision": plan.title_block["revision"]}
    if plan.title_block.get("designer") and not _property(ex, "DrawnBy"):
        values["DrawnBy"] = plan.title_block["designer"]
    ex.op_set_custom_properties(values)
    write_placed_table(ex, revision_table_origin(plan), list(reversed(revision_rows(plan))),
                       getattr(plan, "frame_left_mm", 5))
    title_metadata.restamp_revision(ex, previous, values["Revision"])


def verify(ex, plan):
    if _property(ex, "Revision") != plan.title_block["revision"]:
        raise OpFailed("SolidWorks drawing revision property did not persist")
    sheet = _sheet(ex)
    _verify_rows(ex, sheet, revision_rows(plan))
    table = ex._qi(sheet.RevisionTable, "ITableAnnotation")
    if not _page_space(ex, getattr(plan, "frame_left_mm", 5)).contains(table_layout.table_box(ex, table)):
        raise OpFailed("SolidWorks revision table is outside free space on the primary drawing sheet")


def content(ex, plan):
    report = ex.read_native_document()
    sheets = ex._qi(ex.model, "DrawingDoc").GetViews() or ()
    if report.get("dangling") or report["view_count"] < len(getattr(plan, "views", ())):
        raise OpFailed("SolidWorks drawing lost planned views or native annotations")
    views = []
    for sheet in sheets:
        for view in sheet:
            if any(annotation.IsDangling() for annotation in view.GetAnnotations() or ()):
                raise OpFailed(f"SolidWorks drawing view {view.Name} has dangling annotations")
            views.append((view.Name, ex._native_view_notes(view, source_text=True)))
    return (views, report["dimensions"], report.get("section"), report.get("centerlines"), report.get("native_bom"),
            report.get("face_notes"), report.get("slot_grid"), report.get("flat_bend_dimensions"))
