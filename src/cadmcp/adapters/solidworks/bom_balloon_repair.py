"""Move or reconstruct an attached circular BOM balloon at its original leader target."""
from __future__ import annotations

import math
from collections import defaultdict

from .assembly_drawing import insert_occurrence_balloon
from .executor import MM, OpFailed, drawing_sheets_in_order, native_sheet_sizes
from .plate_drawing import assembly_bom, assembly_drawing_content

POSITION_TOL_MM = .2


def _scan_dimensions(pdf, inspection):
    from pathlib import Path
    from ...balloon_clearance import scan_clearance

    tables = [t["bounds_mm"] for t in inspection["bom_print_checks"]]
    return scan_clearance(Path(pdf).read_bytes(), inspection["balloon_frame_print"], tables, 1.)


def _single_crossing(pdf, first):
    """Only a single, independently measured crossing on a newly generated sheet."""
    if not first.get("bom_print_checks") or first["balloon_frame_print"].get("leader_conflicts"):
        return None
    try:
        trial = _scan_dimensions(pdf, first)
    except (ValueError, KeyError, TypeError):
        return None
    if (trial["status"] != "simulation_only" or len(trial["issues"]) != 1
            or len(trial["proposed_edits"]) != 1 or not trial["issues"][0]["leader_intersects"]
            or trial["dimension"] != trial["issues"][0]["dimension"]):
        return None
    edit, = trial["proposed_edits"]
    old, = [b for b in first["balloon_frame_print"]["balloons"]
            if all(b[k] == edit[k] for k in ("sheet", "view", "name"))]
    trial["movement_mm"] = math.dist(old["position_mm"], edit["position_mm"])
    return trial


def _confirm_dimension_move(trial, final, scan):
    dimension = trial["dimension"]
    if scan["status"] != "no_detected_conflict" or scan["dimension_lines"] != trial["dimension_lines"]:
        raise ValueError("dimension strokes or leader clearance differ after move")
    k = "xy".index(dimension["axis"])
    lo, hi = sorted((dimension["coordinate_mm"], dimension["boundary_mm"]))
    start, end = dimension["span_mm"]
    edit, = trial["proposed_edits"]
    mark, = [b for b in final["balloons"] if all(b[i] == edit[i] for i in ("sheet", "view", "name"))]
    box = mark["circle_bounds_mm"]
    gap = min(box[k]-lo, hi-box[k+2], box[1-k]-start, end-box[3-k])
    if not gap >= trial["clearance_mm"]:
        raise ValueError("insufficient printed balloon clearance after move")
    return gap


def finish_generated_sheet(ex, pdf, print_plan, first):
    """One trial inside the checked build's native/PDF backup, never on imported drawings."""
    from ...balloon_layout import generated_balloon_moves, verify_balloon_moves
    from ...edit import parse_edits

    page = first["balloon_frame_print"]
    trial = generated_balloon_moves(page, first.get("bom_print_checks", ()), first.get("title_metadata_print_checks", ()))
    if trial is None:
        trial = _single_crossing(pdf, first)
    if trial is None:
        return first
    if trial.get("layout") == "shorten_on_rail":
        try:
            previous = _scan_dimensions(pdf, first)
        except (ValueError, KeyError, TypeError):
            return first
        if previous["issues"] or previous.get("short_leaders") or not previous["dimension_lines"]:
            return first
    edits = trial["proposed_edits"]
    source = str(ex.saved_path)

    def reopen(readonly):
        ex.op_close_document()
        if ex.sw.GetOpenDocumentByName(source) is not None:
            raise OpFailed("Cannot close generated drawing for BOM leader adjustment")
        ex.op_open_document(source, readonly=readonly)

    reopen(False)
    plan = preview(ex, parse_edits(edits))
    originals = {(row["sheet"], row["view"], row["name"]): row for row in page["balloons"]}
    for row in plan:
        old = originals[row["sheet"], row["view"], row["name"]]
        if (row["mode"] != "move" or row["item"] != old["item"]
                or not math.dist(row["tip_mm"], old["native_tip_mm"]) <= POSITION_TOL_MM):
            raise OpFailed("Generated balloon target changed since the first print")
    measured, protected = apply(ex, plan)
    ex.op_save_document()
    reopen(True)
    verify(ex, measured, protected)
    final = ex.export_copy(pdf, "pdf", print_plan=print_plan, inspect_notes=True)
    evidence = {}
    try:
        verify_balloon_moves(page, final["balloon_frame_print"], edits)
        if trial.get("layout") == "shorten_on_rail":
            scan = _scan_dimensions(pdf, final)
            if (scan["status"] != "no_detected_conflict"
                    or scan["dimension_lines"] != previous["dimension_lines"]):
                raise ValueError("shortened leader or dimension strokes require review")
            evidence.update(layout=trial["layout"], dimension_lines=scan["dimension_lines"])
        if "dimension" in trial:
            gap = _confirm_dimension_move(trial, final["balloon_frame_print"], _scan_dimensions(pdf, final))
            evidence.update(dimension=trial["dimension"], printed_gap_mm=gap)
    except ValueError as exc:
        raise OpFailed(str(exc)) from exc
    final["verified_leader_moves"] = {"items": trial["items"], "movement_mm": trial["movement_mm"],
                                     "initial_conflicts": len(page.get("leader_conflicts") or trial["issues"]),
                                     "edits": edits, **evidence}
    return final


def _balloons(ex, drawing):
    for page, (sheet, sheet_views) in enumerate(drawing_sheets_in_order(drawing), start=1):
        for view in sheet_views[1:]:
            note = view.GetFirstNote()
            while note is not None:
                if note.IsBomBalloon():
                    annotation = ex._qi(note.GetAnnotation(), "Annotation")
                    if ex._native_annotation_visible(annotation):
                        yield page, (sheet, view.Name, annotation.GetName()), (view, note, annotation)
                note = note.GetNext()


def locations(ex, drawing, *, circular_only=False):
    rows = []
    for page, key, entry in _balloons(ex, drawing):
        sheet, view, name = key
        _, note, annotation = entry
        if circular_only and (note.IsStackedBalloon() or note.GetBalloonStyle() != ex._k("swBS_Circular", 1)):
            continue
        position = annotation.GetPosition()
        row = {"page": page, "sheet": sheet, "view": view, "name": name, "item": str(note.GetText()).strip(),
               "position_mm": [float(x) / MM for x in position[:2]]
               if position and all(math.isfinite(x) for x in position) else None}
        if circular_only:
            # Optional evidence for trial layouts. Unattached or bent leaders still need print checks.
            try:
                row["native_tip_mm"] = _read_balloon(ex, key, entry)[2]["tip_mm"]
            except (OpFailed, AttributeError, TypeError, ValueError, getattr(ex.pythoncom, "com_error", OSError)):
                pass
        rows.append(row)
    return rows


def _read_balloon(ex, key, entry):
    _, note, annotation = entry
    item = str(note.GetText()).strip()
    targets = ex._native_annotation_targets(annotation)
    types = tuple(annotation.GetAttachedEntityTypes() or ())
    if (not item.isdecimal() or int(item) < 1 or note.IsStackedBalloon()
            or note.GetBalloonStyle() != ex._k("swBS_Circular", 1)
            or len(targets) != 1 or len(types) != 1
            or annotation.GetLeaderCount() != 1):
        raise OpFailed(f"BOM balloon {key} requires a single circular item attached to one component entity")
    entity = ex._qi(targets[0], "Entity")
    owner = ex._qi(entity.GetComponent(), "Component2")
    points = tuple(annotation.GetLeaderPointsAtIndex(0) or ())
    if (owner is None or len(points) != 6 or not all(math.isfinite(value) for value in points)
            or points[:2] == points[3:5]):
        raise OpFailed(f"BOM balloon {key} lacks a measurable leader tip on a component entity")
    return entity, owner, {"item": item, "instance": owner.Name2, "reference": owner.GetPathName(),
                           "configuration": owner.ReferencedConfiguration, "size": note.GetBalloonSize(),
                           "entity_type": types[0], "tip_mm": [value / MM for value in points[-3:-1]]}


def _index(ex, drawing):
    entries = {}
    for _, key, entry in _balloons(ex, drawing):
        if key in entries:
            raise OpFailed(f"Ambiguous BOM balloon {key}")
        entries[key] = entry
    return entries


def preview(ex, edits):
    drawing = ex._qi(ex.model, "DrawingDoc")
    sizes = dict(zip(drawing.GetSheetNames() or (), native_sheet_sizes(drawing), strict=True))
    entries = _index(ex, drawing)
    result = []
    for edit in edits:
        key = (edit.sheet, edit.view, edit.name)
        if key not in entries:
            raise OpFailed(f"Cannot find a visible BOM balloon {key}")
        _, _, reading = _read_balloon(ex, key, entries[key])
        width, height = sizes[edit.sheet]
        x, y = edit.position_mm
        tip_x, tip_y = reading["tip_mm"]
        if not (0 < x < width and 0 < y < height and 0 <= tip_x <= width and 0 <= tip_y <= height):
            raise OpFailed(f"BOM balloon {key} needs its new position and attached tip inside the sheet")
        result.append({"sheet": edit.sheet, "view": edit.view, "name": edit.name, "position_mm": list(edit.position_mm),
                       "mode": edit.mode, **reading})
    return result


def _protected(ex, drawing, keys):
    ignored = defaultdict(set)
    for sheet, view, name in keys:
        ignored[sheet].add((view, name))
    return assembly_drawing_content(ex, ignored_notes=ignored), assembly_bom(ex, drawing.GetViews() or ())


def _select(ex, entries, keys):
    ex.model.ClearSelection2(True)
    selection = ex.model.SelectionManager
    for index, key in enumerate(keys):
        view, _, annotation = entries[key]
        data = selection.CreateSelectData()
        data.View = view
        if not annotation.Select3(index > 0, data):
            raise OpFailed(f"Cannot select BOM balloon {key}")
    if selection.GetSelectedObjectCount2(-1) != len(keys):
        raise OpFailed("SolidWorks selected additional annotations during BOM balloon repair")


def apply(ex, plan):
    drawing = ex._qi(ex.model, "DrawingDoc")
    keys = [(row["sheet"], row["view"], row["name"]) for row in plan]
    protected = _protected(ex, drawing, keys)
    by_sheet = defaultdict(list)
    for key, row in zip(keys, plan, strict=True):
        by_sheet[key[0]].append((key, row))
    initial_sheet = drawing.GetCurrentSheet().GetName()
    measured = {}
    try:
        for sheet, group in by_sheet.items():
            if not drawing.ActivateSheet(sheet):
                raise OpFailed(f"Cannot activate drawing sheet {sheet}")
            entries = _index(ex, drawing)
            rebuilds = []
            for key, row in group:
                if row["mode"] == "move":
                    if not entries[key][2].SetPosition2(*(value * MM for value in row["position_mm"]), 0.):
                        raise OpFailed(f"Cannot move BOM balloon {key}")
                    measured[key] = {**row, "saved_name": key[2]}
                else:
                    rebuilds.append((key, row))
            if not rebuilds:
                continue
            replace_keys = [key for key, _ in rebuilds]
            _select(ex, entries, replace_keys)
            ex.model.RemoveGroups()
            entries = _index(ex, drawing)
            targets = [_read_balloon(ex, key, entries[key]) for key in replace_keys]
            _select(ex, entries, replace_keys)
            if not ex.model.Extension.DeleteSelection2(0) or set(replace_keys) & _index(ex, drawing).keys():
                raise OpFailed(f"Cannot remove selected BOM balloons on {sheet}")
            for (key, row), (entity, owner, _) in zip(rebuilds, targets, strict=True):
                existing = set(_index(ex, drawing))
                insert_occurrence_balloon(ex, entries[key][0], owner, entity,
                                          (*(value * MM for value in row["tip_mm"]), 0.),
                                          (*(value * MM for value in row["position_mm"]), 0.), int(row["item"]),
                                          style=ex._k("swBS_Circular", 1), size=row["size"])
                new_keys = _index(ex, drawing).keys() - existing
                if len(new_keys) != 1 or next(iter(new_keys))[:2] != key[:2]:
                    raise OpFailed(f"Cannot identify the recreated BOM balloon {key}")
                measured[key] = {**row, "saved_name": next(iter(new_keys))[2]}
        if not ex.model.ForceRebuild3(False):
            raise OpFailed("SolidWorks could not rebuild the repaired drawing")
        measurements = [measured[key] for key in keys]
        verify(ex, measurements, protected)
    finally:
        ex.model.ClearSelection2(True)
        drawing.ActivateSheet(initial_sheet)
    return measurements, protected


def verify(ex, measurements, protected):
    drawing = ex._qi(ex.model, "DrawingDoc")
    entries = _index(ex, drawing)
    keys = [(row["sheet"], row["view"], row["saved_name"]) for row in measurements]
    if _protected(ex, drawing, keys) != protected:
        raise OpFailed("BOM balloon repair changed other drawing content or the BOM")
    result = []
    for key, row in zip(keys, measurements, strict=True):
        if key not in entries:
            raise OpFailed(f"Reopened drawing has no repaired BOM balloon {key}")
        _, _, observed = _read_balloon(ex, key, entries[key])
        actual = [value / MM for value in entries[key][2].GetPosition()[:2]]
        changes = [field for field in ("item", "instance", "reference", "configuration", "size", "entity_type")
                   if observed[field] != row[field]]
        if not all(math.isfinite(value) for value in actual) or math.dist(actual, row["position_mm"]) > POSITION_TOL_MM:
            changes.append(f"position {actual} mm vs {row['position_mm']} mm")
        if math.dist(observed["tip_mm"], row["tip_mm"]) > POSITION_TOL_MM:
            changes.append(f"leader tip {observed['tip_mm']} mm vs {row['tip_mm']} mm")
        if changes:
            raise OpFailed(f"Reopened BOM balloon {key} differs in {', '.join(changes)}")
        result.append({**row, "saved_position_mm": actual, "saved_tip_mm": observed["tip_mm"]})
    return result
