"""Bind native trial BOM columns to the actual properties of pinned parts."""
from pathlib import Path

from .bom import _properties, unspecified
from .executor import OpFailed


_FIELDS = {"part_no": ("代号", "partno"), "title": ("名称", "description"), "material": ("材料", "material")}


def _source_values(ex, bom, index, cfg, expected, *, check_digest):
    from .adapter import _digest

    source = expected["source"]
    path = Path(source["file"]).resolve()
    if check_digest and _digest(path).hex() != source["sha256"]:
        raise OpFailed(f"Changed trial BOM source {path.name}")
    parts = bom.GetComponents2(index, cfg) or ()
    if not parts or len(parts) != expected["qty"]:
        raise OpFailed(f"Wrong trial BOM membership for {path.name}")
    measured = None
    for raw in parts:
        comp = ex._qi(raw, "Component2")
        doc = ex._qi(comp.GetModelDoc2(), "ModelDoc2")
        if (doc is None or doc.GetSaveFlag() or Path(doc.GetPathName()).resolve() != path
                or comp.ReferencedConfiguration != source["configuration"]):
            raise OpFailed(f"Unverified trial BOM source or configuration for {path.name}")
        properties = _properties(doc, comp.ReferencedConfiguration)
        values = {}
        for field, (_, key) in _FIELDS.items():
            name, value = properties.get(key, ("", ""))
            value = value.strip()
            if unspecified(value) or value != expected["values"][field] or value.startswith(("=", "$")):
                raise OpFailed(f"Missing, unspecified or changed trial BOM {field} for {path.name}")
            values[field] = name
        if measured is not None and measured != values:
            raise OpFailed(f"Inconsistent trial BOM property names for {path.name}")
        measured = values
    return measured


def _rows(table, binding):
    if (table.GetHeaderStyle() != 2 or table.GetHeaderCount() != 1
            or table.TotalRowCount != len(binding["rows"]) + 1):
        raise OpFailed("Expected one bottom header and one row per pinned BOM item")
    result = {}
    for index in range(table.TotalRowCount - 1):
        item = str(table.DisplayedText2(index, binding["item_column"], True)).strip()
        if item in result or item not in binding["rows"] or table.RowHidden(index):
            raise OpFailed(f"Missing or duplicate trial BOM item {item}")
        result[item] = index
    return result


def _check_column(ex, table, bom, column):
    index, prop = column["index"], column["property"]
    kind = ex._k("swBomTableColumnType_CustomProperty", 204) if prop else ex._k("swTableColumnType_UserDefined", 0)
    if (table.ColumnHidden(index) or table.GetColumnType2(index, True) != kind
            or (bom.GetColumnCustomProperty(index) or "").casefold() != prop.casefold()
            or table.DisplayedText2(table.TotalRowCount - 1, index, True) != column["header"]):
        raise OpFailed(f"Unverified trial BOM column {column['header']}")


def bind_table(ex, table, bom, cfg, rows, indices):
    """Prefer property links. Mixed names require a separate, labelled literal column."""
    binding = dict(item_column=indices["序号"], columns={}, rows={
        str(row["item"]): dict(source=row["pinned_source"], qty=row["qty"],
                              values={key: row[key] for key in _FIELDS}) for row in rows})
    positions = _rows(table, binding)
    for item, row in binding["rows"].items():
        row["properties"] = _source_values(ex, bom, positions[item], cfg, row, check_digest=True)
    for field, (title, _) in _FIELDS.items():
        names = {n.casefold(): n for row in binding["rows"].values() if (n := row["properties"][field])}
        prop = next(iter(names.values())) if len(names) == 1 else ""
        index = indices[title]
        header = title if prop else title + "(快照)"
        kind = ex._k("swBomTableColumnType_CustomProperty", 204) if prop else ex._k("swTableColumnType_UserDefined", 0)
        table.SetColumnType3(index, kind, True, prop or None)
        table.SetColumnTitle2(index, header, True)
        column = binding["columns"][field] = dict(index=index, property=prop, header=header,
                                                   mode="linked" if prop else "snapshot", auto_updates=bool(prop))
        # Never write a literal to a live custom property column.
        _check_column(ex, table, bom, column)
        if not prop:
            for item, pos in positions.items():
                ex._set_cell(table, pos, index, binding["rows"][item]["values"][field], include_hidden=True)
    verify_table(ex, table, bom, cfg, binding)
    return binding


def verify_table(ex, table, bom, cfg, binding):
    """Recheck the source, column mode, driving text and displayed value after reopen."""
    for column in binding["columns"].values():
        _check_column(ex, table, bom, column)
    for item, pos in _rows(table, binding).items():
        row = binding["rows"][item]
        # verify_print_source checks the file hashes on every saved inspection.
        if row["properties"] != _source_values(ex, bom, pos, cfg, row, check_digest=False):
            raise OpFailed(f"Changed trial BOM property selection on item {item}")
        for field, column in binding["columns"].items():
            index, value = column["index"], row["values"][field]
            if (str(table.DisplayedText2(pos, index, True)).strip() != value
                    or not column["property"] and table.Text2(pos, index, True) != value):
                raise OpFailed(f"Changed trial BOM {field} on item {item}")


def verify_headers(checks, binding):
    for field, column in binding["columns"].items():
        if column["property"]:
            continue
        headers = [c for check in checks for c in (check.get("content") or {}).get("cells", ())
                   if c["header"] and c["field"] == field]
        if (len(headers) != 1 or headers[0]["status"] != "verified"
                or headers[0]["expected"] != column["header"]
                or "".join(headers[0].get("printed", "").split()) != column["header"]):
            raise OpFailed(f"Missing printed trial BOM snapshot label for {field}")
