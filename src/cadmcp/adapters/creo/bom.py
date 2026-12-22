"""Validate native Creo repeat-region rows and their component-linked balloons."""
from __future__ import annotations

import re

from ...detailing import BOM_COLS

TABLE_PARAMETER = "CADMCP_BOM_TABLE_ID"
BALLOONS_PARAMETER = "CADMCP_BOM_BALLOONS"
HEADER = [title for title, _ in BOM_COLS] + ["模型"]


def expected_bom(plan, view):
    return {"assembly": plan.model, "view": view,
            "parts": {row["part_no"]: (row["title"], row["qty"], row["material"] or "") for row in plan.bom},
            "instances": {row["part_no"]: row["instance"] for row in plan.balloons}}


def _identifier(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Creo native BOM is missing a model, assembly, or instance identifier")
    return value.strip()


def _integer(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+(?:\.0+)?", value.strip()):
        raise ValueError(f"Invalid Creo BOM item number or quantity {value!r}")
    number = int(value.strip().split(".", 1)[0])
    if number <= 0:
        raise ValueError(f"Invalid Creo BOM item number or quantity {value!r}")
    return number


def verify(readback, table_id, *, balloons, expected=None):
    if not isinstance(readback, dict) or readback.get("id") != table_id:
        raise ValueError("Creo lost the managed native BOM table")
    rows, leaders = readback.get("rows"), readback.get("balloons")
    if not isinstance(rows, list) or not isinstance(leaders, list):
        raise ValueError("Creo did not return the native BOM rows and balloons")

    by_item, parts, assemblies = {}, {}, set()
    headers = 0
    for row in rows:
        cells = row.get("cells")
        if not isinstance(cells, list) or len(cells) != len(HEADER) or not all(isinstance(value, str) for value in cells):
            raise ValueError(f"Invalid Creo native BOM row {row!r}")
        cells = [value.strip() for value in cells]
        if cells == HEADER and not row.get("model") and not row.get("assembly"):
            headers += 1
            continue
        item, part_no, title, qty, material, displayed_model = cells
        item, qty = _integer(item), _integer(qty)
        model, assembly = (_identifier(row.get(key)).casefold() for key in ("model", "assembly"))
        _identifier(part_no)
        if model != displayed_model.casefold() or item in by_item or part_no in parts:
            raise ValueError(f"Creo repeat region has a duplicate row or incorrect model for {part_no}")
        by_item[item] = {"item": item, "part_no": part_no, "title": title, "qty": qty, "material": material, "model": model}
        parts[part_no] = (title, qty, material)
        assemblies.add(assembly)
    if headers != 1 or not by_item or len(assemblies) != 1:
        raise ValueError("Creo native BOM requires one header and a populated repeat region for one assembly")
    (assembly,) = assemblies

    by_part, instances = {}, set()
    for balloon in leaders:
        item = _integer(balloon.get("item"))
        attached = balloon.get("leaders")
        if item not in by_item or not isinstance(attached, list) or len(attached) != 1:
            raise ValueError(f"Creo native BOM balloon {item} is missing its linked row or leader")
        leader = attached[0]
        instance, model, owner, view = (_identifier(leader.get(key)) for key in ("instance", "model", "assembly", "view"))
        row = by_item[item]
        part_no = row["part_no"]
        if model.casefold() != row["model"] or owner.casefold() != assembly or part_no in by_part or instance in instances:
            raise ValueError(f"Creo native BOM balloon {item} refers to the wrong occurrence or model")
        instances.add(instance)
        by_part[part_no] = {"item": item, "part_no": part_no, "instance": instance, "view": view}
    if by_part.keys() != (parts.keys() if balloons else set()):
        raise ValueError("Creo native BOM balloon coverage differs from the repeat region")

    if expected is not None:
        if parts != expected["parts"] or assembly != expected["assembly"].casefold():
            raise ValueError("Creo native BOM contents differ from the drawing plan")
        if ({key: row["instance"] for key, row in by_part.items()} != expected["instances"]
                or any(row["view"].casefold() != expected["view"].casefold() for row in by_part.values())):
            raise ValueError("Creo native BOM balloons do not point to the planned occurrences and view")
    return {"table_id": table_id, "assembly": assembly, "rows": sorted(by_item.values(), key=lambda row: row["item"]),
            "balloons": sorted(by_part.values(), key=lambda row: row["item"])}


def managed(creo_parameters, tk, drawing):
    marker = creo_parameters.get(TABLE_PARAMETER)
    if marker is None:
        return None
    flag = creo_parameters.get(BALLOONS_PARAMETER)
    if not str(marker).isascii() or not str(marker).isdecimal() or flag not in {"0", "1"}:
        raise ValueError("Invalid native Creo BOM markers")
    if tk is None:
        raise ValueError("Creo Toolkit is required to verify the native BOM")
    table_id = int(marker)
    return verify(tk.call("drw.native_bom_readback", drawing=drawing, table_id=table_id), table_id, balloons=flag == "1")
