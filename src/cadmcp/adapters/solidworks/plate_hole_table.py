"""Revise the editable SolidWorks general table used for plate hole coordinates."""
from __future__ import annotations

import math
from collections import defaultdict

from ...detailing import VIEW_AXES, vc, vrange
from ...ir.plate_revision import plate_holes
from . import table_layout
from .executor import MM, OpFailed
from .plate import TOL as GEOMETRY_TOL
from .table_process_notes import size_text

POSITION_TOL = 1e-6  # m on the sheet


def planned(operations, plan, part):
    if (not plan.hole_table or plan.hole_table_view not in {"top", "bottom"} or plan.sections
            or any((dim.extra or {}).get("pitch") for dim in plan.dims)
            or any(op.op == "ordinate_dimensions" for op in operations)):
        return None
    holes = plate_holes(part)
    if {(row["group"], row["index"]) for row in plan.hole_table} != holes.keys():
        return None
    table = next(op.args for op in operations if op.op == "hole_table")
    tags = next(op.args["tags"] for op in operations if op.op == "hole_tags")
    view = next(view for view in plan.views if view.type == plan.hole_table_view)
    rows = [{**row, "size": size_text(row["size"]), "diameter_mm": holes[row["group"], row["index"]][1]}
            for row in plan.hole_table]
    origin = [vrange(part.bbox, axis)[0] for axis in VIEW_AXES[view.type]]
    return {"role": view.type, "columns": table["columns"], "rows": rows, "tags": tags, "table_args": table,
            "center": view.origin_on_sheet, "scale": view.scale, "origin": origin}


def _rows(recipe):
    rows = {row["tag"]: row for row in recipe["rows"]}
    if len(rows) != len(recipe["rows"]):
        raise OpFailed("SolidWorks plate hole table has duplicate registered tags")
    return rows


def _text(table, row, column):
    return str(table.DisplayedText2(row, column, True)).strip()


def _table(ex, sheet, recipe):
    matches = []
    for view in sheet:
        for index, table in enumerate(view.GetTableAnnotations() or ()):
            if table.Type != ex._k("swTableAnnotation_General", 0) or not table.TotalRowCount:
                continue
            headers = [_text(table, 0, col) for col in range(table.TotalColumnCount)]
            if all(headers.count(header) == 1 for header in recipe["columns"]):
                matches.append((view.Name, index, table, [headers.index(header) for header in recipe["columns"]]))
    if len(matches) != 1:
        raise OpFailed("SolidWorks plate hole table is missing or ambiguous")
    owner, index, table, columns = matches[0]
    if recipe.get("exact_table") and (table.TotalRowCount != len(recipe["rows"])+1
                                      or table.TotalColumnCount != len(columns)):
        raise OpFailed("Unexpected generated SolidWorks hole table size")
    if (not ex._native_annotation_visible(table.GetAnnotation()) or table.RowHidden(0)
            or any(table.ColumnHidden(col) for col in columns)):
        raise OpFailed("SolidWorks plate hole table or one of its required columns is hidden")
    locations = defaultdict(list)
    for row in range(1, table.TotalRowCount):
        locations[_text(table, row, columns[0])].append(row)
    rows = {}
    for tag in _rows(recipe):
        indices = locations[tag]
        if len(indices) != 1 or table.RowHidden(indices[0]):
            raise OpFailed(f"SolidWorks plate hole table row {tag} is missing, hidden or ambiguous")
        rows[tag] = indices[0]
    return (owner, index), table, columns, rows


def _tags(ex, sheet, recipe):
    wanted = {*_rows(recipe), "X0 Y0"}
    notes = defaultdict(list)
    for view in sheet:
        note = view.GetFirstNote()
        while note is not None:
            if (label := note.GetText()) in wanted:
                if recipe.get("tag_owners") and view.Name not in recipe["tag_owners"]:
                    raise OpFailed(f"SolidWorks hole tag {label} belongs to another view")
                if "saved_owners" in recipe:
                    recipe["saved_owners"][label] = view.Name
                notes[label].append(note.GetAnnotation())
            note = note.GetNext()
    found = {}
    for label in sorted(wanted):
        candidates = notes[label]
        if (len(candidates) != 1 or not ex._native_annotation_visible(candidates[0]) or candidates[0].IsDangling()):
            raise OpFailed(f"SolidWorks plate hole tag {label} is missing, hidden or ambiguous")
        found[label] = candidates[0]
    return found


def _position(label, annotation):
    position = tuple(annotation.GetPosition() or ())
    if len(position) != 3 or not all(math.isfinite(value) for value in position):
        raise OpFailed(f"SolidWorks could not read the position of hole tag {label}")
    return position


def tag_positions(ex, sheet, recipe):
    return {label: _position(label, annotation) for label, annotation in _tags(ex, sheet, recipe).items()}


def bind(ex, sheet, view, plan):
    recipe = {"role": plan["role"], "columns": plan["columns"], "rows": plan["rows"], "angle": float(view.Angle)}
    recipe["origin"] = plan["origin"]
    verify(ex, sheet, recipe)
    center = view.Position
    scale = float(view.ScaleDecimal) / plan["scale"]
    positions = tag_positions(ex, sheet, recipe)
    for tag in plan["tags"]:
        expected = [c + (p - planned_center) * scale * MM for c, p, planned_center in
                    zip(center, tag["at"], plan["center"])]
        if math.dist(positions[tag["text"]][:2], expected) > 0.001:
            raise OpFailed(f"SolidWorks plate hole tag {tag['text']} does not match its registered view position")
    return recipe


def insert(ex, sheet, view, plan, project):
    space = table_layout.read(ex, sheet)
    args = plan["table_args"]
    x0, y0, x1, y1 = args["box"]
    box = space.place((x0 * MM, y0 * MM), (x1 - x0) * MM, (y1 - y0) * MM, label="plate hole table")
    tags = [{**tag, "at": project(tag["at"])} for tag in plan["tags"]]
    ex.op_hole_tags(plan["role"], tags)
    ex.op_hole_table(**{**args, "box": [p / MM for p in box], "caption": False})
    layout = {**plan, "tags": tags, "center": [p / MM for p in view.Position[:2]], "scale": float(view.ScaleDecimal)}
    recipe = bind(ex, sheet, view, layout)
    positions = {tag["text"]: (tag["at"][0] * MM, tag["at"][1] * MM, 0.) for tag in tags}
    verify(ex, sheet, recipe, positions)
    verify_placement(ex, sheet, recipe, space)
    return recipe, positions, space


def verify_placement(ex, sheet, recipe, space):
    _, table, _, _ = _table(ex, sheet, recipe)
    box = table_layout.table_box(ex, table)
    if not space.contains(box):
        raise OpFailed("SolidWorks placed the hole table outside free space on the original sheet")
    return tuple(p / MM for p in box)


def actual_box(ex, sheet, recipe):
    _, table, _, _ = _table(ex, sheet, recipe)
    return tuple(p / MM for p in table_layout.table_box(ex, table))


def verify(ex, sheet, recipe, positions=None):
    _, table, columns, rows = _table(ex, sheet, recipe)
    native_positions = tag_positions(ex, sheet, recipe)
    got = []
    for tag, expected in _rows(recipe).items():
        label, x, y, size = (_text(table, rows[tag], col) for col in columns)
        try:
            coordinates = float(x), float(y)
        except ValueError as exc:
            raise OpFailed(f"SolidWorks plate hole table row {tag} is not numeric") from exc
        if (label != tag or size != expected["size"] or not all(math.isfinite(value) for value in coordinates)
                or math.dist(coordinates, (expected["x"], expected["y"])) > 1e-7):
            raise OpFailed(f"SolidWorks plate hole table row {tag} differs from its planned coordinates or hole size")
        got.append([tag, x, y, size])
    for tag, expected in (positions or {}).items():
        if math.dist(native_positions[tag], expected) > POSITION_TOL:
            raise OpFailed(f"SolidWorks did not save the revised position of hole tag {tag}")
    return got


def verify_generated(ex, expected):
    """Require a bijection between the saved sheet's table rows and view labels."""
    sheets = ex._qi(ex.model, "DrawingDoc").GetViews() or ()
    if len(sheets) != 1 or not sheets[0]:
        raise OpFailed("Expected a single generated SolidWorks hole-table sheet")
    view = ex.readback.get("hole_tag_view")
    if not view or view["role"] != expected["view"] or not view["name"]:
        raise OpFailed("Missing generated hole tag view identity")
    labels = [t["text"] for t in expected["tags"]]
    rows = [dict(tag=tag, x=float(x), y=float(y), size=size) for tag, x, y, size in expected["rows"]]
    # SolidWorks can store a free note on the sheet even when a view was active.
    # Require the planned view to survive, and reject attachment to another model view.
    sheet = sheets[0]
    if sum(v.Name == view["name"] for v in sheet[1:]) != 1:
        raise OpFailed("Generated hole tag view missing or ambiguous")
    recipe = dict(columns=expected["columns"], rows=rows,
                  tag_owners={view["name"], sheet[0].Name}, saved_owners={}, exact_table=True)
    if (not rows or len(labels) != len(rows)+1 or set(labels) != {*_rows(recipe), "X0 Y0"}
            or len(set(labels)) != len(labels)):
        raise OpFailed("Planned SolidWorks hole labels and rows disagree")
    positions = {t["text"]: tuple(p*MM for p in t["at"]) + (0.,) for t in expected["tags"]}
    if any(len(pos) != 3 or not all(map(math.isfinite, pos)) for pos in positions.values()):
        raise OpFailed("Invalid planned hole tag position")
    verify(ex, sheets[0], recipe, positions)
    return dict(view=view["name"], rows=len(rows), verified_labels=labels,
                saved_owners=recipe["saved_owners"], position_tolerance_mm=POSITION_TOL/MM)


def verify_master(recipe, bounds, holes):
    origin = []
    for axis in VIEW_AXES[recipe["role"]]:
        lower = 2 * "xyz".index(axis[-1])
        origin.append(-bounds[lower + 1] if axis.startswith("-") else bounds[lower])
    if math.dist(origin, recipe["origin"]) > GEOMETRY_TOL:
        raise OpFailed("SolidWorks plate hole table has a stale plate edge datum")
    for row in recipe["rows"]:
        diameter = holes[row["group"], row["index"]]["diameter_mm"]
        if not math.isclose(diameter, row["diameter_mm"], rel_tol=0, abs_tol=GEOMETRY_TOL):
            raise OpFailed(f"SolidWorks plate hole table has a stale hole diameter for {row['tag']}")


def revise(ex, sheet, view, recipe, plan, before, after, baseline_positions):
    if plan is None or plan["role"] != recipe["role"] or not math.isclose(view.Angle, recipe["angle"], abs_tol=1e-7):
        raise OpFailed("SolidWorks plate hole table requires the original drawing view orientation")
    _, table, columns, rows = _table(ex, sheet, recipe)
    notes = _tags(ex, sheet, recipe)
    planned_rows, original = _rows(plan), _rows(recipe)
    if (_identities(planned_rows) != _identities(original) or plan["origin"] != recipe["origin"] or baseline_positions is None
            or baseline_positions.keys() != notes.keys()):
        raise OpFailed("SolidWorks plate hole table must keep its registered tags and hole identities")
    before = {(group, index): (x, y) for group, index, x, y in before}
    after = {(group, index): (x, y) for group, index, x, y in after}
    axes = VIEW_AXES[recipe["role"]]
    scale = float(view.ScaleDecimal)
    positions = {}
    for tag, old in original.items():
        new = planned_rows[tag]
        for axis, column in zip("xy", columns[1:3]):
            if new[axis] != old[axis]:
                ex._set_cell(table, rows[tag], column, f"{new[axis]:g}", include_hidden=True)
        key = new["group"], new["index"]
        dx, dy = (b - a for a, b in zip(before[key], after[key]))
        old_position = baseline_positions[tag]
        delta = [vc((dx, dy, 0.), axis) * scale * MM for axis in axes]
        position = (old_position[0] + delta[0], old_position[1] + delta[1], old_position[2])
        if math.dist(position, _position(tag, notes[tag])) > POSITION_TOL and not notes[tag].SetPosition2(*position):
            raise OpFailed(f"SolidWorks could not move hole tag {tag}")
        positions[tag] = position
    recipe["rows"] = list(planned_rows.values())
    verify(ex, sheet, recipe, positions)
    return positions


def _identities(rows):
    return {tag: (row["group"], row["index"], row["size"], row["diameter_mm"]) for tag, row in rows.items()}


def edited_cells(ex, sheet, recipe):
    owner, _, columns, rows = _table(ex, sheet, recipe)
    return owner, {(row, column) for row in rows.values() for column in columns[1:3]}
