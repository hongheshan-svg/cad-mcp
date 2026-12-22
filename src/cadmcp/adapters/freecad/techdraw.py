"""Build and inspect native TechDraw pages in the FreeCAD worker process."""
import math
import time
from pathlib import Path

import FreeCAD as App
import Part
from PySide6.QtCore import QCoreApplication
import TechDraw

_APP = QCoreApplication.instance() or QCoreApplication([])
_MATCH_TOL = 1e-5


def recompute_views(doc, views):
    # Hidden-line projection runs on a background thread and delivers its result via Qt.
    doc.recompute(None, True)
    deadline = time.monotonic() + 15
    while True:
        _APP.processEvents()
        missing = [view.Label for view in views if not view.getVisibleEdges()]
        if not missing:
            return
        if time.monotonic() >= deadline:
            raise ValueError(f"TechDraw could not project: {', '.join(missing)}")
        time.sleep(0.01)


def _points(view):
    points = {}
    for i, _ in enumerate(view.getVisibleVertexes()):
        point = view.getVertexByIndex(i).Point
        points[f"Vertex{i}"] = (point.x, point.y)
    return points


def _center_vertex(points, target, tolerance=_MATCH_TOL):
    ref = min(points, key=lambda r: math.dist(points[r], target))
    if math.dist(points[ref], target) > tolerance:
        raise ValueError(f"TechDraw did not project a vertex at {target}")
    return ref


def _projected_holes(view, holes):
    if not holes:
        return {}
    points = _points(view)
    circles = []
    for i, _ in enumerate(view.getVisibleEdges()):
        edge = view.getEdgeByIndex(i)
        curve = edge.Curve
        if isinstance(curve, Part.Circle) and edge.isClosed():
            circles.append((f"Edge{i}", (curve.Center.x, curve.Center.y), 2 * curve.Radius))

    result = {}
    for h in holes:
        center, diameter = tuple(h["center"]), h["diameter"]
        edge = next((ref for ref, pt, dia in circles
                     if math.dist(pt, center) < _MATCH_TOL and abs(dia - diameter) < _MATCH_TOL), None)
        if edge is None:
            raise ValueError(f"{view.Label}: no projected Ø{diameter:g} hole at {center}")
        result[center] = (edge, _center_vertex(points, center))
    return result


def _native_dimension(doc, page, view, kind, references, fmt):
    dimension = doc.addObject("TechDraw::DrawViewDimension", kind)
    dimension.Type = kind
    dimension.References2D = [(view, references)]
    page.addView(dimension)
    dimension.FormatSpec = fmt
    return dimension


def _store(obj, prop, value, kind="String"):
    obj.addProperty(f"App::Property{kind}", prop, "CADMCP")
    setattr(obj, prop, value)


def _baseline_vertex(points, axis):
    edge = min(p[axis] for p in points.values())
    candidates = [r for r, p in points.items() if abs(p[axis] - edge) < _MATCH_TOL]
    direction = 1 if axis == 0 else -1  # Use the lower end for X, the right end for Y.
    return min(candidates, key=lambda r: direction * points[r][1 - axis])


def create_dimension(doc, page, view, spec, holes):
    if "extent_axis" in spec:
        dimension = TechDraw.makeExtentDim(view, [], spec["extent_axis"])
        dimension.FormatSpec = "%.6w"
    elif "diameter" in spec:
        edge, _ = holes[tuple(spec["diameter"]["center"])]
        dimension = _native_dimension(doc, page, view, "Diameter", [edge], spec["format"])
    elif "baseline_ref" in spec:
        axis = spec["axis"]
        _, center = holes[tuple(spec["center"])]
        vertex = _baseline_vertex(_points(view), axis)
        kind = ("DistanceX", "DistanceY")[axis]
        dimension = _native_dimension(doc, page, view, kind, [vertex, center], "%.6w")
        _store(dimension, "CADMCPBaselineReference", spec["baseline_ref"])
    elif "pitch" in spec:
        refs = [holes[tuple(h["center"])][1] for h in spec["pitch"]]
        kind = ("DistanceX", "DistanceY")[spec["axis"]]
        dimension = _native_dimension(doc, page, view, kind, refs[:2], spec["format"])
        _store(dimension, "CADMCPPitchPoints", refs, "StringList")
    elif "projected_points" in spec:
        points = _points(view)
        center = view.projectPoint(view.getGeometricCenter())
        refs = [_center_vertex(points, (x - center.x, y - center.y), tolerance=0.015 / view.Scale)
                for x, y in spec["projected_points"]]
        dimension = _native_dimension(doc, page, view, ("DistanceX", "DistanceY")[spec["axis"]], refs, "%.6w")
    else:
        target = Part.Vertex(App.Vector(*spec["arc_target"], 0))
        arcs = []
        for i, _ in enumerate(view.getVisibleEdges()):
            edge = view.getEdgeByIndex(i)
            if isinstance(edge.Curve, Part.Circle) and abs(edge.Curve.Radius - spec["value"]) < 1e-6:
                arcs.append((edge.distToShape(target)[0], i))
        if not arcs or min(arcs)[0] > 0.02:
            raise ValueError("TechDraw cannot match the planned corner to a projected arc")
        dimension = _native_dimension(doc, page, view, "Radius", [f"Edge{min(arcs)[1]}"], "4×R%.6w")
    dimension.Label = spec["ref"]
    _store(dimension, "CADMCPReference", spec["ref"])
    dimension.X = spec["position"][0] - view.X.Value
    dimension.Y = spec["position"][1] - view.Y.Value
    return dimension


def _pitch_length(dim, spacing):
    view = dim.References2D[0][0]
    axis = 0 if dim.Type == "DistanceX" else 1
    points = _points(view)
    centers = [points[r] for r in dim.CADMCPPitchPoints if r in points]
    if len(centers) != len(dim.CADMCPPitchPoints):
        raise ValueError(f"{dim.Label}: missing projected hole in the row")
    across = [p[1 - axis] for p in centers]
    gaps = [right[axis] - left[axis] for left, right in zip(centers, centers[1:])]
    if max(across) - min(across) > 0.001 or not all(abs(gap - spacing) < 0.001 for gap in gaps):
        raise ValueError(f"{dim.Label}: projected holes no longer form an equally spaced row")
    return centers[-1][axis] - centers[0][axis]


def _add_centerlines(view, lines, holes):
    point_pairs = []
    for start, end in lines:
        refs = [holes[tuple(h["center"])][1] for h in (start, end)]
        tag = view.makeCenterLine(refs, 2)
        line = view.getCenterLine(tag)
        line.Rotation = 90  # TechDraw's two-point line starts as a perpendicular bisector.
        # FreeCAD 1.1.4 reverses Flip at each reload. Zero extension keeps both physical endpoints.
        line.Extension = 0
        line.Format = {**line.Format, "style": 4, "weight": 0.18, "color": (0.0, 0.0, 0.0, 1.0)}
        point_pairs.append(":".join(sorted(refs)))
    if point_pairs:
        _store(view, "CADMCPCenterlines", point_pairs, "StringList")


def _check_centerlines(view):
    remain = set(getattr(view, "CADMCPCenterlines", []))
    if not remain:
        return
    for i, _ in enumerate(view.getVisibleEdges()):
        try:
            line = view.getCenterLineBySelection(f"Edge{i}")
        except ValueError:
            continue
        key = ":".join(sorted(line.Points))
        if key not in remain:
            continue
        edge = view.getEdgeByIndex(i)
        for ref in line.Points:
            index = int(ref.removeprefix("Vertex"))
            point = view.getVertexByIndex(index)
            if edge.distToShape(point)[0] > _MATCH_TOL:
                raise ValueError(f"{view.Label}: a centerline misses its projected hole center")
        remain.remove(key)
    if remain:
        raise ValueError(f"{view.Label}: missing projected centerlines")


def describe_drawing(doc, page):
    dimensions = []
    views = []
    baselines = set()
    view_geometry = {}
    source_files = set()
    for obj in page.Views:
        if obj.TypeId == "TechDraw::DrawViewPart":
            sources = obj.Source or obj.XSource
            if not sources or not obj.getVisibleEdges():
                raise ValueError(f"{obj.Label}: missing drawing source or projected edges")
            source_files.update(source.Document.FileName for source in sources if source.Document != doc)
            _check_centerlines(obj)
            views.append(obj.Label)
            view_geometry[obj.Label] = {"centerlines": len(obj.CenterLines), "hidden_edges": len(obj.getHiddenEdges())}
        if "CADMCPReference" in obj.PropertiesList:
            value = obj.getRawValue()
            if not obj.References2D or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{obj.Label}: invalid projected dimension")
            result = {"ref": obj.CADMCPReference, "value_mm": value}
            if "CADMCPPitchPoints" in obj.PropertiesList:
                result.update(value_mm=_pitch_length(obj, value), pitch_mm=value)
            if "CADMCPBaselineReference" in obj.PropertiesList:
                baselines.add(obj.CADMCPBaselineReference)
            dimensions.append(result)
    errors = [obj.Label for obj in [page, page.Template, *page.Views]
              if "Invalid" in obj.State or "Error" in obj.State]
    if errors:
        raise ValueError(f"TechDraw recompute failed: {', '.join(errors)}")
    fields = page.Template.EditableTexts
    result = {"kind": "drawing", "name": doc.Label, "views": views, "view_geometry": view_geometry,
            "dimensions": dimensions, "baseline_refs": sorted(baselines),
            "title_block": {k: v for k, v in fields.items() if not k.startswith(("rev_", "note_"))},
            "notes": [fields[f"note_{i}"] for i in range(1, 1 + sum(k.startswith("note_") for k in fields))],
            "revision_rows": sum(k.startswith("rev_") and k.endswith("_rev") for k in fields),
            "regen": {"status": "ok", "errors": [], "warnings": []}}
    if source_files:
        from techdraw_assembly import read_assembly_details
        result.update(read_assembly_details(page), source_files=sorted(source_files))
    return result


def build_drawing(request):
    plan = request["plan"]
    is_assembly = plan.get("assembly", False)
    if is_assembly:
        from assembly import ASSEMBLY_NAME, ASSEMBLY_TYPE
        from techdraw_assembly import add_assembly_details
    model = App.openDocument(request["path"])
    if model is None:
        raise ValueError(f"Cannot open {request['path']}")
    source = model.getObject(ASSEMBLY_NAME if is_assembly else "CADMCP_Body")
    if source is None or source.TypeId != (ASSEMBLY_TYPE if is_assembly else "PartDesign::Body") or model.getObject("CADMCP_Drawing"):
        raise ValueError(f"Expected a CADMCP {'assembly' if is_assembly else 'part'} document")
    doc = App.newDocument("CADMCPTechDraw") if is_assembly else model
    try:
        if is_assembly:
            model.recompute(None, True)
            doc.saveAs(request["seed"])
        doc.Label = plan["name"]
        page = doc.addObject("TechDraw::DrawPage", "CADMCP_Drawing")
        page.Label = plan["name"]
        page.ProjectionType = plan["projection"]
        page.Scale = plan["scale"]
        template = doc.addObject("TechDraw::DrawSVGTemplate", "DrawingTemplate")
        template_path = Path.cwd() / "drawing-template.svg"
        template_path.write_text(plan["template"], encoding="utf-8")
        template.Template = str(template_path)
        page.Template = template
        if (page.PageWidth, page.PageHeight) != tuple(plan["size"]):
            raise ValueError("TechDraw did not load the requested drawing sheet size")

        views = {}
        for spec in plan["views"]:
            view = doc.addObject("TechDraw::DrawViewPart", spec["name"].capitalize())
            view.Label = spec["name"]
            if is_assembly:
                view.XSource = [source]
            else:
                view.Source = [source]
            page.addView(view)
            view.Direction = App.Vector(*spec["direction"])
            view.XDirection = App.Vector(*spec["horizontal"])
            view.ScaleType = "Custom"
            view.Scale = spec["scale"]
            view.X, view.Y = spec["origin"]
            view.HardHidden = spec["hidden_lines"]
            views[spec["name"]] = view
            if "scale_caption" in spec:
                text, offset = spec["scale_caption"]
                caption = doc.addObject("TechDraw::DrawViewAnnotation", "ViewScale")
                caption.Label = f"{view.Label} 比例"
                caption.Text = [text]
                caption.TextSize = 3.5
                page.addView(caption)
                caption.setExpression("X", f"{view.Name}.X")
                caption.setExpression("Y", f"{view.Name}.Y - {offset:g} mm")

        recompute_views(doc, views.values())
        holes = {spec["name"]: _projected_holes(views[spec["name"]], spec["holes"]) for spec in plan["views"]}
        for spec in plan["dimensions"]:
            create_dimension(doc, page, views[spec["view"]], spec, holes[spec["view"]])
        for spec in plan["views"]:
            _add_centerlines(views[spec["name"]], spec["centerlines"], holes[spec["name"]])
        if is_assembly:
            add_assembly_details(doc, page, source, views, plan)
        doc.recompute()
        result = describe_drawing(doc, page)
        expected = {d["ref"]: d["value"] for d in plan["dimensions"]}
        for dimension in result["dimensions"]:
            ref, actual = dimension["ref"], dimension["value_mm"]
            if not math.isclose(actual, expected[ref], rel_tol=0, abs_tol=0.0051 if is_assembly else 0.00051):
                raise ValueError(f"{ref}: expected {expected[ref]} mm, FreeCAD measured {actual:g} mm")

        doc.saveAs(request["output"])
        return result
    finally:
        App.closeDocument(doc.Name)
        if doc != model:
            App.closeDocument(model.Name)


def read_drawing(doc, page):
    recompute_views(doc, [view for view in page.Views if view.TypeId == "TechDraw::DrawViewPart"])
    doc.recompute()
    return describe_drawing(doc, page)
