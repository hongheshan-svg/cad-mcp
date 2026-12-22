"""Export a saved flat pattern through a temporary drawing with directional bend layers."""
from __future__ import annotations

from collections import Counter
import math
from pathlib import Path

from ..dxf import read_ascii_dxf
from .executor import MM
from .part_drawing_geometry import _transform_point

BEND_LAYERS = {1: ("BEND_UP", 0x00FF00), 2: ("BEND_DOWN", 0x0000FF)}
CUT_TYPES = {"LINE", "ARC", "CIRCLE"}


class FlatOutlineUnsupported(ValueError):
    """The visible flat outline uses a curve outside the analytic DXF check."""


def _number(fields, code, default=None):
    values = fields.get(code, [default] if default is not None else [])
    if len(values) != 1 or not math.isfinite(value := float(values[0])):
        raise ValueError(f"invalid DXF group {code}")
    return value


def _line_ends(fields):
    return tuple(sorted((_point((_number(fields, "10"), _number(fields, "20"))),
                         _point((_number(fields, "11"), _number(fields, "21"))))))


def _point(values):
    return tuple(round(value, 6) for value in values)


def _arc_angles(values):
    return tuple(round(value % 360, 6) % 360 for value in values)


def _geometry(kind, fields):
    if (_point(_number(fields, code, default) for code, default in (("210", 0), ("220", 0), ("230", 1)))
            != (0, 0, 1) or abs(_number(fields, "30", 0)) > 1e-6):
        raise ValueError("DXF geometry is not in the XY plane")
    if kind == "LINE":
        if abs(_number(fields, "31", 0)) > 1e-6:
            raise ValueError("DXF line is not in the XY plane")
        return kind, _line_ends(fields)
    center = _point(_number(fields, code) for code in ("10", "20"))
    radius = _number(fields, "40")
    if radius <= 0:
        raise ValueError("nonpositive DXF radius")
    angles = _arc_angles(_number(fields, code) for code in ("50", "51")) if kind == "ARC" else ()
    return kind, center, round(radius, 6), angles


def _verify_layered_dxf(reference, candidate, bends):
    units, entities = read_ascii_dxf(candidate)
    layers = {name for name, _ in BEND_LAYERS.values()}
    expected_bends = Counter((BEND_LAYERS[direction][0], tuple(sorted(_point(c / MM for c in p[:2]) for p in ends)))
                             for direction, ends in bends)
    actual_bends = Counter()
    actual_cuts = Counter()
    if units != 4:
        raise ValueError("layered SolidWorks DXF must declare millimeters")
    for kind, fields in entities:
        layer, = fields.get("8", ["0"])
        if layer in layers and kind == "LINE":
            actual_bends[layer, _geometry(kind, fields)[1]] += 1
        elif layer == "0" and kind in CUT_TYPES:
            actual_cuts[_geometry(kind, fields)] += 1
        else:
            raise ValueError(f"unexpected DXF entity {kind} on layer {layer}")
    expected_cuts = reference if isinstance(reference, Counter) else Counter(_geometry(kind, fields) for kind, fields in reference)
    if actual_cuts != expected_cuts:
        raise ValueError("layered DXF changed the native cutting geometry or coordinates")
    if actual_bends != expected_bends:
        raise ValueError("layered DXF differs from the native bend endpoints or directions")


def _view_at_model_origin(ex, drawing, template_view, path, parent, flat, *, hide_bends):
    view = drawing.CreateFlatPatternViewFromModelView3(path, parent, *template_view, 0., hide_bends, False)
    if view is None or not view.IsFlatPatternView() or view.ReferencedConfiguration != flat:
        raise ValueError("scratch drawing did not reference the saved flat configuration")
    view.UseSheetScale = True
    view.ShowSheetMetalBendNotes = False
    if view.ScaleDecimal != 1.:
        raise ValueError("scratch flat-pattern view is not 1:1")
    origin = _transform_point(ex, view.ModelToViewTransform, (0., 0., 0.))
    coordinates = [v - o for v, o in zip(view.Position, origin[:2], strict=True)]
    view.Position = ex.win32.VARIANT(ex.pythoncom.VT_ARRAY | ex.pythoncom.VT_R8, coordinates)
    new_origin = _transform_point(ex, view.ModelToViewTransform, (0., 0., 0.))
    if math.hypot(*new_origin[:2]) > 1e-8:
        raise ValueError("could not align the flat-pattern view to the native DXF origin")
    return view


def _capture_bends(ex, view):
    origin = _transform_point(ex, view.ModelToViewTransform, (0., 0., 0.))
    bends = []
    for raw in view.GetBendLines() or ():
        line = ex._qi(raw, "SketchLine")
        direction = line.GetBendLineDirection()
        if direction not in BEND_LAYERS:
            raise ValueError("SolidWorks did not identify a native bend direction")
        points = []
        for raw_point in (line.GetStartPoint2(), line.GetEndPoint2()):
            point = ex._qi(raw_point, "SketchPoint")
            points.append((origin[0] + point.X, origin[1] + point.Y, 0.))
        if not all(math.isfinite(v) for p in points for v in p) or math.dist(*points) < 1e-8:
            raise ValueError("SolidWorks returned an invalid bend segment")
        bends.append((direction, tuple(points)))
    if not bends or len(bends) != view.GetBendLineCount():
        raise ValueError("could not read every native bend line from the saved flat configuration")
    return bends


def _has_interrupted_bend(bends):
    tolerance = .001 * MM
    for index, (direction, (start, end)) in enumerate(bends):
        length = math.dist(start, end)
        ux, uy = ((b - a) / length for a, b in zip(start[:2], end[:2], strict=True))
        for other_direction, segment in bends[index + 1:]:
            if direction != other_direction:
                continue
            offsets = [(point[0] - start[0], point[1] - start[1]) for point in segment]
            if any(abs(ux * y - uy * x) > tolerance for x, y in offsets):
                continue
            stations = [ux * x + uy * y for x, y in offsets]
            if max(stations) < -tolerance or min(stations) > length + tolerance:
                return True
    return False


def _visible_cut_geometry(ex, view):
    """Read the projected native boundary before creating any drawing-only bend geometry."""
    transform = view.ModelToViewTransform

    def paper(point):
        return tuple(value / MM for value in _transform_point(ex, transform, point)[:2])

    def angle(point, center):
        return math.degrees(math.atan2(point[1] - center[1], point[0] - center[0]))

    components = view.GetVisibleComponents() or ()
    if len(components) != 1:
        raise ValueError("the saved flat view must display one native part")
    geometry = set()
    for raw in view.GetVisibleEntities2(components[0], ex.c.swViewEntityType_Edge) or ():
        edge = ex._qi(raw, "Edge")
        curve = ex._qi(edge.GetCurve(), "Curve")
        vertices = (edge.GetStartVertex(), edge.GetEndVertex())
        ends = [paper(ex._qi(vertex, "Vertex").GetPoint()) for vertex in vertices if vertex is not None]
        if curve.IsLine() and len(ends) == 2 and ends[0] != ends[1]:
            geometry.add(("LINE", tuple(sorted(_point(point) for point in ends))))
        elif curve.IsCircle():
            params = curve.CircleParams
            center, radius = paper(params[:3]), round(params[6] / MM, 6)
            if not ends:
                geometry.add(("CIRCLE", _point(center), radius, ()))
                continue
            if len(ends) != 2 or ends[0] == ends[1]:
                raise FlatOutlineUnsupported("could not resolve the flat circular edge endpoints")
            data = ex._qi(edge.GetCurveParams3(), "CurveParamData")
            middle = paper(curve.Evaluate2((data.UMinValue + data.UMaxValue) / 2, 0)[:3])
            start, end, through = (angle(point, center) for point in (*ends, middle))
            if (through - start) % 360 > (end - start) % 360:
                start, end = end, start
            geometry.add(("ARC", _point(center), radius, _arc_angles((start, end))))
        else:
            raise FlatOutlineUnsupported("the visible flat outline contains an unsupported or degenerate edge")
    if not geometry:
        raise ValueError("the visible flat outline has no measurable edges")
    return Counter(geometry)


def export_with_bend_layers(ex, parent, flat, output: Path, reference=None, *, interrupted_only=False):
    """Keep the cut geometry and replace the displayed bend lines with layered copies of the same segments."""
    template = ex.templates.get("drawing_A3") or ex.sw.GetUserPreferenceStringValue(ex.c.swDefaultTemplateDrawing)
    if not template:
        raise ValueError("a SolidWorks drawing template is required for layered DXF export")
    path = ex.model.GetPathName()
    document = ex.sw.NewDocument(template, 0, 0, 0)
    if document is None:
        raise ValueError("could not create the scratch flat-pattern drawing")
    try:
        drawing = ex._qi(document, "DrawingDoc")
        sheet_views = drawing.GetViews()
        if len(sheet_views) != 1 or len(sheet_views[0]) != 1:
            raise ValueError("the drawing template must start with one empty sheet")
        document.ClearSelection2(True)
        drawing.EditTemplate()
        document.Extension.SelectAll()
        if document.SelectionManager.GetSelectedObjectCount2(-1) and not document.Extension.DeleteSelection2(0):
            raise ValueError("could not clear the scratch DXF title block")
        document.ClearSelection2(True)
        drawing.EditSheet()
        for preference in (ex.c.swDetailingAutoInsertCenterMarksForHoles,
                           ex.c.swDetailingAutoInsertCenterMarksForFillets,
                           ex.c.swDetailingAutoInsertCenterMarksForSlots,
                           ex.c.swDetailingAutoInsertCenterLines):
            document.Extension.SetUserPreferenceToggle(preference, ex.c.swDetailingNoOptionSpecified, False)
        drawing.GetCurrentSheet().SetScale(1., 1., False, False)
        # Start inside the sheet, then place the flat pattern at its model origin.
        position = (.2, .1)
        view = _view_at_model_origin(ex, drawing, position, path, parent, flat, hide_bends=False)
        bends = _capture_bends(ex, view)
        if interrupted_only and not _has_interrupted_bend(bends):
            return False
        outline = view.GetOutline()
        if (not document.Extension.SelectByID2(view.Name, "DRAWINGVIEW", 0., 0., 0., False, 0, None, 0)
                or not document.Extension.DeleteSelection2(0)):
            raise ValueError("could not replace the scratch view")
        document.ClearSelection2(True)
        view = _view_at_model_origin(ex, drawing, position, path, parent, flat, hide_bends=True)
        if (view.GetBendLineCount() != 0
                or any(abs(a-b) > 1e-8 for a, b in zip(outline, view.GetOutline(), strict=True))):
            raise ValueError("hiding the native bend lines changed the blank view")
        if reference is None:
            reference = _visible_cut_geometry(ex, view)
        if not document.ActivateView(view.Name):
            raise ValueError("could not activate the scratch flat view")
        manager = ex._qi(document.GetLayerManager(), "LayerMgr")
        for direction in sorted({direction for direction, _ in bends}):
            name, color = BEND_LAYERS[direction]
            if manager.GetLayer(name) is None and manager.AddLayer(name, "Sheet metal bend line", color, 0, 0) < 0:
                raise ValueError(f"could not create DXF layer {name}")
        transform = ex._qi(view.GetSketch(), "Sketch").ModelToSketchTransform
        sketch = document.SketchManager
        sketch.AddToDB = True
        try:
            for direction, (a, b) in bends:
                name = BEND_LAYERS[direction][0]
                manager.SetCurrentLayer(name)
                p, q = (_transform_point(ex, transform, xyz) for xyz in (a, b))
                segment = ex._qi(sketch.CreateLine(*p[:3], *q[:3]), "SketchSegment")
                if segment is None:
                    raise ValueError("could not project a native bend into the DXF drawing")
                segment.Layer = name
                if segment.Layer != name:
                    raise ValueError(f"could not assign the native bend to DXF layer {name}")
        finally:
            sketch.AddToDB = False
        document.ForceRebuild3(False)
        options = ex.c.swSaveAsOptions_Silent | ex.c.swSaveAsOptions_Copy
        if document.SaveAs3(str(output), 0, options):
            raise ValueError("SolidWorks could not save the layered DXF")
        _verify_layered_dxf(reference, output, bends)
        return True
    finally:
        ex.sw.CloseDoc(document.GetTitle())
