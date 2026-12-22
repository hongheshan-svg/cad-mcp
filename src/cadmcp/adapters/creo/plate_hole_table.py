"""Native Creo hole table and drawing-note identities for controlled drilled plates."""
from __future__ import annotations

import json
import math

from ...detailing import VIEW_AXES, _uv_sheet, parse_through_hole_callout, vc
from .revision import set_text

HEADER = ["孔号", "X", "Y", "规格"]
TABLE = "CADMCP_HOLE_TABLE_ID"
VIEW = "CADMCP_HOLE_TABLE_VIEW"
ORIGIN = "CADMCP_HOLE_TABLE_ORIGIN"
TAG = "CADMCP_HT_TAG_"


def coordinate_text(value):
    return f"{value + 0.0:.2f}".rstrip("0").rstrip(".")


def managed(state):
    return {"id": state["id"], "note_ids": [*state["cell_ids"], *(row["id"] for row in state["notes"])]}


def positions_match(state, positions):
    return ({row["id"] for row in state["notes"]} == positions.keys()
            and all(math.dist(row["at_mm"], positions[row["id"]]) <= 0.01 for row in state["notes"]))


def planned(plan, groups, model):
    if not plan.hole_table or plan.hole_table_view not in ("top", "bottom"):
        return None
    holes = {(group, index) for group, (_, centers) in groups.items() for index in range(1, len(centers) + 1)}
    if holes != {(row["group"], row["index"]) for row in plan.hole_table}:
        return None
    view = next(view for view in plan.views if view.type == plan.hole_table_view)
    tags = {}
    for row in plan.hole_table:
        dim = next(dim for dim in plan.dims if dim.view == view.type and dim.ref == f"tag:{row['tag']}")
        diameter = parse_through_hole_callout(row["size"], 1.0)
        if diameter is None:
            return None
        x, y = _uv_sheet(view, model.bbox, dim.at)
        tags[row["tag"]] = {"owner": [row["tag"], groups[row["group"]][0], row["index"]],
                            "leader_to": [x + diameter[0] * view.scale / 2, y]}
    return tags


def metadata(parameters):
    marks = {key: value for key, value in parameters.items() if key.startswith(TAG)}
    if not marks and not (parameters.keys() & {TABLE, VIEW, ORIGIN}):
        return None
    try:
        table, origin, view = (parameters[key] for key in (TABLE, ORIGIN, VIEW))
        if not all(str(value).isascii() and str(value).isdecimal() for value in (table, origin)) or view not in ("top", "bottom"):
            raise ValueError
        tags = {}
        for key, value in marks.items():
            suffix = key.removeprefix(TAG)
            tag, parameter, index = json.loads(value)
            if (not suffix.isascii() or not suffix.isdecimal() or not isinstance(tag, str) or not tag
                    or not isinstance(parameter, str) or not parameter.startswith("CADMCP_DIA_")
                    or type(index) is not int or index < 1 or int(suffix) == int(origin) or int(suffix) in tags):
                raise ValueError
            tags[int(suffix)] = (tag, parameter, index)
        if not tags or len({entry[0] for entry in tags.values()}) != len(tags):
            raise ValueError
        return int(table), int(origin), view, tags
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("invalid Creo managed hole table metadata") from exc


def register(creo, name, table, origin, view, tags):
    for key, value in ((TABLE, table), (ORIGIN, origin), (VIEW, view)):
        set_text(creo, name, key, value)
    for note_id, owner in tags.items():
        set_text(creo, name, f"{TAG}{note_id}", json.dumps(owner, separators=(",", ":")))


def read(tk, drawing, registry, *, moves=None, cells=()):
    table, origin, _, tags = registry
    notes = [{"id": note_id} for note_id in [origin, *sorted(tags)]]
    if moves:
        for note in notes:
            if note["id"] in moves:
                note["at"] = moves[note["id"]]
    return tk.call("drw.plate_hole_table", drawing=drawing, id=table, notes=notes, cells=list(cells))


def verify(state, registry, plate):
    table, origin, view, tags = registry
    if not plate:
        raise ValueError("Creo hole table lost its controlled plate model")
    names = plate["plate_diameter_parameters"]
    holes = {(names[hole["name"]], hole["position_index"]): hole for hole in plate["holes"]}
    if (set(holes) != {owner[1:] for owner in tags.values()} or len(holes) != len(tags)
            or state["id"] != table or state["rows"] != state["displayed_rows"]
            or len(state["rows"]) != len(tags) + 1 or state["rows"][0] != HEADER):
        raise ValueError("Creo hole table lost its registered rows or literal cell values")
    box = state["box_mm"]
    if len(box) != 4 or not all(map(math.isfinite, box)) or box[0] >= box[2] or box[1] >= box[3]:
        raise ValueError("Creo hole table has an invalid outline")
    cell_ids = state["cell_ids"]
    notes = {row["id"]: row for row in state["notes"]}
    if (len(cell_ids) != 4 * len(state["rows"]) or len(set(cell_ids)) != len(cell_ids)
            or notes.keys() != {origin, *tags} or len(notes) != len(state["notes"]) or notes.keys() & set(cell_ids)):
        raise ValueError("Creo hole table lost distinct native cells or drawing notes")
    for note_id, note in notes.items():
        if len(note["at_mm"]) != 2 or not all(map(math.isfinite, note["at_mm"])):
            raise ValueError(f"Creo hole table note {note_id} has an invalid position")
    if notes[origin]["text"] != "X0 Y0" or notes[origin]["leaders"]:
        raise ValueError("Creo hole table lost the drawing origin mark")
    ha, va = VIEW_AXES[view]
    xmin, xmax, ymin, *_ = plate["bbox_bounds_mm"]
    left = -xmax if ha == "-x" else xmin
    by_tag = {value[0]: (note, *value[1:]) for note, value in tags.items()}
    bindings = []
    for tag, x, y, size in state["rows"][1:]:
        note_id, parameter, index = by_tag.pop(tag)
        hole = holes[parameter, index]
        center, diameter = hole["center_mm"], hole["diameter_mm"]
        expected = vc(center, ha) - left, vc(center, va) - ymin
        parsed = parse_through_hole_callout(size, 1.0)
        note = notes[note_id]
        if (not all(math.isclose(float(value), target, rel_tol=0, abs_tol=0.005001)
                    for value, target in zip((x, y), expected))
                or not parsed or parsed[1:] != (1, False)
                or not math.isclose(parsed[0], diameter, rel_tol=5e-6, abs_tol=1e-5)):
            raise ValueError(f"Creo hole table row {tag} does not match its measured hole")
        if note["text"] != tag or len(note["leaders"]) != 1:
            raise ValueError(f"Creo hole tag {tag} lost its native note or circular leader")
        rim = note["leaders"][0]
        if (rim.get("view", "").upper() != f"V_{view.upper()}" or not rim.get("center_mm")
                or math.dist(rim["center_mm"], center) > 1e-4
                or not math.isclose(rim["diameter_mm"], diameter, rel_tol=5e-6, abs_tol=1e-5)):
            raise ValueError(f"Creo hole tag {tag} points to the wrong native hole")
        bindings.append({"tag": tag, "group": hole["name"], "index": index})
    return {"hole_table_rows": state["rows"][1:], "hole_table_bindings": bindings, "hole_table_box": box}


def update_options(plan, before, regenerated, registry, scale):
    rows = before["rows"]
    if (plan.hole_table_view != registry[2] or len(rows) != len(plan.hole_table) + 1
            or regenerated["rows"] != rows or regenerated["cell_ids"] != before["cell_ids"]):
        raise ValueError("Creo reissue must retain the original native hole table format and cells")
    cells, expected = [], [rows[0]]
    for row_number, (old, new) in enumerate(zip(rows[1:], plan.hole_table), 2):
        tag, old_x, old_y, size = old
        if tag != new["tag"]:
            raise ValueError("Creo hole table revision requires the original hole IDs and row order")
        updated = [tag, old_x, old_y, size]
        for column, key in enumerate(("x", "y"), 2):
            value = new[key]
            if float(old[column - 1]) != value:
                updated[column - 1] = coordinate_text(value)
                cells.append({"row": row_number, "column": column, "tag": tag, "before": old[column - 1],
                              "after": updated[column - 1]})
        expected.append(updated)
    new_notes = {row["id"]: row for row in regenerated["notes"]}
    moves, positions = {}, {}
    axes = VIEW_AXES[registry[2]]
    for note in before["notes"]:
        note_id = note["id"]
        positions[note_id] = note["at_mm"]
        current = new_notes[note_id]
        if note_id in registry[3]:
            old_center = note["leaders"][0]["center_mm"]
            new_center = current["leaders"][0]["center_mm"]
            delta = [(vc(new_center, axis) - vc(old_center, axis)) * scale for axis in axes]
            positions[note_id] = [position + shift for position, shift in zip(note["at_mm"], delta)]
            if math.dist(current["at_mm"], positions[note_id]) > 0.01:
                moves[note_id] = positions[note_id]
    return cells, moves, expected, positions
