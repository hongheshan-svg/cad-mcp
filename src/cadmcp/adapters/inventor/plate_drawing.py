"""Revise controlled hole ordinates on the existing Inventor drawing sheet."""
from __future__ import annotations

import json
from dataclasses import replace
from math import dist, isclose, isfinite

from ...detailing import VIEW_AXES, dim_text_pos, vc
from ...errors import CAPABILITY_UNSUPPORTED, NATIVE_ERROR, CadError
from .adapter import MM, _items
from . import drawing as _drawing  # _native_dimension 调用时再取：本模块按需导入，导入时若被临时替换会被永久绑定
from .drawing import _curve_points, _drawing_curves, _release_sheet, _tag, _xy, read_drawing

MARKER = "CADMCP_PlateDrawing"
MEMBERS = "PlateHoleMembers"
COORD_TOLERANCE = 0.002
PICK_TOLERANCE = 0.08


def _drawing_views(doc):
    sheet = _release_sheet(doc)
    views = {str(view.Name): view for view in _items(sheet.DrawingViews)}
    if doc.Sheets.Count != 1 or not views or len(views) != sheet.DrawingViews.Count:
        raise CadError(CAPABILITY_UNSUPPORTED, "Inventor plate revision requires one managed sheet with distinct views")
    return sheet, views


def plate_drawing_views(doc):
    return list(_drawing_views(doc)[1])


def _hole_point(hole, metrics, view):
    top = metrics["bbox_bounds_mm"][-1 if view == "top" else -2]
    return (*hole["center_mm"], top)


def _binding(dim, metrics):
    if dim.view not in {"top", "bottom"} or dim.axis not in VIEW_AXES[dim.view]:
        raise CadError(CAPABILITY_UNSUPPORTED, f"Inventor cannot bind plate ordinate {dim.ref} in {dim.view}")
    holes = metrics["through_holes"]
    axes = VIEW_AXES[dim.view]
    hits = [hole for hole in holes if dist(dim.at, tuple(vc(_hole_point(hole, metrics, dim.view), ax) for ax in axes)) <= COORD_TOLERANCE]
    if len(hits) != 1:
        raise CadError(NATIVE_ERROR, f"Inventor cannot identify the model hole for {dim.ref}")
    reference = vc(_hole_point(hits[0], metrics, dim.view), dim.axis)
    members = [hole for hole in holes if isclose(vc(_hole_point(hole, metrics, dim.view), dim.axis), reference,
                                                 rel_tol=0, abs_tol=COORD_TOLERANCE)]
    return members


def _keys(holes):
    return [[hole["name"], hole["position_index"]] for hole in holes]


def _set_members(tags, c, axis, holes):
    value = json.dumps([axis, _keys(holes)], ensure_ascii=False, separators=(",", ":"))
    if tags.NameIsUsed(MEMBERS):
        tags.Item(MEMBERS).Value = value
    else:
        tags.Add(MEMBERS, c.kStringType, value)


def record_ordinate(doc, native, c, dim, metrics):
    if dim.kind == "ordinate" and dim.extra.get("ordinate_arc"):
        _set_members(native.AttributeSets.Item("CADMCP"), c, dim.axis, _binding(dim, metrics))
        if not doc.AttributeSets.NameIsUsed(MARKER):
            doc.AttributeSets.Add(MARKER)


def _placed_point(adapter, view, xyz):
    tg = adapter.app.TransientGeometry
    return _xy(view.ModelToSheetSpace(tg.CreatePoint(*(value * MM for value in xyz))))


def _intent_matches(adapter, native, view, name, metrics, holes):
    point = native.Intent.PointOnSheet
    return point is not None and any(dist(_xy(point), _placed_point(adapter, view, _hole_point(hole, metrics, name))) <= PICK_TOLERANCE
                                     for hole in holes)


def _tagged_ordinates(sheet):
    for dim in _items(sheet.DrawingDimensions.OrdinateDimensions):
        if dim.AttributeSets.NameIsUsed("CADMCP"):
            yield dim, dim.AttributeSets.Item("CADMCP")


def _circle_intent(native, constants):
    return native.Attached and getattr(native.Intent.Geometry, "ProjectedCurveType", None) == constants.kCircleCurve2d


def validate_ordinates(adapter, doc):
    from .plate import read_positioned_plate

    sheet, views = _drawing_views(doc)
    measurements = {}
    for dim, tags in _tagged_ordinates(sheet):
        if not tags.NameIsUsed(MEMBERS):
            if _circle_intent(dim, adapter.c):
                raise CadError(NATIVE_ERROR, "Inventor plate drawing lost an ordinate's managed hole associations")
            continue
        name, ref = (str(tags.Item(key).Value) for key in ("View", "Ref"))
        axis, members = json.loads(tags.Item(MEMBERS).Value)
        view = views.get(name)
        if not members or view is None or name not in {"top", "bottom"} or axis not in VIEW_AXES[name]:
            raise CadError(NATIVE_ERROR, f"Inventor ordinate {ref} lost its managed plate association")
        if name not in measurements:
            native = view.ReferencedDocumentDescriptor.ReferencedDocument
            metrics = read_positioned_plate(adapter, native)
            if metrics is None:
                raise CadError(NATIVE_ERROR, f"Inventor {name} lost its controlled plate model")
            measurements[name] = metrics
        metrics = measurements[name]
        indexed = dict(zip(map(tuple, _keys(metrics["through_holes"])), metrics["through_holes"], strict=True))
        holes = [indexed[key] for member in members if (key := tuple(member)) in indexed]
        offset = 2 * "xyz".index(axis[-1])
        low, high = metrics["bbox_bounds_mm"][offset:offset + 2]
        datum = -high if axis.startswith("-") else low
        values = [vc(_hole_point(hole, metrics, name), axis) - datum for hole in holes]
        horizontal, _ = VIEW_AXES[name]
        direction = adapter.c.kHorizontalDimensionType if axis == horizontal else adapter.c.kVerticalDimensionType
        if (len(holes) != len(members) or not dim.Attached or dim.HideValue or dim.ModelValueOverridden
                or dim.DimensionType != direction
                or any(not isclose(value, float(dim.ModelValue) / MM, rel_tol=0, abs_tol=0.01) for value in values)
                or max(values) - min(values) > COORD_TOLERANCE
                or not _intent_matches(adapter, dim, view, name, metrics, holes)):
            raise CadError(NATIVE_ERROR, f"Inventor ordinate {ref} no longer locates every original hole")


def _sheet_layout(adapter, planned, view, midpoint, datum):
    center = _placed_point(adapter, view, midpoint)
    scale = float(view.Scale)
    if not isfinite(scale) or scale <= 0 or not view.HasOriginIndicator or not view.OriginIndicator.Attached:
        raise CadError(NATIVE_ERROR, f"Inventor view {planned.type} lost its native ordinate origin")
    for i, axis in enumerate(VIEW_AXES[planned.type]):
        xyz = list(midpoint)
        xyz["xyz".index(axis[-1])] += -1 if axis.startswith("-") else 1
        expected = tuple(value + (scale if index == i else 0) for index, value in enumerate(center))
        if dist(_placed_point(adapter, view, xyz), expected) > COORD_TOLERANCE:
            raise CadError(NATIVE_ERROR, f"Inventor view {planned.type} no longer uses the planned projection")
    ratio = scale / planned.scale

    def place(point):
        return tuple(new + (value - old) * ratio for value, old, new in zip(point, planned.origin_on_sheet, center))

    origin = view.OriginIndicator.Intent.PointOnSheet
    if origin is None or dist(_xy(origin), place(datum)) > PICK_TOLERANCE:
        raise CadError(NATIVE_ERROR, f"Inventor view {planned.type} changed its native ordinate datum")
    return place


def revise_ordinates(adapter, doc, plan, model, source):
    from .plate import read_positioned_plate

    sheet, views = _drawing_views(doc)
    if list(views) != [view.type for view in plan.views]:
        raise CadError(CAPABILITY_UNSUPPORTED, "Inventor plate revision requires unchanged drawing views")
    metrics = read_positioned_plate(adapter, source)
    if metrics is None:
        raise CadError(NATIVE_ERROR, "Inventor plate revision could not verify its native hole geometry")
    adapter._update(doc)
    old = {}
    for native, tags in _tagged_ordinates(sheet):
        if tags.NameIsUsed(MEMBERS) or _circle_intent(native, adapter.c):
            ref = str(tags.Item("Ref").Value)
            if ref in old or native.IsOrdinateSetMember:
                raise CadError(CAPABILITY_UNSUPPORTED, f"Inventor plate ordinate {ref} is not a distinct managed dimension")
            old[ref] = native, tags
    wanted = [dim for dim in plan.dims if dim.kind == "ordinate" and dim.extra.get("ordinate_arc")]
    other = {dim.ref for dim in plan.dims} - {dim.ref for dim in wanted}
    if other & old.keys():
        raise CadError(NATIVE_ERROR, "Inventor planned a different kind of dimension for an existing plate ordinate")
    bbox = model.bbox
    midpoint = tuple((getattr(bbox, f"{axis}min") + getattr(bbox, f"{axis}max")) / 2 for axis in "xyz")
    planned = {view.type: view for view in plan.views}
    curves, kept, added = {}, [], []
    for dim in wanted:
        view = views[dim.view]
        members = _binding(dim, metrics)
        place = _sheet_layout(adapter, planned[dim.view], view, midpoint, dim.extra["ordinate_datum_corner"])
        direction = adapter.c.kHorizontalDimensionType if dim.extra["orient"] == "h" else adapter.c.kVerticalDimensionType
        for ref in sorted(old, key=lambda ref: (ref != dim.ref, ref)):
            native, tags = old[ref]
            if (str(tags.Item("View").Value) == dim.view and native.Attached and not native.HideValue and not native.ModelValueOverridden
                    and native.DimensionType == direction and isclose(float(native.ModelValue) / MM, dim.value, rel_tol=0, abs_tol=0.01)
                    and _intent_matches(adapter, native, view, dim.view, metrics, members)):
                kept.append((tags, dim, members))
                del old[ref]
                break
        else:
            extra = {**dim.extra, "ordinate_datum_corner": place(dim.extra["ordinate_datum_corner"]),
                     "sheet_pos": place(dim_text_pos(dim.extra))}
            extra.pop("text_x", None)
            extra.pop("text_y", None)
            if dim.view not in curves:
                curves[dim.view] = _curve_points(_drawing_curves(view), adapter.c)
            added.append((replace(dim, extra=extra), members))
    for native, _ in old.values():
        native.Delete()
    for tags, dim, members in kept:
        tags.Item("Ref").Value = dim.ref
        _set_members(tags, adapter.c, dim.axis, members)
    for dim, members in added:
        native, kind, _ = _drawing._native_dimension(dim, views[dim.view], sheet, curves[dim.view], adapter, midpoint)
        _tag(native, adapter.c, dim, kind)
        _set_members(native.AttributeSets.Item("CADMCP"), adapter.c, dim.axis, members)
    if wanted and not doc.AttributeSets.NameIsUsed(MARKER):
        doc.AttributeSets.Add(MARKER)
    adapter._update(doc)


def verify_plate_revision(adapter, doc, plan):
    report = read_drawing(doc, adapter.c, adapter=adapter)
    actual = {row["name"]: row for row in report["dimensions"]}
    if report["dangling"] or any(dim.ref not in actual or not actual[dim.ref]["nominal"] for dim in plan.dims):
        raise CadError(NATIVE_ERROR, "Inventor plate revision lost planned associative dimensions")
    sheet, _ = _drawing_views(doc)
    expected_bindings = {dim.ref for dim in plan.dims if dim.kind == "ordinate" and dim.extra.get("ordinate_arc")}
    actual_bindings = {str(tags.Item("Ref").Value) for _, tags in _tagged_ordinates(sheet) if tags.NameIsUsed(MEMBERS)}
    if actual_bindings != expected_bindings or (expected_bindings and not doc.AttributeSets.NameIsUsed(MARKER)):
        raise CadError(NATIVE_ERROR, "Inventor plate revision lost its saved hole associations")
    for dim in plan.dims:
        kind, value = ("diameter", dim.extra["through_diameter"]["mm"]) if dim.kind == "callout" else (dim.kind, dim.value)
        row = actual[dim.ref]
        if row["kind"] != kind or row["view"] != dim.view or not isclose(row["value_mm"], value, rel_tol=0, abs_tol=0.01):
            raise CadError(NATIVE_ERROR, f"Inventor plate drawing dimension {dim.ref} differs from the plan")
    return report


def plate_drawing_content(doc):
    sheet, views = _drawing_views(doc)

    def position(point):
        return tuple(round(value, 6) for value in _xy(point))

    def datum(view):
        if view.HasOriginIndicator and (point := view.OriginIndicator.Intent.PointOnSheet) is not None:
            return view.OriginIndicator.Attached, position(point)
        return None

    layout = [(name, round(float(view.Scale), 9), position(view.Position), datum(view)) for name, view in views.items()]
    notes = [(str(note.FormattedText), position(note.Position)) for note in _items(sheet.DrawingNotes.GeneralNotes)]
    tables = [(str(table.Title), position(table.Position),
               [str(column.Title) for column in _items(table.Columns)],
               [(row.Visible, [str(row.Item(i).Value) for i in range(1, table.Columns.Count + 1)]) for row in _items(table.Rows)])
              for table in _items(sheet.CustomTables)]
    return layout, notes, tables
