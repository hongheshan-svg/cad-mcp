"""Reattach a drawing ordinate to a verified model circle."""

from __future__ import annotations

import math

from ...annotation_refs import annotation_reference_report
from . import plate_drawing
from .executor import MM, OpFailed
from .part_drawing_geometry import _transform_point, printable_nominal

TOLERANCE_MM = .002


def _near(a, b):
    return math.isclose(a, b, rel_tol=0, abs_tol=TOLERANCE_MM)


def _dimension(ex, view, name):
    matches = []
    for raw in view.GetDisplayDimensions() or ():
        display = ex._qi(raw, "DisplayDimension")
        annotation = ex._qi(display.GetAnnotation(), "Annotation")
        if annotation.GetName() == name and ex._native_annotation_visible(annotation):
            matches.append((display, annotation, ex._qi(display.GetDimension2(0), "Dimension")))
    if len(matches) != 1 or matches[0][2] is None:
        raise OpFailed(f"{view.Name}/{name}: expected one visible native dimension")
    return matches[0]


def _circle(ex, model, raw, diameter_mm, *, closed_only=False):
    local = ex._qi(model.Extension.GetCorresponding2(raw), "Edge")
    if local is None:
        return None
    curve = ex._qi(local.GetCurve(), "Curve")
    if curve is not None and curve.IsCircle():
        circle = curve.CircleParams
        if ((diameter_mm is None or _near(2 * circle[6] / MM, diameter_mm))
                and (not closed_only or (local.GetStartVertex() is None and local.GetEndVertex() is None))):
            return circle
    return None


def _center_mm(circle):
    return tuple(value / MM for value in circle[:3])


def repair_circles(ex, view, diameters):
    """Measure closed front-facing edges and the circles attached to native diameter annotations."""
    document = view.ReferencedDocument
    if document is None or document.GetType() != ex.c.swDocPART:
        return None
    transform = view.ModelToViewTransform
    edges = []
    for component in view.GetVisibleComponents() or ():
        for raw in view.GetVisibleEntities2(component, ex.c.swViewEntityType_Edge) or ():
            circle = _circle(ex, document, raw, None, closed_only=True)
            if circle is None:
                continue
            point = _transform_point(ex, transform, circle[:3])
            normal = _transform_point(ex, transform, tuple(circle[i] + circle[i + 3] for i in range(3)))
            if math.dist(point[:2], normal[:2]) > 1e-6 * view.ScaleDecimal:
                continue
            edges.append({"center_mm": list(_center_mm(circle)), "diameter_mm": circle[6] * 2 / MM,
                          "center_on_sheet_mm": [v / MM for v in point[:2]]})
    for row, annotation in diameters:
        centers = []
        for raw in ex._native_annotation_targets(annotation):
            circle = _circle(ex, document, raw, row["value_mm"], closed_only=True)
            if circle is not None:
                centers.append(list(_center_mm(circle)))
        row["attached_centers_mm"] = centers
    return edges


def _verify_projection(edit, view, axis, zero, point, references):
    expected = edit.expected_projection
    if expected is None:
        return
    center = expected.center_on_sheet_mm
    if (view.ReferencedConfiguration != expected.configuration or expected.axis != "xy"[axis]
            or not _near(zero[axis] / MM, expected.datum_mm)
            or not _near(math.dist([v / MM for v in point[:2]], center), 0)):
        raise OpFailed(f"{edit.name}: configuration, ordinate datum or projected circle changed")
    if references is not None and (len(references) < 2 or any(
            not _near(math.dist([v / MM for v in p[:2]], center), 0) for p in references[:2])):
        raise OpFailed(f"{edit.name}: original ordinate witness changed")


def _circle_target(ex, view, edit, transform, axis, zero):
    document = view.ReferencedDocument
    scale = view.ScaleDecimal * MM
    inferred = edit.center_mm is None
    matches = []
    for component in view.GetVisibleComponents() or ():
        for raw in view.GetVisibleEntities2(component, ex.c.swViewEntityType_Edge) or ():
            circle = _circle(ex, document, raw, edit.diameter_mm, closed_only=inferred or edit.expected_projection is not None)
            if circle is None or (not inferred and math.dist(_center_mm(circle), edit.center_mm) > TOLERANCE_MM):
                continue
            point = _transform_point(ex, transform, circle[:3])
            measured = (point[axis] - zero[axis]) / scale
            if not inferred or _near(abs(measured), abs(edit.value_mm)):
                matches.append((raw, _center_mm(circle), point))
    if len(matches) != 1:
        locations = [tuple(round(value, 6) for value in row[1]) for row in matches]
        raise OpFailed(f"{edit.view}/{edit.name}: expected one visible circle matching the ordinate and diameter, "
                       f"found {len(matches)} at {locations} mm. Confirm the same-revision drawing and specify the circle center.")
    target, center, point = matches[0]
    if not _near(abs(point[axis] - zero[axis]) / scale, abs(edit.value_mm)):
        raise OpFailed(f"{edit.name}: circle center does not measure {edit.value_mm:g} mm from {edit.datum}")
    return target, center, point


def _plan(ex, edit, *, dangling):
    drawing = ex._qi(ex.model, "DrawingDoc")
    views = next((row for row in drawing.GetViews() or () if row and row[0].Name == edit.sheet), ())
    matching = [view for view in views[1:] if view.Name == edit.view]
    if len(matching) != 1:
        raise OpFailed(f"{edit.sheet}/{edit.view}: expected one native model view")
    view = matching[0]
    display, annotation, dimension = _dimension(ex, view, edit.name)
    datum_display, datum_annotation, datum = _dimension(ex, view, edit.datum)
    ordinate_types = {ex._k("swOrdinateDimension", 1), ex._k("swHorOrdinateDimension", 7),
                      ex._k("swVertOrdinateDimension", 8)}
    if display.Type2 not in ordinate_types or datum_display.Type2 not in ordinate_types:
        raise OpFailed(f"{edit.name}: target and datum must both be native ordinate dimensions")
    orient = plate_drawing._legacy_orientation(ex, display)
    if (orient is None or plate_drawing._legacy_orientation(ex, datum_display) != orient
            or datum_annotation.IsDangling() or not _near(datum.SystemValue / MM, 0.)
            or bool(annotation.IsDangling()) != dangling or not display.ShowDimensionValue or display.GetOverride()
            or not _near(dimension.SystemValue / MM, edit.value_mm)):
        raise OpFailed(f"{edit.name}: ordinate state, zero datum or recorded nominal value differs from the request")
    document = view.ReferencedDocument
    transform = view.ModelToViewTransform
    if document is None or transform is None:
        raise OpFailed(f"{edit.view}: could not resolve the native model view")
    axis = 0 if orient == "h" else 1
    origin = datum.ReferencePoints or ()
    zero = ex._qi(origin[0], "MathPoint").ArrayData if origin else ()
    if len(zero) != 3 or not math.isfinite(view.ScaleDecimal) or view.ScaleDecimal <= 0:
        raise OpFailed(f"{edit.datum}: could not verify the ordinate origin and view scale")
    target, center, point = _circle_target(ex, view, edit, transform, axis, zero)
    if edit.expected_projection is not None:
        if not ex._native_annotation_targets(datum_annotation):
            raise OpFailed(f"{edit.name}: ordinate datum has no verified attachment")
        refs = ([ex._qi(p, "MathPoint").ArrayData for p in dimension.ReferencePoints or ()] if dangling else None)
        _verify_projection(edit, view, axis, zero, point, refs)
    if not dangling:
        attached_circles = [_circle(ex, document, raw, edit.diameter_mm)
                            for raw in ex._native_annotation_targets(annotation)]
        if not any(circle is not None and math.dist(_center_mm(circle), center) <= TOLERANCE_MM
                   for circle in attached_circles):
            raise OpFailed(f"{edit.name}: the saved witness is not attached to the selected model circle")
    proof = {**edit.model_dump(mode="json", exclude_none=True), "native_name": dimension.FullName, "orientation": orient,
             "center_mm": list(center), "center_inferred_from_ordinate": edit.center_mm is None,
             "center_on_sheet_mm": [value / MM for value in point[:2]], "measured_mm": dimension.SystemValue / MM,
             "attached": not dangling}
    if not dangling:
        proof["print_nominal"] = printable_nominal(ex, display, drawing, edit.sheet)
    text = tuple(display.GetText(part) for part in (1, 2, 3, 4))
    tolerance = ex._qi(dimension.Tolerance, "DimensionTolerance")
    presentation = (display.Type2, text, tolerance.Type, tolerance.GetMinValue(), tolerance.GetMaxValue(),
                    tuple(round(value, 8) for value in annotation.GetPosition()))
    return view, display, target, proof, presentation


def preview(ex, edits):
    return [_plan(ex, edit, dangling=True)[3] for edit in edits]


def _protected_content(ex, edits, plans):
    drawing = ex._qi(ex.model, "DrawingDoc")
    names = list(drawing.GetSheetNames() or ())
    views_to_exclude = {}
    dimensions_to_exclude = set()
    for edit, plan in zip(edits, plans, strict=True):
        views_to_exclude.setdefault(edit.sheet, {}).setdefault(edit.view, set()).add(
            plate_drawing._key(plan[3]["native_name"]))
        dimensions_to_exclude.add((names.index(edit.sheet) + 1, edit.view, edit.name))
    content = [
        (views[0].Name, plate_drawing._sheet_content(
            ex, views, views_to_exclude.get(views[0].Name, {}), False, None, (), ()))
        for views in drawing.GetViews() or ()
    ]
    refs = [row for row in ex.drawing_annotation_references()
            if not row["dangling"] and ((row["sheet"], row["view"], row["id"]) not in dimensions_to_exclude
                                        or row["kind"] != "dimension")]
    intended = {(edit.sheet, edit.view, edit.name) for edit in edits}
    other_dangling = [row for row in ex.op_count_dangling(include_details=True)["dangling_annotations"]
                      if row["annotation_type"] != ex._k("swDisplayDimension", 4)
                      or (row["sheet"], row["view"], row["id"]) not in intended]
    return content, refs, other_dangling


def apply(ex, edits):
    drawing = ex._qi(ex.model, "DrawingDoc")
    original = drawing.GetCurrentSheet().GetName()
    plans = [_plan(ex, edit, dangling=True) for edit in edits]
    baseline = _protected_content(ex, edits, plans)
    for edit, (view, display, target, _, _) in zip(edits, plans, strict=True):
        if (drawing.GetCurrentSheet().GetName() != edit.sheet and not drawing.ActivateSheet(edit.sheet)
                or not ex.model.ActivateView(view.Name)):
            raise OpFailed(f"{edit.sheet}/{edit.view}: could not activate the view")
        ex.model.ClearSelection2(True)
        try:
            data = ex.model.SelectionManager.CreateSelectData()
            data.View = view
            if (not ex.model.Extension.SelectByID2(display.GetNameForSelection(), "DIMENSION", 0., 0., 0., False, 0, None, 0)
                    or not ex._qi(target, "Entity").Select4(True, data)
                    or not ex.model.ReattachOrdinate()):
                raise OpFailed(f"{edit.name}: SolidWorks rejected the native ordinate reattachment")
        finally:
            ex.model.ClearSelection2(True)
    if drawing.GetCurrentSheet().GetName() != original and not drawing.ActivateSheet(original):
        raise OpFailed(f"could not restore active sheet {original}")
    presentation = [(plan[3]["native_name"], plan[4], plan[3]["center_mm"]) for plan in plans]
    verify(ex, edits, baseline, presentation)
    return baseline, presentation


def verify(ex, edits, baseline, presentation):
    plans = [_plan(ex, edit, dangling=False) for edit in edits]
    for plan, (name, formatting, center) in zip(plans, presentation, strict=True):
        if (plan[3]["native_name"] != name or plan[4] != formatting
                or math.dist(plan[3]["center_mm"], center) > TOLERANCE_MM):
            raise OpFailed("ordinate repair changed the dimension identity, formatting, position or circle center")
    before, references, other_dangling = baseline
    after, attached, remaining = _protected_content(ex, edits, plans)
    if after != before or remaining != other_dangling:
        raise OpFailed("ordinate repair changed other drawing content")
    reference_check = annotation_reference_report(attached, references, same_target=ex._same_annotation_target)
    if reference_check["dangling"]:
        raise OpFailed("ordinate repair left unresolved or changed drawing annotation references")
    return [plan[3] for plan in plans]
