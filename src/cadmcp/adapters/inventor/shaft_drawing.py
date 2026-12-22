"""Build and verify Inventor's associative shaft Draft views."""
from __future__ import annotations

import json
import math
import re
from dataclasses import replace
from html import escape

from ...detailing import continuous_shaft_axis_layout, dim_text_pos, revision_rows
from ...errors import CAPABILITY_UNSUPPORTED, NATIVE_ERROR, CadError
from ...standards import limit_deviations
from .adapter import MM, _items
from .drawing import _create_view, _tag, _xy

RECIPE = "CADMCP_ShaftDrawing"
STEP_DIMENSION = re.compile(r"step(\d+)_(len|dia)\Z")
BORE = "bore0_dia"
OVERALL = "overall_z"
SHEET_TOLERANCE = 0.08
MODEL_TOLERANCE = 0.02


def validate(plan, model):
    if (plan.model_kind != "part" or [v.type for v in plan.views] != ["front"] or plan.sections or plan.asm_section
            or plan.bom or plan.balloons or plan.axes or plan.hole_table or model.geotols or model.datums or model.roughness
            or any(v.breaks or v.detail or v.local_sections for v in plan.views)
            or any(d.view != "front" or d.kind not in {"linear", "diameter"}
                   or (d.ref not in {BORE, OVERALL} and not STEP_DIMENSION.fullmatch(d.ref))
                   or len((d.extra or {}).get("sheet_pts", ())) != 2 or dim_text_pos(d.extra) is None for d in plan.dims)
            or (plan.dims and any(math.isclose(a[1], b[1], abs_tol=MODEL_TOLERANCE)
                                 for a, b in zip(model.shaft_steps, model.shaft_steps[1:])))):
        raise CadError(CAPABILITY_UNSUPPORTED, "Inventor shaft drawings need a full-length view, visible shoulders and standard linear/diameter dimensions")


def _curves(view, feature=None):
    native = view.DrawingCurves
    if feature is not None:
        native = native(feature)
    elif not hasattr(native, "Count"):
        native = native()
    return list(_items(native)) if native is not None else []


def _segments(curves, c, *, hidden=False):
    for curve in curves:
        for segment in _items(curve.Segments):
            if (segment.GeometryType == c.kLineSegmentCurve2d and (hidden or (segment.Visible and not segment.HiddenLine))
                    and segment.StartPoint is not None and segment.EndPoint is not None):
                yield curve, _xy(segment.StartPoint), _xy(segment.EndPoint)


def _point(adapter, coordinates):
    return adapter.app.TransientGeometry.CreatePoint2d(*(v * MM for v in coordinates))


def _project(adapter, view, z, radial=0., depth=0.):
    xyz = adapter.app.TransientGeometry.CreatePoint(-radial * MM, depth * MM, z * MM)
    return _xy(view.ModelToSheetSpace(xyz))


def _projected_axes(adapter, view, total, scale):
    start, end = (_project(adapter, view, z) for z in (0, total))
    up = _project(adapter, view, 0, 1)
    normal = _project(adapter, view, 0, depth=1)
    if (not math.isclose(view.Scale, scale, rel_tol=0, abs_tol=1e-6)
            or math.dist(end, (start[0] + total * scale, start[1])) > SHEET_TOLERANCE
            or math.dist(up, (start[0], start[1] + scale)) > SHEET_TOLERANCE
            or math.dist(normal, start) > SHEET_TOLERANCE):
        raise CadError(NATIVE_ERROR, "Inventor did not retain the horizontal shaft axis and drawing scale")
    return start, end


def _breakout(adapter, view, source, metrics):
    c = adapter.c
    total = metrics["bbox_mm"][2]
    radius = metrics["shaft_bore_mm"] / 2
    feature = source.ComponentDefinition.Features.HoleFeatures.Item("BORE1")
    candidates = list(_segments(_curves(view, feature), c, hidden=True))
    x0, cy = _project(adapter, view, 0)
    x1, _ = _project(adapter, view, total)
    spread = radius * view.Scale
    # Prefer a projected circular bore rim. Its analytic normal defines the axis
    # even if Inventor splits the hidden silhouette into multiple segments.
    depth_curve = next((curve for curve, a, b in candidates
                        if any(max(abs(a[0] - rim), abs(b[0] - rim)) <= SHEET_TOLERANCE for rim in (x0, x1))
                        and math.dist(sorted((a[1], b[1])), (cy - spread, cy + spread)) <= SHEET_TOLERANCE), None)
    if depth_curve is None:
        depth_curve = next((curve for curve, a, b in candidates if abs(a[1] - b[1]) <= SHEET_TOLERANCE
                            and abs(abs(a[1] - cy) - spread) <= SHEET_TOLERANCE
                            and min(a[0], b[0]) <= x0 + SHEET_TOLERANCE and max(a[0], b[0]) >= x1 - SHEET_TOLERANCE), None)
    if depth_curve is None:
        raise CadError(NATIVE_ERROR, "Inventor could not use the native bore as the longitudinal section depth")
    margin = max(12., 0.25 * (x1 - x0))
    half_height = metrics["bbox_mm"][0] / 2 * view.Scale
    sketch = view.Sketches.Add()
    sketch.Edit()
    try:
        low = sketch.SheetToSketchSpace(_point(adapter, (x0 - margin, cy - half_height - margin)))
        high = sketch.SheetToSketchSpace(_point(adapter, (x1 + margin, cy + half_height + margin)))
        sketch.SketchLines.AddAsTwoPointRectangle(low, high)
    finally:
        sketch.ExitEdit()
    view.BreakOutOperations.Add(sketch.Profiles.AddForSolid(), depth_curve)
    view.ViewStyle = c.kHiddenLineRemovedDrawingViewStyle


def _geometry(ref, metrics):
    steps = metrics["shaft_steps"]
    total = metrics["bbox_mm"][2]
    if ref == OVERALL:
        return 0., total, total
    if ref == BORE and metrics["shaft_bore_mm"] is not None:
        return 0., total, metrics["shaft_bore_mm"]
    step = STEP_DIMENSION.fullmatch(ref)
    if not step or int(step[1]) >= len(steps):
        raise CadError(NATIVE_ERROR, f"Inventor shaft master no longer supplies {ref}")
    index = int(step[1])
    length, diameter = steps[index]
    start = sum(row[0] for row in steps[:index])
    return start, start + length, diameter if step[2] == "dia" else length


def _intent(adapter, sheet, segments, wanted, vertical, ref):
    axis = 1 if vertical else 0
    along = 1 - axis
    candidates = []
    for curve, first, last in segments:
        if abs(first[axis] - last[axis]) > SHEET_TOLERANCE:
            continue
        low, high = sorted((first[along], last[along]))
        pick = list(wanted)
        pick[axis] = first[axis]
        pick[along] = min(high, max(low, wanted[along]))
        if abs(pick[axis] - wanted[axis]) <= SHEET_TOLERANCE:
            candidates.append((math.dist(wanted, pick), curve, tuple(pick)))
    best = min(candidates, key=lambda row: row[0], default=None)
    if best is None or (vertical and best[0] > SHEET_TOLERANCE):
        raise CadError(NATIVE_ERROR, f"Inventor could not attach {ref} to the projected shaft edges")
    return sheet.CreateGeometryIntent(best[1], _point(adapter, best[2]))


def _tolerance(c, record, value):
    fit = record["fit"]
    if record["reference"]:
        return c.kReferenceTolerance, None
    if not fit or not fit["show_deviations"]:
        return c.kDefaultTolerance, None
    deviations = limit_deviations(value, fit["code"])
    if deviations is None:
        raise CadError(CAPABILITY_UNSUPPORTED, f"No verified fit deviations for {value:g}{fit['code']}")
    return c.kDeviationTolerance, deviations


def _dimension_format(annotation, c, record, value, *, write=False):
    fit = record["fit"]
    prefix = "Φ" if record["kind"] == "diameter" else ""
    code = fit["code"] if fit else ""
    text = f"{prefix}<DimensionValue/>{escape(code)}"
    tolerance = annotation.Tolerance
    kind, deviations = _tolerance(c, record, value)
    precision = 4 if deviations and any(abs(v * 1000 - round(v * 1000)) > 1e-6 for v in deviations) else 3
    if write:
        annotation.Text.FormattedText = text
        if kind == c.kReferenceTolerance:
            tolerance.SetToReference()
        elif deviations:
            tolerance.SetToDeviation(*(v * MM for v in deviations))
            annotation.TolerancePrecision = precision
        else:
            tolerance.SetToDefault()
    actual_text = str(annotation.Text.FormattedText).replace("<DimensionValue />", "<DimensionValue/>")
    if (actual_text.strip() != text or tolerance.ToleranceType != kind or
            (deviations and (annotation.TolerancePrecision != precision or not all(
                math.isclose(a / MM, b, rel_tol=0, abs_tol=1e-7)
                for a, b in zip((tolerance.Upper, tolerance.Lower), deviations))))):
        raise CadError(NATIVE_ERROR, "Inventor shaft dimension text, reference, or native fit deviations differ from the plan")
    result = {"prefix": "(" if record["reference"] else prefix, "suffix": ")" if record["reference"] else code}
    if fit:
        result["fit"] = {"code": code, "mode": "deviations" if deviations else "code"}
        if deviations:
            result["fit"].update(upper_mm=tolerance.Upper / MM, lower_mm=tolerance.Lower / MM, decimals=precision)
    return result


def _centerline(adapter, center, view, total, *, write=False):
    expected = [_project(adapter, view, z) for z in (-3., total + 3.)]
    if write:
        center.StartPoint = _point(adapter, expected[0])
        center.EndPoint = _point(adapter, expected[1])
    measured = sorted((_xy(center.StartPoint), _xy(center.EndPoint)))
    if (not center.Attached or not center.Visible or any(
            math.dist(actual, target) > SHEET_TOLERANCE for actual, target in zip(measured, expected))):
        raise CadError(NATIVE_ERROR, "Inventor shaft centerline is detached or no longer spans the model")
    return {"name": "shaft_axis", "view": "front", "axial_bounds_mm": [0., total], "associative": True}


def make(adapter, doc, sheet, source, plan, model):
    layout = continuous_shaft_axis_layout(plan, model)
    if layout is None:
        raise CadError(CAPABILITY_UNSUPPORTED, "Inventor could not fit the shaft centerline and its labels")
    label_y, shift = layout
    initial = plan.views[0]
    planned = replace(initial, origin_on_sheet=(initial.origin_on_sheet[0], initial.origin_on_sheet[1] - shift))
    metrics = adapter._read_solid(source, part=True)
    has_bore = bool(planned.full_section)
    if metrics.get("base_type") != "shaft" or bool(metrics["shaft_bore_mm"]) != has_bore:
        raise CadError(NATIVE_ERROR, "Inventor shaft drawing master differs from the planned shaft section")
    total = metrics["bbox_mm"][2]
    view = _create_view(sheet, source, planned, adapter, (0, 0, total / 2),
                        orientation=((0, -1, 0), (-1, 0, 0)), show_hidden=has_bore)
    adapter._update(doc)
    _projected_axes(adapter, view, total, planned.scale)
    actual_center = _project(adapter, view, total / 2)
    if math.dist(actual_center, planned.origin_on_sheet) > SHEET_TOLERANCE / 2:
        view.Position = _point(adapter, tuple(current + target - actual for current, target, actual in
                                               zip(_xy(view.Position), planned.origin_on_sheet, actual_center)))
        adapter._update(doc)
    if has_bore:
        _breakout(adapter, view, source, metrics)
        adapter._update(doc)
    c = adapter.c
    segments = list(_segments(_curves(view), c))
    dimensions, verified = {}, {}
    for dim in plan.dims:
        extra = dim.extra
        vertical = dim.kind == "diameter"
        picks = [_intent(adapter, sheet, segments, (x, y - shift), vertical, dim.ref)
                 for x, y in extra["sheet_pts"]]
        x, y = dim_text_pos(extra)
        pos = _point(adapter, (x, label_y.get(dim.ref, y) - shift))
        orient = c.kVerticalDimensionType if vertical else c.kHorizontalDimensionType
        native = sheet.DrawingDimensions.GeneralDimensions.AddLinear(pos, *picks, orient)
        _tag(native, c, dim, dim.kind)
        record = {"kind": dim.kind, "reference": bool(extra.get("reference")), "fit": extra.get("fit")}
        _dimension_format(native, c, record, dim.value, write=True)
        dimensions[dim.ref] = record
        verified[dim.ref] = dim.value
    axis = source.ComponentDefinition.WorkAxes.Item(3)
    center = sheet.Centerlines.AddByWorkFeature(axis, view)
    _centerline(adapter, center, view, total, write=True)
    recipe = {"section": has_bore, "scale": planned.scale, "dimensions": dimensions, "revisions": len(revision_rows(plan))}
    doc.AttributeSets.Add(RECIPE).Add("Plan", c.kStringType, json.dumps(recipe))
    return verified


def _section(adapter, view, metrics, start, end, expected):
    operations = view.BreakOutOperations
    if not expected:
        if operations.Count:
            raise CadError(NATIVE_ERROR, "Inventor solid shaft has an unexpected section")
        return None
    if operations.Count != 1 or operations.Item(1).DepthType != adapter.c.kToHoleBreakOutType:
        raise CadError(NATIVE_ERROR, "Inventor shaft drawing lost its bore-axis break out")
    sketch = operations.Item(1).Profile.Parent
    corners = [_xy(sketch.SketchToSheetSpace(vertex.Geometry))
               for edge in _items(sketch.SketchLines) for vertex in (edge.StartSketchPoint, edge.EndSketchPoint)]
    half = metrics["bbox_mm"][0] / 2 * view.Scale
    if (len(corners) != 8 or not (min(x for x, _ in corners) < start[0] < end[0] < max(x for x, _ in corners))
            or not (min(y for _, y in corners) < start[1] - half < start[1] + half < max(y for _, y in corners))):
        raise CadError(NATIVE_ERROR, "Inventor shaft section boundary does not enclose the complete outline")
    hatches = sum(region.HatchAreas.Count for region in _items(view.HatchRegions) if region.Visible)
    if hatches < 2:
        raise CadError(NATIVE_ERROR, "Inventor shaft section is missing material hatch areas")
    segments = list(_segments(_curves(view), adapter.c))
    walls = []
    for sign in (-1, 1):
        height = start[1] + sign * metrics["shaft_bore_mm"] / 2 * view.Scale
        spans = sorted(sorted((a[0], b[0])) for _, a, b in segments
                       if all(abs(p[1] - height) <= SHEET_TOLERANCE for p in (a, b)))
        cursor = start[0]
        for low, high in spans:
            if low <= cursor + SHEET_TOLERANCE:
                cursor = max(cursor, high)
        if abs(cursor - end[0]) > SHEET_TOLERANCE:
            raise CadError(NATIVE_ERROR, "Inventor shaft section does not show both full-length visible bore walls")
        walls.append({"height_mm": sign * metrics["shaft_bore_mm"] / 2, "axial_bounds_mm": [0., metrics["bbox_mm"][2]]})
    return {"view": "front", "axis_offset_mm": 0., "hatch_boundaries": hatches, "associative": True, "walls": walls}


def _read_dimension(adapter, view, native, ref, record, metrics, refresh):
    c = adapter.c
    low, high, value = _geometry(ref, metrics)
    vertical = record["kind"] == "diameter"
    orient = c.kVerticalDimensionType if vertical else c.kHorizontalDimensionType
    intents = (native.IntentOne, native.IntentTwo)
    if (not native.Attached or native.HideValue or native.ModelValueOverridden or native.DimensionType != orient
            or any(intent is None or intent.PointOnSheet is None or intent.Geometry.Parent.Name != view.Name for intent in intents)
            or not math.isclose(native.ModelValue / MM, value, abs_tol=MODEL_TOLERANCE)):
        raise CadError(NATIVE_ERROR, f"Inventor shaft dimension {ref} is detached, overridden or inconsistent with the model")
    points = [_xy(intent.PointOnSheet) for intent in intents]
    start, end = (_project(adapter, view, z) for z in (low, high))
    if vertical:
        expected = [start[1] - value / 2 * view.Scale, start[1] + value / 2 * view.Scale]
        attached = (all(start[0] - SHEET_TOLERANCE <= x <= end[0] + SHEET_TOLERANCE for x, _ in points)
                    and math.dist(sorted(y for _, y in points), expected) <= SHEET_TOLERANCE)
    else:
        attached = math.dist(sorted(x for x, _ in points), (start[0], end[0])) <= SHEET_TOLERANCE
    if not attached:
        raise CadError(NATIVE_ERROR, f"Inventor shaft dimension {ref} references the wrong projected edges")
    format_ = _dimension_format(native, c, record, value, write=refresh and bool(record["fit"]))
    return {"name": ref, "view": "front", "kind": record["kind"], "value_mm": native.ModelValue / MM,
            "associative": True, "nominal": True, **format_}


def set_revision_count(doc, count):
    if doc.AttributeSets.NameIsUsed(RECIPE):
        attribute = doc.AttributeSets.Item(RECIPE).Item("Plan")
        recipe = json.loads(attribute.Value)
        recipe["revisions"] = count
        attribute.Value = json.dumps(recipe)


def read(adapter, doc, *, refresh=False):
    from .drawing import read_revision_count

    tags = getattr(doc, "AttributeSets", None)
    if tags is None or not tags.NameIsUsed(RECIPE):
        return None
    recipe = json.loads(tags.Item(RECIPE).Item("Plan").Value)
    sheet = doc.Sheets.Item(1)
    view = sheet.DrawingViews.Item(1)
    if (doc.Sheets.Count != 1 or sheet.DrawingViews.Count != 1 or view.Name != "front" or not view.UpToDate
            or view.ViewStyle != adapter.c.kHiddenLineRemovedDrawingViewStyle or view.BreakOperations.Count):
        raise CadError(NATIVE_ERROR, "Inventor shaft drawing lost its current, full-length longitudinal view")
    source = view.ReferencedDocumentDescriptor.ReferencedDocument
    metrics = adapter._read_solid(source, part=True)
    if metrics.get("base_type") != "shaft" or bool(metrics["shaft_bore_mm"]) != recipe["section"]:
        raise CadError(NATIVE_ERROR, "Inventor shaft drawing references the wrong model or bore topology")
    total = metrics["bbox_mm"][2]
    start, end = _projected_axes(adapter, view, total, recipe["scale"])
    section = _section(adapter, view, metrics, start, end, recipe["section"])
    if sheet.Centerlines.Count != 1:
        raise CadError(NATIVE_ERROR, "Inventor shaft drawing lost its unique work-axis centerline")
    axis = sheet.Centerlines.Item(1)
    if axis.ModelWorkFeature is None or axis.ModelWorkFeature.Name != source.ComponentDefinition.WorkAxes.Item(3).Name:
        raise CadError(NATIVE_ERROR, "Inventor shaft centerline is attached to the wrong model axis")
    center = _centerline(adapter, axis, view, total, write=refresh)
    dimensions = []
    refs = set()
    for native in _items(sheet.DrawingDimensions.GeneralDimensions):
        if not native.AttributeSets.NameIsUsed("CADMCP"):
            continue
        ref = native.AttributeSets.Item("CADMCP").Item("Ref").Value
        if ref in refs or ref not in recipe["dimensions"]:
            raise CadError(NATIVE_ERROR, f"Inventor shaft drawing has an unexpected or duplicate dimension {ref}")
        refs.add(ref)
        dimensions.append(_read_dimension(adapter, view, native, ref, recipe["dimensions"][ref], metrics, refresh))
    if refs != recipe["dimensions"].keys():
        raise CadError(NATIVE_ERROR, "Inventor shaft drawing lost original native dimensions")
    notes = [str(note.Text) for note in _items(sheet.DrawingNotes.GeneralNotes)]
    revisions = read_revision_count(sheet)
    if revisions != recipe["revisions"]:
        raise CadError(NATIVE_ERROR, "Inventor shaft drawing lost its native revision table")
    return {"views": ["front"], "view_count": 1, "dimensions": dimensions, "note_texts": notes, "dangling": 0,
            "section": section, "centerlines": [center], "revision_rows": revisions}
