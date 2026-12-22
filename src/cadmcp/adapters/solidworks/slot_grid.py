"""Native dimensions and symmetry axes for a centered rectangular slot group."""
from __future__ import annotations

import json
import math

from .executor import MM, OpFailed, drawing_dimension_id
from .part_drawing_geometry import _transform_point, project_model_points_mm, select_model_line_edges

MARKER = "CADMCP_CENTERED_SLOT_GRID"
PAPER_TOL = .02


def _marks(ex, view, centers):
    expected = project_model_points_mm(ex, view, centers)
    inverse = ex._qi(view.GetSketch(), "Sketch").ModelToSketchTransform.Inverse()
    matches = [[] for _ in centers]
    mark = ex._qi(view.GetFirstCenterMark(), "CenterMark")
    while mark is not None:
        annotation = ex._qi(mark.GetAnnotation(), "Annotation")
        if (mark.GroupCount == 1 and ex._native_annotation_visible(annotation)
                and ex._native_annotation_targets(annotation)):
            paper = tuple(value / MM for value in _transform_point(ex, inverse, mark.GetPosition(0))[:2])
            for i, center in enumerate(expected):
                if math.dist(paper, center) <= PAPER_TOL:
                    matches[i].append(annotation)
        mark = ex._qi(mark.GetNext(), "CenterMark")
    if not all(len(found) == 1 for found in matches):
        raise OpFailed(f"{view.Name}: could not verify the four distinct, attached slot center marks")
    return [found[0] for found in matches]


def _arm_picks(ex, annotation, center, axis):
    display = ex._qi(annotation.GetDisplayData(), "DisplayData")
    other = 1 - axis
    arms = []
    for i in range(display.GetLineCount()):
        line = display.GetLineAtIndex(i)
        a, b = (tuple(value / MM for value in line[start:start + 2]) for start in (1, 4))
        if math.dist(b, center) < math.dist(a, center):
            a, b = b, a
        if (math.dist(a, center) <= PAPER_TOL and abs(b[axis] - center[axis]) <= PAPER_TOL
                and abs(b[other] - a[other]) > PAPER_TOL):
            arms.append((b[other] - a[other], a, b))
    if not arms:
        raise OpFailed("SolidWorks could not identify the transverse center mark arm")
    return [tuple(start + (end - start) * fraction for start, end in zip(a, b, strict=True))
            for fraction in (.96, .80) for _, a, b in sorted(arms, reverse=True)]


def _verify_spacing(ex, view, display, item):
    row = ex._native_view_dimension(display, view)
    if (not row or row["kind"] != "linear" or not row["associative"] or not row["nominal"]
            or not math.isclose(row["value_mm"], item["value"], rel_tol=0, abs_tol=.002)):
        raise OpFailed(f"{item['ref']}: incorrect native slot center distance {row}")
    annotation = ex._qi(display.GetAnnotation(), "Annotation")
    centers = []
    for entity in ex._native_annotation_targets(annotation):
        line = ex._qi(entity, "SketchLine")
        if line is None:
            raise OpFailed(f"{item['ref']}: native slot spacing is missing its center mark arm")
        a, b = [ex._qi(point, "SketchPoint") for point in (line.GetStartPoint2(), line.GetEndPoint2())]
        centers.append(tuple((getattr(a, name) + getattr(b, name)) / (2 * MM) for name in ("X", "Y", "Z")))
    measured = sorted(project_model_points_mm(ex, view, centers))
    expected = sorted(project_model_points_mm(ex, view, item["points"]))
    if len(measured) != 2 or any(math.dist(a, b) > PAPER_TOL for a, b in zip(measured, expected, strict=True)):
        raise OpFailed(f"{item['ref']}: native spacing does not reference the planned slot centers")
    return {"ref": item["ref"], "name": row["name"], "value_mm": row["value_mm"],
            "model_slot_centers_mm": item["points"], "associative": True}


def _verify_axis(ex, line, view, item):
    annotation = ex._qi(line.GetAnnotation(), "Annotation")
    entities = ex._native_annotation_targets(annotation)
    axis = item["axis"]
    if not ex._native_annotation_visible(annotation) or len(entities) != 2:
        raise OpFailed(f"{view.Name}: symmetry centerline lost its two stock edges")
    coordinates = []
    for raw in entities:
        edge = ex._qi(raw, "Edge")
        curve = ex._qi(edge.GetCurve(), "Curve")
        if not curve.IsLine():
            raise OpFailed(f"{view.Name}: symmetry centerline left its straight stock edges")
        point = curve.LineParams
        if abs(point[3 + axis]) > 1e-6 or abs(point[5]) > 1e-6:
            raise OpFailed(f"{view.Name}: symmetry centerline has a tilted stock witness")
        coordinates.append(point[axis] / MM)
    if any(abs(a - b) > .002 for a, b in zip(sorted(coordinates), item["planes"], strict=True)):
        raise OpFailed(f"{view.Name}: symmetry centerline no longer uses the opposite stock edges")
    return {"axis": "yx"[axis], "planes_mm": item["planes"], "associative": True}


def _insert_spacing(ex, view, item, marks):
    axis = 0 if item["orient"] == "h" else 1
    paper = project_model_points_mm(ex, view, item["points"])
    picks = [_arm_picks(ex, mark, center, axis) for mark, center in zip(marks, paper, strict=True)]
    reason = "no selectable pair of center marks"
    for pair in zip(*picks):
        ex.model.ClearSelection2(True)
        if not all(ex._select_drawing_entity(view.Name, item["ref"], pick, ("CENTERMARKSYMS",), i)
                   and ex.model.SelectionManager.GetSelectedObjectType3(i, -1) == ex._k("swSelCENTERMARKSSYMS", 100)
                   for i, pick in enumerate(pair, 1)):
            continue
        method = ex.model.AddHorizontalDimension2 if axis == 0 else ex.model.AddVerticalDimension2
        display = ex._qi(method(*(value * MM for value in item["position"]), 0.), "DisplayDimension")
        if display is None:
            continue
        try:
            return _verify_spacing(ex, view, display, item)
        except OpFailed as exc:
            reason = str(exc)
            ex.model.ClearSelection2(True)
            annotation = ex._qi(display.GetAnnotation(), "Annotation")
            if not annotation.Select3(False, None) or not ex.model.Extension.DeleteSelection2(0):
                raise OpFailed(f"{item['ref']}: could not remove the incompatible trial dimension") from exc
    raise OpFailed(f"{item['ref']}: could not create an associative slot center distance ({reason})")


def insert(ex, grid, dimensions):
    view = ex.views[grid["view"]]
    if not ex.model.ActivateView(view.Name):
        raise OpFailed(f"could not activate the slot grid view {view.Name}")
    marks = _marks(ex, view, grid["centers"])
    saved = {"group": grid["group"], "view": view.Name, "centers": grid["centers"], "dimensions": [], "axes": []}
    try:
        for item in dimensions:
            chosen = [marks[grid["centers"].index(point)] for point in item["points"]]
            measured = _insert_spacing(ex, view, item, chosen)
            saved["dimensions"].append({**item, "id": drawing_dimension_id(measured["name"])})
            ex.readback.setdefault("dim_refs", []).append(item["ref"])
        drawing = ex._qi(ex.model, "DrawingDoc")
        x0, x1, y0, y1, z = grid["stock"]
        dx, dy = (x1 - x0) / 4, (y1 - y0) / 4
        # Opposite stations keep the centerline centered when an open groove splits an edge.
        for axis, planes, points in ((0, [x0, x1], [(x0, y0 + dy, z), (x1, y1 - dy, z)]),
                                     (1, [y0, y1], [(x0 + dx, y0, z), (x1 - dx, y1, z)])):
            ex.model.ClearSelection2(True)
            select_model_line_edges(ex, view, points, axis)
            line = ex._qi(drawing.InsertCenterLine2(), "CenterLine")
            if line is None:
                raise OpFailed(f"{view.Name}: could not create the stock symmetry axis")
            annotation = ex._qi(line.GetAnnotation(), "Annotation")
            item = {"axis": axis, "planes": planes, "id": annotation.GetName()}
            _verify_axis(ex, line, view, item)
            saved["axes"].append(item)
    finally:
        ex.model.ClearSelection2(True)
    ex.op_set_custom_properties({MARKER: json.dumps(saved, separators=(",", ":"))})
    return read(ex, (tuple(ex._qi(ex.model, "DrawingDoc").GetViews()[0]),))


def read(ex, sheets):
    properties = ex.model.Extension.CustomPropertyManager("")
    if MARKER not in (properties.GetNames() or ()):
        return None
    saved = json.loads(properties.Get6(MARKER, False)[2])
    views = [view for sheet in sheets for view in sheet[1:] if view.Name == saved["view"]]
    if len(views) != 1:
        raise OpFailed("SolidWorks lost the slot grid view")
    [view] = views
    _marks(ex, view, saved["centers"])
    displays = [ex._qi(raw, "DisplayDimension") for raw in view.GetDisplayDimensions() or ()]
    by_id = {drawing_dimension_id(dim.FullName): display for display in displays if (dim := display.GetDimension2(0))}
    centerlines = [ex._qi(raw, "CenterLine") for raw in view.GetCenterLines() or ()]
    by_line = {ex._qi(line.GetAnnotation(), "Annotation").GetName(): line for line in centerlines}
    if (len(saved["dimensions"]) != 2 or len(saved["axes"]) != 2
            or not {row["id"] for row in saved["dimensions"]} <= by_id.keys()
            or not {row["id"] for row in saved["axes"]} <= by_line.keys()):
        raise OpFailed("SolidWorks lost a saved slot grid center distance or symmetry axis")
    return {"group": saved["group"], "view": view.Name, "dimensions": [
        _verify_spacing(ex, view, by_id[item["id"]], item) for item in saved["dimensions"]],
        "axes": [_verify_axis(ex, by_line[item["id"]], view, item) for item in saved["axes"]]}
