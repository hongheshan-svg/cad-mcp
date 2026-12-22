"""Translate the shared drawing plan into Inventor views and associative annotations."""
from __future__ import annotations

from html import escape
from math import dist, isclose, isfinite

from ...detailing import (REV_COLUMNS, VIEW_AXES, check_bom_association, dim_text_pos, notes_origin,
                         revision_rows, revision_table_origin)
from ...errors import CAPABILITY_UNSUPPORTED, NATIVE_ERROR, CadError
from ..base import BuildResult
from .adapter import MM, _destination, _items, _regen
from .bom import draw_assembly_bom, read_parts_lists

_CAMERAS = {
    "front": ((0, -1, 0), (0, 0, 1)), "back": ((0, 1, 0), (0, 0, 1)),
    "top": ((0, 0, 1), (0, 1, 0)), "bottom": ((0, 0, -1), (0, 1, 0)),
    "left": ((-1, 0, 0), (0, 0, 1)), "right": ((1, 0, 0), (0, 0, 1)),
    "iso": ((1, -1, 1), (-1, 1, 2)),
}
_TITLE = "CADMCP_DrawingTitle"
_REVISION = "CADMCP_DrawingRevision"
_REVISION_TABLE = "更改记录"
_REVISION_FIELDS = ("rev", "description", "date", "by")


def _xy(point):
    return point.X / MM, point.Y / MM


def _closest(candidates, point, ref):
    if not candidates:
        raise CadError(NATIVE_ERROR, f"No native geometry in Inventor for {ref}")
    nearest = min(candidates, key=lambda item: dist(point, item[0]))
    if dist(point, nearest[0]) > 0.08:
        raise CadError(NATIVE_ERROR, f"No native Inventor geometry at {point} mm for {ref}")
    return nearest[1]


def _drawing_curves(view):
    curves = view.DrawingCurves
    if not hasattr(curves, "Count"):
        curves = curves()  # makepy can expose this indexed COM property as a method.
    return list(_items(curves))


def _curve_points(curves, c):
    points = {"corners": [], "midpoints": [], "circles": []}
    for curve in curves:
        kind = curve.ProjectedCurveType
        if kind == c.kLineSegmentCurve2d:
            for p, intent in ((curve.StartPoint, c.kStartPointIntent), (curve.EndPoint, c.kEndPointIntent)):
                points["corners"].append((_xy(p), (curve, intent)))
            points["midpoints"].append((_xy(curve.MidPoint), (curve, c.kMidPointIntent)))
        elif kind == c.kCircleCurve2d:
            points["circles"].append((_xy(curve.CenterPoint), (curve, c.kCenterPointIntent)))
    return points


def _project(view, tg, midpoint, axes, coordinates):
    xyz = list(midpoint)
    for axis, value in zip(axes, coordinates):
        xyz["xyz".index(axis[-1])] = -value if axis.startswith("-") else value
    return _xy(view.ModelToSheetSpace(tg.CreatePoint(*(value * MM for value in xyz))))


def _create_view(sheet, model, plan_view, adapter, midpoint, *, orientation=None, show_hidden=False):
    tg, c = adapter.app.TransientGeometry, adapter.c
    look, up = orientation or _CAMERAS[plan_view.type]
    distance = max(model.ComponentDefinition.RangeBox.MaxPoint.DistanceTo(model.ComponentDefinition.RangeBox.MinPoint), 1.) * 4
    target = [value * MM for value in midpoint]
    camera = adapter.app.TransientObjects.CreateCamera()
    camera.SceneObject = model.ComponentDefinition
    camera.ViewOrientationType = c.kArbitraryViewOrientation
    camera.Perspective = False
    camera.Target = tg.CreatePoint(*target)
    camera.Eye = tg.CreatePoint(*(value + distance * axis for value, axis in zip(target, look)))
    camera.UpVector = tg.CreateUnitVector(*up)
    style = c.kHiddenLineDrawingViewStyle if show_hidden else c.kHiddenLineRemovedDrawingViewStyle
    view = sheet.DrawingViews.AddBaseView(model, tg.CreatePoint2d(*(value * MM for value in plan_view.origin_on_sheet)),
                                          plan_view.scale, c.kArbitraryViewOrientation, style, "", camera)
    view.Name = plan_view.type
    return view


def _tag(dimension, c, dim, kind):
    tags = dimension.AttributeSets.Add("CADMCP")
    for name, value in (("Ref", dim.ref), ("View", dim.view), ("Kind", kind)):
        tags.Add(name, c.kStringType, value)


def _extent_intent(corners, point, axis, ref):
    candidates = [candidate for candidate in corners if abs(candidate[0][axis] - point[axis]) <= 0.08]
    if not candidates:
        raise CadError(NATIVE_ERROR, f"No native Inventor edge at the projected extent for {ref}: {point}")
    return min(candidates, key=lambda candidate: dist(candidate[0], point))[1]


def _native_dimension(dim, view, sheet, curves, adapter, midpoint, *, assembly=False):
    tg, c = adapter.app.TransientGeometry, adapter.c
    extra = dim.extra or {}
    dims = sheet.DrawingDimensions
    alignment = {"h": c.kHorizontalDimensionType, "v": c.kVerticalDimensionType}
    axes = VIEW_AXES[dim.view]
    if dim.kind == "callout":
        label, hole = extra["label"], extra["through_diameter"]
        center = _project(view, tg, midpoint, axes, dim.at)
        edge, _ = _closest(curves["circles"], center, dim.ref)
        note = sheet.DrawingNotes.HoleThreadNotes.Add(tg.CreatePoint2d(*(v * MM for v in label["text_at"])), edge)
        if not note.IsHoleNote:
            raise CadError(NATIVE_ERROR, f"Inventor did not identify the native hole for {dim.ref}")
        note.QuantityDefinition = c.kNumberOfHolesInFeature
        return note, "diameter", hole["mm"]

    origin = tg.CreatePoint2d(*(v * MM for v in dim_text_pos(extra)))
    orient = alignment[extra["orient"]]
    if dim.kind == "ordinate":
        datum = _closest(curves["corners"], extra["ordinate_datum_corner"], dim.ref)
        if not view.HasOriginIndicator:
            view.CreateOriginIndicator(sheet.CreateGeometryIntent(*datum))
        target = datum
        if dim.value:
            point = _project(view, tg, midpoint, axes, dim.at)
            group = "circles" if extra.get("ordinate_arc") else "corners"
            target = _closest(curves[group], point, dim.ref)
        native = dims.OrdinateDimensions.Add(sheet.CreateGeometryIntent(*target), origin, orient)
        return native, "ordinate", dim.value

    if extra.get("pitch"):
        intents = [sheet.CreateGeometryIntent(*_closest(curves["circles"], p, dim.ref)) for p in extra["sheet_pts"]]
    elif assembly:
        axis = 0 if extra["orient"] == "h" else 1
        intents = [sheet.CreateGeometryIntent(*_extent_intent(curves["corners"], p, axis, dim.ref))
                   for p in extra["sheet_pts"]]
    else:
        intents = [sheet.CreateGeometryIntent(*_closest(curves["midpoints"], p, dim.ref)) for p in extra["sheet_pts"]]
    native = dims.GeneralDimensions.AddLinear(origin, *intents, orient)
    return native, "linear", dim.value


def _tagged(collection, name):
    tagged = [obj for obj in _items(collection)
              if (attributes := getattr(obj, "AttributeSets", None)) is not None and attributes.NameIsUsed(name)]
    if len(tagged) > 1:
        raise CadError(NATIVE_ERROR, f"Inventor drawing has duplicate {name} objects")
    return tagged[0] if tagged else None


def _revision_cells(plan):
    return [tuple(str(row.get(key, "")) for key in _REVISION_FIELDS) for row in revision_rows(plan)]


def _revision_text(title, plan):
    designer = plan.title_block["designer"]
    original = title.AttributeSets.Item(_TITLE).Item("Designer").Value
    label = f"版本 {plan.title_block['revision']}"
    return f"{label} 设计 {designer}" if designer and not original else label


def _write_revision(sheet, tg, plan, title):
    notes = sheet.DrawingNotes.GeneralNotes
    if plan.title_block.get("revision"):
        text = escape(_revision_text(title, plan))
        if note := _tagged(notes, _REVISION):
            note.FormattedText = text
        else:
            position = tg.CreatePoint2d(title.Position.X, title.RangeBox.MinPoint.Y - 3 * MM)
            notes.AddFitted(position, text).AttributeSets.Add(_REVISION)
    rows = _revision_cells(plan)
    if not rows:
        return 0
    tables = sheet.CustomTables
    x, y = revision_table_origin(plan)
    position = tg.CreatePoint2d(x * MM, (y + 7 * (len(rows) + 2)) * MM)
    if previous := _tagged(tables, _REVISION):
        old = previous.Position
        position = tg.CreatePoint2d(old.X, old.Y + 7 * (len(rows) - previous.Rows.Count) * MM)
        previous.Delete()
    table = tables.Add(_REVISION_TABLE, position, len(REV_COLUMNS), len(rows), tuple(title for title, _ in REV_COLUMNS),
                       tuple(value for row in rows for value in row), tuple(width * MM for _, width in REV_COLUMNS))
    table.AttributeSets.Add(_REVISION)
    return table.Rows.Count


def read_revision_count(sheet):
    tables = getattr(sheet, "CustomTables", None)
    if tables is None:
        return 0
    table = _tagged(tables, _REVISION)
    if table is not None:
        return table.Rows.Count
    if _tagged(sheet.DrawingNotes.GeneralNotes, _TITLE) is None:
        return sum(table.Rows.Count for table in _items(tables) if table.Title == _REVISION_TABLE)
    return 0


def _release_sheet(doc):
    owners = [sheet for sheet in _items(doc.Sheets) if _tagged(sheet.DrawingNotes.GeneralNotes, _TITLE) is not None]
    if len(owners) != 1:
        raise CadError(NATIVE_ERROR, "Inventor drawing must retain one managed title block to record its revision")
    return owners[0]


def verify_revision(doc, plan):
    sheet = _release_sheet(doc)
    notes = sheet.DrawingNotes.GeneralNotes
    title, note = _tagged(notes, _TITLE), _tagged(notes, _REVISION)
    table = _tagged(sheet.CustomTables, _REVISION)
    if title is None or note is None or str(note.Text) != _revision_text(title, plan) or table is None:
        raise CadError(NATIVE_ERROR, "Inventor drawing did not retain its managed release title and revision table")
    rows = [tuple(str(row.Item(i).Value) for i in range(1, len(REV_COLUMNS) + 1))
            for row in _items(table.Rows) if row.Visible]
    if rows != _revision_cells(plan):
        raise CadError(NATIVE_ERROR, "Inventor drawing revision table does not match the release history")


def stamp_revision(adapter, doc, plan):
    from . import shaft_drawing

    sheet = _release_sheet(doc)
    notes = sheet.DrawingNotes.GeneralNotes
    title = _tagged(notes, _TITLE)
    original = read_drawing(doc, adapter.c, adapter=adapter)
    annotations = {item["name"] for item in (*original["dimensions"], *original.get("bend_notes", ()))
                   if item["associative"] and item.get("nominal", True)}
    if (original["dangling"] or original["view_count"] < len(plan.views)
            or {dim.ref for dim in plan.dims} - annotations):
        raise CadError(NATIVE_ERROR, "Inventor drawing is missing planned views or associative annotations")
    preserved_notes = [str(note.Text) for note in _items(notes)
                       if not note.AttributeSets.NameIsUsed(_REVISION)]
    count = _write_revision(sheet, adapter.app.TransientGeometry, plan, title)
    shaft_drawing.set_revision_count(doc, count)
    adapter._update(doc)
    verify_revision(doc, plan)
    current = read_drawing(doc, adapter.c, adapter=adapter)
    state_keys = original.keys() - {"note_texts", "revision_rows"}
    if any(current[key] != original[key] for key in state_keys) or preserved_notes != [
        str(note.Text) for note in _items(notes) if not note.AttributeSets.NameIsUsed(_REVISION)
    ]:
        raise CadError(NATIVE_ERROR, "Inventor revision changed native views or annotations")


def _draw_text(sheet, tg, c, plan):
    def note(x, y, lines):
        return sheet.DrawingNotes.GeneralNotes.AddFitted(tg.CreatePoint2d(x * MM, y * MM), "<Br/>".join(map(escape, lines)))

    tb = plan.title_block
    title = [tb["name"], f"图号 {tb['part_no']}    比例 {tb['scale']}    {tb['projection']}",
             f"材料 {tb['material']}    {tb['sheet']}", f"设计 {tb['designer']}    日期 {tb['date']}"]
    native_title = note(plan.sheet_size[0] - 175, 48, title)
    native_title.AttributeSets.Add(_TITLE).Add("Designer", c.kStringType, tb["designer"])
    notes = list(plan.notes)
    if tb.get("surface_finish"):
        notes.insert(0, f"其余表面 Ra {tb['surface_finish']}")
    x, y = notes_origin(plan)
    if notes:
        note(x, y + 4 * (len(notes) - 1), notes)
    return _write_revision(sheet, tg, plan, native_title)


def build_drawing(adapter, plan, model_file, out_dir, model):
    from . import shaft_drawing, sheet_metal_drawing
    from .plate import read_positioned_plate
    from .plate_drawing import record_ordinate

    assembly = plan.model_kind == "assembly"
    shaft = plan.layout == "shaft"
    sheet_metal = not assembly and model.base_type == "sheet_metal"
    if shaft:
        shaft_drawing.validate(plan, model)
    elif (plan.model_kind not in {"part", "assembly"} or plan.layout in {"gear", "weldment"}
            or plan.sections or plan.asm_section or plan.hole_table or not plan.views
            or any((v.type not in _CAMERAS and not (sheet_metal and v.type == "flat_pattern")) or v.breaks for v in plan.views)
            or (assembly and any(d.kind != "linear" or not d.ref.startswith("overall_") for d in plan.dims))
            or any(d.kind not in {"linear", "ordinate", "callout"} or
                   (d.kind == "callout" and not (d.extra or {}).get("through_diameter")
                    and not (sheet_metal and d.view == "flat_pattern" and d.ref.startswith("bend"))) for d in plan.dims)):
        raise CadError(CAPABILITY_UNSUPPORTED, "Inventor drawings support basic plate, sheet-metal and assembly dimensions")
    path = _destination(out_dir, plan.name, adapter.ext["drawing"])
    with adapter._document(model_file) as source:
        plate = read_positioned_plate(adapter, source) if not (shaft or assembly or sheet_metal) else None
        doc = adapter._new_document("drawing")
        try:
            tg, c = adapter.app.TransientGeometry, adapter.c
            old_sheets = list(_items(doc.Sheets))
            sheet = doc.Sheets.Add(c.kCustomDrawingSheetSize, c.kDefaultPageOrientation, plan.sheet,
                                   *(n * MM for n in plan.sheet_size))
            for old in old_sheets:
                old.Delete()
            sheet.Activate()
            sheet.AddDefaultBorder()
            b = model.bbox
            midpoint = ((b.xmin + b.xmax) / 2, (b.ymin + b.ymax) / 2, (b.zmin + b.zmax) / 2)
            bend_notes = set()
            if shaft:
                verified = shaft_drawing.make(adapter, doc, sheet, source, plan, model)
            else:
                views = {v.type: _create_view(sheet, source, v, adapter, midpoint) for v in plan.views if v.type != "flat_pattern"}
                if sheet_metal:
                    from .sheet_metal import blank_from_report, read_sheet_metal

                    measured = read_sheet_metal(adapter, source)
                    if measured is None:
                        raise CadError(NATIVE_ERROR, "Inventor sheet-metal drawing requires a verified native flat pattern")
                    flat = next(v for v in plan.views if v.type == "flat_pattern")
                    views["flat_pattern"], bends = sheet_metal_drawing.create_flat_view(
                        adapter, doc, sheet, source, flat, blank_from_report(measured))
                    tags = doc.AttributeSets.Add("CADMCP_SheetDrawing")
                    names = [d.ref for d in plan.dims if d.view == "flat_pattern" and d.kind == "callout"]
                    tags.Add("BendNotes", c.kStringType, " ".join(names))
                adapter._update(doc)
                curve_points = {name: _curve_points(_drawing_curves(views[name]), c) for name in {d.view for d in plan.dims}}
                verified = {}
                for dim in plan.dims:
                    if dim.view == "flat_pattern":
                        sheet_metal_drawing.dimension_flat(adapter, sheet, dim, curve_points[dim.view]["corners"], bends)
                        if dim.kind == "callout":
                            bend_notes.add(dim.ref)
                        else:
                            verified[dim.ref] = dim.value
                        continue
                    native, kind, expected = _native_dimension(dim, views[dim.view], sheet, curve_points[dim.view],
                                                               adapter, midpoint, assembly=assembly or sheet_metal)
                    _tag(native, c, dim, kind)
                    if plate is not None:
                        record_ordinate(doc, native, c, dim, plate)
                    verified[dim.ref] = expected
            if assembly:
                main = views[plan.views[0].type]
                draw_assembly_bom(sheet, main, plan, _drawing_curves(main) if plan.balloons else (), adapter)
            revisions = _draw_text(sheet, tg, c, plan)
            adapter._update(doc)
            report = read_drawing(doc, c, adapter=adapter)
            actual, unresolved = adapter._native_references(doc)
            if actual != [model_file.resolve()] or unresolved:
                raise CadError(NATIVE_ERROR, f"Inventor did not attach the drawing to {model_file}: {actual}, {unresolved}")
            for row in report["dimensions"]:
                expected = verified.get(row["name"])
                if expected is not None and (not row["associative"] or not row["nominal"] or
                                            not isclose(row["value_mm"], expected, rel_tol=1e-6, abs_tol=0.01)):
                    raise CadError(NATIVE_ERROR, f"Inventor drawing dimension differs from the plan: {row}, expected {expected:g} mm")
            if set(verified) - {d["name"] for d in report["dimensions"]} or report["view_count"] != len(plan.views):
                raise CadError(NATIVE_ERROR, "Inventor did not retain all planned views and dimensions")
            if bend_notes != {row["name"] for row in report.get("bend_notes", ()) if row["associative"] and row["direction"] == "up"}:
                raise CadError(NATIVE_ERROR, "Inventor did not retain the planned native bend notes")
            rendered = {"dim_refs": [*verified, *sorted(bend_notes)], "revision_rows": revisions}
            if assembly:
                rendered.update(bom_rows=report["bom_rows"], balloon_items=report["balloon_items"])
                errors = [finding["message"] for finding in check_bom_association(plan, rendered)
                          if finding["severity"] == "error"]
                if errors:
                    raise CadError(NATIVE_ERROR, "Inventor BOM readback failed: " + " / ".join(errors))
            adapter._save_as(doc, path)
            return BuildResult(path, _regen(), extra={"rendered": rendered})
        except CadError:
            raise
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"Inventor drawing build failed for {path.name}: {exc}") from exc
        finally:
            doc.Close(True)


def read_drawing(doc, c, *, adapter=None, refresh_shaft=False):
    if adapter is not None:
        from . import shaft_drawing

        report = shaft_drawing.read(adapter, doc, refresh=refresh_shaft)
        if report is not None:
            return report
    attributes = getattr(doc, "AttributeSets", None)
    sheet_metal = attributes is not None and attributes.NameIsUsed("CADMCP_SheetDrawing")
    if sheet_metal:
        from .sheet_metal_drawing import flat_dimensions_match, read_bend_notes, read_flat_view

    dimensions, notes = [], []
    bend_notes = []
    flat_geometry = []
    bom_rows, balloons = [], []
    view_count, dangling, revisions = 0, 0, 0
    for sheet in _items(doc.Sheets):
        view_count += sheet.DrawingViews.Count
        revisions += read_revision_count(sheet)
        if sheet_metal:
            flat_views = {view.Name: (view, read_flat_view(adapter, view))
                          for view in _items(sheet.DrawingViews) if view.IsFlatPatternView}
            flat_geometry.extend(blank for _, blank in flat_views.values())
            bend_notes.extend(read_bend_notes(sheet, flat_views, c))
        notes.extend(str(note.Text) for note in _items(sheet.DrawingNotes.GeneralNotes))
        rows, attached_balloons, detached_balloons = read_parts_lists(sheet, c)
        bom_rows.extend(rows)
        balloons.extend(attached_balloons)
        dangling += detached_balloons
        seen = set()
        for collection, kind in ((sheet.DrawingDimensions.GeneralDimensions, "linear"),
                                 (sheet.DrawingDimensions.OrdinateDimensions, "ordinate"),
                                 (sheet.DrawingNotes.HoleThreadNotes, "diameter")):
            for dim in _items(collection):
                if not dim.Attached:
                    dangling += 1
                    continue
                if dim.AttributeSets.NameIsUsed("CADMCP"):
                    tags = dim.AttributeSets.Item("CADMCP")
                    name, view, kind_ = (str(tags.Item(key).Value) for key in ("Ref", "View", "Kind"))
                    if name in seen:
                        continue
                    seen.add(name)
                else:
                    if kind == "linear" and dim.Type not in {c.kDiameterGeneralDimensionObject, c.kLinearGeneralDimensionObject}:
                        continue
                    kind_ = "diameter" if kind == "linear" and dim.Type == c.kDiameterGeneralDimensionObject else kind
                    name, view = f"{sheet.Name}:{len(dimensions) + 1}", ""
                value = float(dim.ModelValue) / MM
                if isfinite(value):
                    dimensions.append({"name": name, "view": view, "kind": kind_, "value_mm": value, "associative": True,
                                       "nominal": not dim.HideValue and not dim.ModelValueOverridden})
    result = {"view_count": view_count, "dimensions": dimensions, "note_texts": notes, "dangling": dangling,
              "bom_rows": bom_rows, "balloon_items": [row["item"] for row in balloons], "balloons": balloons,
              "revision_rows": revisions}
    if sheet_metal:
        flat_count = len(flat_geometry)
        expected_bends = set(str(attributes.Item("CADMCP_SheetDrawing").Item("BendNotes").Value).split())
        seen_bends = {row["name"] for row in bend_notes if row["associative"] and row["direction"] == "up" and row["text"]}
        result.update(bend_notes=bend_notes, flat_pattern_views=flat_count)
        result["dangling"] += len(expected_bends ^ seen_bends) + len(bend_notes) - len(seen_bends) + int(flat_count != 1)
        if flat_count == 1:
            result["flat_geometry"] = flat_geometry[0].report()
            if expected_bends and not flat_dimensions_match(flat_geometry[0], dimensions):
                raise CadError(NATIVE_ERROR, "Inventor flat drawing dimensions no longer match its developed geometry")
    if adapter is not None and attributes is not None:
        from .plate_drawing import MARKER, validate_ordinates

        if attributes.NameIsUsed(MARKER):
            validate_ordinates(adapter, doc)
    return result
