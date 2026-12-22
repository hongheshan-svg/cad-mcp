"""Editable CATIA assembly item balloons with checked native plate targets."""
from __future__ import annotations

import json
import math
from itertools import chain

from ...detailing import (BALLOON_R, VIEW_AXES, _box_hit, _leader_enters_box, _seg_cross, balloon_edge_anchor)
from ...errors import NATIVE_ERROR, CadError
from ...projection import outline_edges, project_plates, visible_plate_anchor
from .bom import BOM_NAME
from .dimensioning import _items, _markers

BALLOON_NAME = "CADMCP_Balloon_"
BALLOON_MANIFEST = "CADMCP_BalloonBindings"
ITEM_PARAMETER = "CADMCP_Item_"
CIRCLE = 3  # catCircle
MIDDLE_CENTER = 5  # catMiddleCenter in CatTextAnchorPosition
FONT_MM = 3.5


def _axes(view):
    return tuple(tuple((-1 if axis.startswith("-") else 1) if axis[-1] == c else 0 for c in "xyz")
                 for axis in VIEW_AXES[view])


def _to_local(point, origin, scale):
    return tuple((coord - axis) / scale for coord, axis in zip(point, origin, strict=True))


def _to_sheet(point, origin, scale):
    return tuple(coord * scale + axis for coord, axis in zip(point, origin, strict=True))


def _label_box(point):
    x, y = point
    return (x - BALLOON_R, y - BALLOON_R, x + BALLOON_R, y + BALLOON_R)


def _choose_tip(plates, axes, instances, preferred, position, tolerance):
    edges = [(start, end) for plate in plates if plate.instance.split("/", 1)[0] in instances
             for start, end in outline_edges(plate.outline)]
    candidates = {balloon_edge_anchor(a, b, point) for a, b in edges for point in (preferred, position)}
    candidates.update(tuple(a + (b - a) * fraction for a, b in zip(start, end, strict=True))
                      for start, end in edges for fraction in (.2, .5, .8))
    for tip in sorted(candidates, key=lambda p: (math.dist(p, preferred) + math.dist(p, position), p)):
        leaf = visible_plate_anchor(plates, *axes, tip, position, tolerance)
        if leaf and leaf.split("/", 1)[0] in instances:
            yield tip, leaf


def _label_fits(point, paper, obstacles):
    left, bottom, right, top = box = _label_box(point)
    return (left >= 5 and bottom >= 5 and right <= paper[0] - 5 and top <= paper[1] - 5
            and not any(_box_hit(box, other) for other in obstacles))


def _table_box(bom):
    x, y = bom["anchor_mm"]
    width, height = bom["size_mm"]
    return (x, y - height, x + width, y)


def author_balloons(drawing, view, background, plan, bom, model):
    view_name = plan.views[0].type
    if not plan.balloons or view_name not in VIEW_AXES:
        return []
    axes = _axes(view_name)
    plates = project_plates(model["leaf_instances"], *axes)
    if len(plates) != len(model["leaf_instances"]):
        return []
    scale, origin = float(view.Scale2), (float(view.xAxisData), float(view.yAxisData))
    tolerance = .03 / scale
    obstacles = []
    for item in plan.views:
        x, y = item.origin_on_sheet
        w, h = item.size_mm
        obstacles.append((x - w / 2, y - h / 2, x + w / 2, y + h / 2))
    codes = {row[0]: row[1] for row in bom.cells[1:]} if bom else {}
    if bom:
        table = background.Tables.Item(BOM_NAME)
        x, y = bom.anchor
        obstacles.append((x, y - sum(table.GetRowSize(i) for i in range(1, table.NumberOfRows + 1)),
                          x + sum(table.GetColumnSize(i) for i in range(1, table.NumberOfColumns + 1)), y))
    # Leaders can enter their own view but must not cross other views, the table or previous balloons.
    crossed = obstacles[1:].copy()
    components = {row["instance"]: row["part_no"] for row in model["components"]}
    results, manifest, leaders = [], {}, []
    for balloon in plan.balloons:
        item, part_no = balloon["item"], balloon["part_no"]
        key = str(item)
        if key in manifest or balloon["instance"] not in components or components[balloon["instance"]] != part_no:
            raise CadError(NATIVE_ERROR, "CATIA balloon does not identify a native occurrence in its BOM group")
        if bom and key not in codes:
            raise CadError(NATIVE_ERROR, f"CATIA balloon {item} has no native parts-list item")
        instances = {name for name, number in components.items() if number == part_no}
        preferred = _to_local(balloon["anchor"], origin, scale)
        position = balloon["pos"]
        if not _label_fits(position, plan.sheet_size, obstacles):
            continue
        local = _to_local(position, origin, scale)
        for tip, leaf in _choose_tip(plates, axes, instances, preferred, local, tolerance):
            anchor = _to_sheet(tip, origin, scale)
            if any(_leader_enters_box(anchor, position, box) for box in crossed):
                continue
            if any(_seg_cross(anchor, position, a, b) or _leader_enters_box(a, b, _label_box(position))
                   for a, b in leaders):
                continue
            break
        else:
            continue
        parameter = drawing.Parameters.CreateInteger(ITEM_PARAMETER + key, item)
        text = view.Texts.Add(key, *local)
        text.Name = BALLOON_NAME + key
        text.AnchorPosition = MIDDLE_CENTER
        text.SetFontSize(0, 0, FONT_MM)
        text.ActivateFrame(CIRCLE)
        text.InsertVariable(0, len(key), parameter)
        text.Leaders.Add(*tip)
        binding = {"view": view_name, "part_no": part_no, "instance": leaf.split("/", 1)[0], "code": codes.get(key)}
        manifest[key] = binding
        leaders.append((anchor, position))
        box = _label_box(position)
        obstacles.append(box)
        crossed.append(box)
        results.append({"item": item, **binding, "tip_mm": list(tip), "text_mm": list(local)})
    if manifest:
        drawing.Parameters.CreateString(BALLOON_MANIFEST, json.dumps(manifest, ensure_ascii=False, sort_keys=True))
    return sorted(results, key=lambda row: row["item"])


def _verify_parameter(drawing, text, key):
    marks = _markers(drawing, ITEM_PARAMETER + key)
    # Link enumeration was added in a later V5 release than InsertVariable.
    count = getattr(text, "NbLink", None)
    if marks != [key] or count is not None and (
            int(count) != 1 or str(text.GetParameterLink(1).Name).rsplit("\\", 1)[-1] != ITEM_PARAMETER + key):
        raise CadError(NATIVE_ERROR, f"CATIA item {key} lost its native numbering parameter link")


def read_balloons(read_array, drawing, texts, bom):
    markers = _markers(drawing, BALLOON_MANIFEST)
    if not markers and not texts:
        return []
    error = "CATIA drawing has lost or duplicated managed balloons"
    if len(markers) != 1:
        raise CadError(NATIVE_ERROR, error)
    try:
        manifest = json.loads(markers[0])
    except (ValueError, TypeError) as exc:
        raise CadError(NATIVE_ERROR, error) from exc
    if not isinstance(manifest, dict) or not manifest:
        raise CadError(NATIVE_ERROR, error)
    codes = {row[0]: row[1] for row in bom["cells"][1:]} if bom else {}
    result = {}
    for view, label in texts:
        key = str(label.Name).removeprefix(BALLOON_NAME)
        binding = manifest.get(key)
        if (not key.isascii() or not key.isdigit() or not isinstance(binding, dict) or key in result
                or binding.get("view") != view or view not in VIEW_AXES
                or not isinstance(binding.get("instance"), str) or not isinstance(binding.get("part_no"), str)
                or str(label.Text) != key or int(label.FrameType) != CIRCLE or int(label.AnchorPosition) != MIDDLE_CENTER
                or label.Leaders.Count != 1):
            raise CadError(NATIVE_ERROR, error)
        _verify_parameter(drawing, label, key)
        if (bom and key not in codes) or codes.get(key) != binding.get("code"):
            raise CadError(NATIVE_ERROR, f"CATIA balloon {key} does not agree with its parts-list row")
        tip = list(read_array("LeaderHead", label.Leaders.Item(1)))
        position = [float(label.x) * 1000, float(label.y) * 1000]
        if len(tip) != 2 or not all(math.isfinite(coord) for coord in (*tip, *position)):
            raise CadError(NATIVE_ERROR, f"CATIA balloon {key} has invalid native drawing coordinates")
        result[key] = {"item": int(key), "view": view, "part_no": binding["part_no"], "instance": binding["instance"],
                       "code": binding.get("code"), "tip_mm": tip, "text_mm": position}
    if manifest.keys() != result.keys():
        raise CadError(NATIVE_ERROR, error)
    return sorted(result.values(), key=lambda row: row["item"])


def verify_balloon_targets(report, model):
    numbers = {row["instance"]: row["part_no"] for row in model["components"]}
    axes = {row["view"]: _axes(row["view"]) for row in report["balloons"]}
    plates = {view: project_plates(model["leaf_instances"], *basis) for view, basis in axes.items()}
    obstacles = [_table_box(report["bom"])] if report["bom"] else []
    leaders = []
    for row in report["balloons"]:
        view = report["views"][row["view"]]
        scale, origin = view["scale"], view["axis_on_sheet_mm"]
        tip = _to_sheet(row["tip_mm"], origin, scale)
        position = _to_sheet(row["text_mm"], origin, scale)
        leaf = visible_plate_anchor(plates[row["view"]], *axes[row["view"]], row["tip_mm"], row["text_mm"], .03 / scale)
        if (len(plates[row["view"]]) != len(model["leaf_instances"]) or not leaf or leaf.split("/", 1)[0] != row["instance"]
                or numbers.get(row["instance"]) != row["part_no"]):
            raise CadError(NATIVE_ERROR, f"CATIA balloon {row['item']} no longer points to a visible edge of {row['instance']}")
        if (not _label_fits(position, report["size_mm"], obstacles)
                or any(_leader_enters_box(tip, position, box) for box in obstacles)
                or any(_seg_cross(tip, position, a, b) or _leader_enters_box(a, b, _label_box(position))
                       for a, b in leaders)):
            raise CadError(NATIVE_ERROR, f"CATIA balloon {row['item']} overlaps another annotation or leaves the sheet")
        obstacles.append(_label_box(position))
        leaders.append((tip, position))


def update_balloon_anchors(sheet, view_prefix, report, model):
    axes = {row["view"]: _axes(row["view"]) for row in report["balloons"]}
    plates = {view: project_plates(model["leaf_instances"], *basis) for view, basis in axes.items()}
    positions = {}
    for row in report["balloons"]:
        view = report["views"][row["view"]]
        positions[row["item"]] = _to_sheet(row["text_mm"], view["axis_on_sheet_mm"], view["scale"])
    leaders = []
    for row in report["balloons"]:
        name = row["view"]
        view = report["views"][name]
        original, position = row["tip_mm"], row["text_mm"]
        tolerance = .03 / view["scale"]
        candidates = _choose_tip(plates[name], axes[name], {row["instance"]}, original, position, tolerance)
        original_leaf = visible_plate_anchor(plates[name], *axes[name], original, position, tolerance)
        if original_leaf and original_leaf.split("/", 1)[0] == row["instance"]:
            candidates = chain([(original, original_leaf)], candidates)
        obstacles = [_label_box(pos) for key, pos in positions.items() if key != row["item"]]
        if report["bom"]:
            obstacles.append(_table_box(report["bom"]))
        paper_position = positions[row["item"]]
        for tip, _ in candidates:
            paper_tip = _to_sheet(tip, view["axis_on_sheet_mm"], view["scale"])
            if not (any(_leader_enters_box(paper_tip, paper_position, box) for box in obstacles)
                    or any(_seg_cross(paper_tip, paper_position, start, end) for start, end in leaders)):
                break
        else:
            raise CadError(NATIVE_ERROR, f"CATIA balloon {row['item']} has no visible leader route to {row['instance']}")
        if math.dist(tip, original) > 1e-5:
            native = sheet.Views.Item(view_prefix + name)
            label = native.Texts.Item(BALLOON_NAME + str(row["item"]))
            label.Leaders.Item(1).ModifyPoint(1, *tip)
        leaders.append((paper_tip, paper_position))
