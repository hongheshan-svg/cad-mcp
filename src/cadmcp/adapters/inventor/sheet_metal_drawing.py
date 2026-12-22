"""Associative blank views, bend dimensions and bend notes."""
from __future__ import annotations

from math import isclose, isfinite, pi

from ...detailing import dim_text_pos
from ...errors import NATIVE_ERROR, CadError
from .adapter import MM, _items
from .drawing import _drawing_curves, _extent_intent, _tag
from .flat_geometry import DevelopedBlank, bend_distance, rectangle_bounds
from .sheet_metal import blank_from_report, read_sheet_metal

DRAWING_EPS = 0.02  # millimeters of developed model geometry


def _blank_point(point, position, scale, center):
    return center[0] + (point.X - position.X) / scale, center[1] + (point.Y - position.Y) / scale


def _bend(view, curve, center, constants):
    direction = "up" if curve.EdgeType == constants.kBendUpEdge else "down"
    segment = curve.Segments.Item(1)
    ends = tuple(_blank_point(p, view.Center, view.Scale * MM, center) for p in (segment.StartPoint, segment.EndPoint))
    return direction, *ends


def _view_blank(view, expected, constants):
    scale = view.Scale * MM
    if not isfinite(scale) or scale <= 0:
        raise CadError(NATIVE_ERROR, "Inventor flat-pattern view has an invalid scale")
    x, y = expected.center
    width, height = view.Width / scale, view.Height / scale
    if not all(isfinite(value) and value > 0 for value in (width, height)):
        raise CadError(NATIVE_ERROR, "Inventor flat-pattern view has invalid bounds")
    bounds = ((x - width / 2, x + width / 2), (y - height / 2, y + height / 2))
    perimeter, holes, bends, bend_curves = [], [], [], []
    position = view.Center
    for curve in _drawing_curves(view):
        visible = [segment for segment in _items(curve.Segments) if segment.Visible]
        if curve.EdgeType in {constants.kBendUpEdge, constants.kBendDownEdge}:
            if (curve.Segments.Count != 1 or not visible or visible[0].GeometryType != constants.kLineSegmentCurve2d):
                raise CadError(NATIVE_ERROR, "Inventor flat view hides, clips or distorts a bend edge")
            bends.append(_bend(view, curve, expected.center, constants))
            bend_curves.append(curve)
        elif curve.ProjectedCurveType == constants.kCircleCurve2d:
            if (curve.Segments.Count != 1 or not visible or visible[0].GeometryType != constants.kCircleCurve2d):
                raise CadError(NATIVE_ERROR, "Inventor flat view hides or clips a circular cutout")
            circle = visible[0].Geometry
            center = _blank_point(circle.Center, position, scale, expected.center)
            holes.append((*center, 2 * circle.Radius / scale))
        elif curve.ProjectedCurveType == constants.kLineSegmentCurve2d:
            for segment in visible:
                a, b = (_blank_point(p, position, scale, expected.center) for p in (segment.StartPoint, segment.EndPoint))
                if any(abs(a[axis] - limit) <= DRAWING_EPS and abs(b[axis] - limit) <= DRAWING_EPS
                       for axis, limits in enumerate(bounds) for limit in limits):
                    perimeter.append((a, b))
    outline = rectangle_bounds(perimeter, DRAWING_EPS)
    if any(not isclose(a, b, rel_tol=0, abs_tol=DRAWING_EPS) for pair, limits in zip(outline, bounds)
           for a, b in zip(pair, limits)):
        raise CadError(NATIVE_ERROR, "Inventor flat view outline differs from its visible bounds")
    actual = DevelopedBlank(outline, tuple(holes), tuple(bends))
    return actual, bend_curves


def create_flat_view(adapter, doc, sheet, model_doc, plan_view, expected):
    tg, c = adapter.app.TransientGeometry, adapter.c
    options = adapter.app.TransientObjects.CreateNameValueMap()
    options.Add("SheetMetalFoldedModel", False)
    origin = plan_view.origin_on_sheet
    view = sheet.DrawingViews.AddBaseView(model_doc, tg.CreatePoint2d(*(v * MM for v in origin)),
                                          plan_view.scale, c.kDefaultViewOrientation, c.kHiddenLineRemovedDrawingViewStyle,
                                          "", None, options)
    view.Name = "flat_pattern"
    if not view.IsFlatPatternView:
        raise CadError(NATIVE_ERROR, "Inventor did not create an associative flat-pattern drawing view")
    if any(not isclose(size * plan_view.scale, target, rel_tol=0, abs_tol=DRAWING_EPS)
           for size, target in zip(expected.size, plan_view.size_mm)):
        raise CadError(NATIVE_ERROR, "Inventor flat-pattern model dimensions differ from the drawing plan")
    angle = view.Rotation
    for quarter in range(4):
        if quarter:
            view.Rotation = angle + quarter * pi / 2
        adapter._update(doc)
        actual, curves = _view_blank(view, expected, c)
        if actual.aligned_to(expected, DRAWING_EPS, rotate=False) is not None:
            return view, [curves[min(range(len(curves)), key=lambda i: bend_distance(actual.bends[i], bend))]
                          for bend in expected.bends]
    raise CadError(NATIVE_ERROR, "Inventor flat view could not be aligned to the developed outline, bend lines and cutouts")


def dimension_flat(adapter, sheet, dim, corners, bends):
    c, tg = adapter.c, adapter.app.TransientGeometry
    x, y = dim_text_pos(dim.extra)
    at = tg.CreatePoint2d(x * MM, y * MM)
    if dim.kind == "callout":
        curve = bends[int(dim.ref.removeprefix("bend"))]
        note = sheet.DrawingNotes.BendNotes.Add(curve)
        note.Position = at
        _tag(note, c, dim, "bend")
        return note
    axis = 0 if dim.extra["orient"] == "h" else 1
    a, b = dim.extra["sheet_pts"]
    first = sheet.CreateGeometryIntent(*_extent_intent(corners, a, axis, dim.ref))
    if dim.ref.startswith("flat_bend"):
        second = sheet.CreateGeometryIntent(bends[dim.extra["bend"]], c.kMidPointIntent)
    else:
        second = sheet.CreateGeometryIntent(*_extent_intent(corners, b, axis, dim.ref))
    direction = c.kHorizontalDimensionType if axis == 0 else c.kVerticalDimensionType
    value = sheet.DrawingDimensions.GeneralDimensions.AddLinear(at, first, second, direction)
    _tag(value, c, dim, "linear")
    return value


def read_flat_view(adapter, view):
    source = view.ReferencedDocumentDescriptor.ReferencedDocument
    report = read_sheet_metal(adapter, source) if source is not None else None
    if report is None:
        raise CadError(NATIVE_ERROR, "Inventor flat view has no verified native sheet-metal source")
    expected = blank_from_report(report)
    actual, _ = _view_blank(view, expected, adapter.c)
    aligned = actual.aligned_to(expected, DRAWING_EPS, rotate=False)
    if aligned is None:
        raise CadError(NATIVE_ERROR, "Inventor flat view no longer matches model hole positions or bend geometry")
    return aligned


def read_bend_notes(sheet, views, constants):
    rows = []
    for note in _items(sheet.DrawingNotes.BendNotes):
        tags = note.AttributeSets.Item("CADMCP") if note.AttributeSets.NameIsUsed("CADMCP") else None
        if tags is None or str(tags.Item("Kind").Value) != "bend":
            continue
        name, view = (str(tags.Item(key).Value) for key in ("Ref", "View"))
        edge = note.BendEdge
        associated = (edge is not None and edge.Parent.Name == view and view in views and not note.HideValue
                      and edge.EdgeType in {constants.kBendUpEdge, constants.kBendDownEdge})
        direction = None
        if associated:
            native_view, blank = views[view]
            actual = _bend(native_view, edge, blank.center, constants)
            index = name.removeprefix("bend")
            associated = index.isdecimal() and int(index) < len(blank.bends) and (
                bend_distance(actual, blank.bends[int(index)]) <= DRAWING_EPS
            )
            direction = actual[0]
        rows.append({"name": name, "view": view, "associative": associated, "text": str(note.Text), "direction": direction})
    return rows


def flat_dimensions_match(blank, dimensions):
    expected = dict(zip(("flat_w", "flat_h"), blank.size))
    for i, (_, a, b) in enumerate(blank.bends):
        axis = 0 if abs(a[0] - b[0]) <= DRAWING_EPS else 1
        expected[f"flat_bend{i}"] = a[axis] - blank.bounds[axis][0]
    actual = {row["name"]: row for row in dimensions if row["view"] == "flat_pattern"}
    return actual.keys() == expected.keys() and all(
        row["kind"] == "linear" and row["nominal"] and row["associative"]
        and isclose(row["value_mm"], expected[name], rel_tol=0, abs_tol=DRAWING_EPS) for name, row in actual.items()
    )
