"""Native revision table and title parameters for an existing Creo drawing."""
from __future__ import annotations

from ...detailing import REV_COLUMNS, revision_rows, revision_table_origin

TABLE_PARAMETER = "CADMCP_REV_TABLE_ID"
REVISION_PARAMETER = "CADMCP_REVISION"
DESIGNER_PARAMETER = "CADMCP_DRAWN_BY"
HEADER = [title for title, _ in REV_COLUMNS]
_KEYS = ("rev", "description", "date", "by")


def table_args(plan, drawing):
    return {"drawing": drawing, "sheet": 1, "origin": list(revision_table_origin(plan)), "row_height": 7,
            "columns": [{"title": title, "width": width} for title, width in REV_COLUMNS],
            "rows": [[str(row.get(key, "")).replace("\r\n", "\n") for key in _KEYS]
                     for row in reversed(revision_rows(plan))]}


def parameters(creo, name):
    return {row["name"].upper(): row["value"] for row in creo.parameter_list(file_=name) or ()}


def set_text(creo, name, parameter, value):
    creo.parameter_set(name=parameter, value=str(value), file_=name, type_="STRING")


def record_table(creo, name, response, rows):
    native_id = response.get("id")
    if type(native_id) is not int or native_id < 0 or response.get("rows") != rows + 1 or response.get("cols") != len(HEADER):
        raise ValueError(f"Creo did not return the native revision table: {response}")
    set_text(creo, name, TABLE_PARAMETER, native_id)
    return native_id


def owned_table(parameters, drawing):
    marker = parameters.get(TABLE_PARAMETER)
    if marker is None:
        return None
    if not str(marker).isdecimal():
        raise ValueError(f"invalid Creo revision table marker {marker!r}")
    matches = [table for table in drawing["tables"] if table.get("id") == int(marker)]
    if len(matches) != 1 or not matches[0]["rows"] or matches[0]["rows"][0] != HEADER:
        raise ValueError(f"Creo drawing lost its owned revision table {marker}")
    return matches[0]


def verify(creo, name, drawing, plan):
    native = parameters(creo, name)
    table = owned_table(native, drawing)
    expected = [HEADER, *table_args(plan, name)["rows"]]
    if (native.get(REVISION_PARAMETER) != plan.title_block["revision"] or table is None
            or table["rows"] != expected or table["displayed_rows"] != expected):
        raise ValueError("Creo title revision or native table contents did not persist")
    return table


def content(readback, annotations, managed):
    managed_id = managed["id"] if managed else None
    cells = set(managed.get("note_ids", [])) if managed else set()
    notes = [{key: value for key, value in note.items() if key != "text" or "symbolic_text" not in note}
             for note in annotations["note_details"] if note["id"] not in cells]
    tables = [{key: value for key, value in table.items() if key != "displayed_rows"}
              for table in readback["tables"] if table.get("id") != managed_id]
    return readback["views"], annotations["dimensions"], notes, tables, annotations.get("shaft_drawing")
