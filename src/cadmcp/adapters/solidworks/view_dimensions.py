"""Read native display dimensions from the same open drawing used for PDF export."""
import math
import re

from .executor import MM, OpFailed, drawing_sheets_in_order, native_sheet_sizes, standard_view_role, view_notes
from .part_drawing_geometry import model_line_endpoints_mm, printable_nominal, project_model_points_mm
from .plate_drawing import _legacy_orientation


def _chamfer(ex, display, annotation, view, drawing, sheet):
    # SystemValue can be the angle even when the only printed value is C1.
    dim = ex._qi(display.GetDimension2(0), "Dimension")
    ok, length, radians = dim.GetSystemChamferValues(0., 0.)
    if not ok or not math.isfinite(length) or length <= 0 or not math.isfinite(radians):
        raise ValueError("missing chamfer parameters")
    points = dim.ReferencePoints or ()
    edges = ex._native_annotation_targets(annotation)
    layer = annotation.Layer
    printable = (ex._native_annotation_visible(annotation) and display.GetUseDocUnits()
                 and ex._drawing_length_to_mm() == 1
                 and (not layer or ex.model.GetLayerManager().GetLayer(layer).Printable))
    text = printable_nominal(ex, display, drawing, sheet, pattern=r"(?:[1-9][0-9]*[-×])?C[0-9]+(?:[.,][0-9]+)?")
    nominal = bool(display.ShowDimensionValue and not display.GetOverride()
                   and ex._qi(dim.Tolerance, "DimensionTolerance").Type == 0 and printable)
    return dict(name=dim.FullName, annotation_id=annotation.GetName(), view=view.Name, kind="chamfer",
                value_mm=length / MM, angle_deg=math.degrees(radians), dangling=bool(annotation.IsDangling()),
                associative=len(edges) == 2, nominal=nominal,
                prefix=display.GetText(ex._k("swDimensionTextPrefix", 1)) or "",
                print_nominal=text, attachments_mm=[model_line_endpoints_mm(ex, e) for e in edges],
                model_reference_mm=[[v / MM for v in ex._qi(pt, "MathPoint").ArrayData] for pt in points[:2]])


def _profile(ex, view):
    from .hole_faces import _face

    if view.ReferencedDocument.GetType() != ex.c.swDocPART:
        raise ValueError("chamfer profiles require a part view")
    component, = view.GetVisibleComponents() or ()
    edges = view.GetVisibleEntities2(component, ex.c.swViewEntityType_Edge) or ()
    if len(edges) > 1024:
        raise ValueError("too many profile edges")
    lines, faces = [], []
    for raw in edges:
        edge = ex._qi(raw, "Edge")
        curve = ex._qi(edge.GetCurve(), "Curve")
        if curve is not None and curve.IsLine():
            line = model_line_endpoints_mm(ex, raw)
            lines.append(line)
            if sum(abs(x-y) > 1e-6 for x, y in zip(*line, strict=True)) != 2:
                continue
            for item in edge.GetTwoAdjacentFaces2() or ():
                face = ex._qi(item, "Face2")
                if face is None or not ex._qi(face.GetSurface(), "Surface").IsPlane():
                    continue
                boundary = face.GetEdges() or ()
                if len(boundary) == 4:
                    patch = _face(ex, face, edges=boundary)
                    if patch["kind"] == "plane" and len(patch["lines"]) == 4:
                        faces.append(dict(line_index=len(lines)-1, **patch))
    return lines, faces


def select_corner(ex, view, ref, anchor, corner):
    """A coordinate pick can silently attach a short bevel's note to a long side."""
    from ...view_dimensions import _same_edge, corner_edges

    edges = corner_edges(**corner)
    midpoints = [tuple(sum(axis)/2 for axis in zip(*edge, strict=True)) for edge in edges]
    projected = project_model_points_mm(ex, view, midpoints)
    targets = [edge for edge, pt in zip(edges, projected, strict=True) if anchor and math.dist(pt, anchor) <= .02]
    if len(targets) != 1:
        raise OpFailed(f"{ref}: expected one projected corner at {anchor}")
    part = ex._qi(view.ReferencedDocument, "PartDoc")
    matches = []
    for body in part.GetBodies2(ex._k("swSolidBody", 0), False) or ():
        for raw in ex._qi(body, "Body2").GetEdges() or ():
            curve = ex._qi(ex._qi(raw, "Edge").GetCurve(), "Curve")
            if curve is not None and curve.IsLine() and _same_edge(targets[0], model_line_endpoints_mm(ex, raw)):
                matches.append(raw)
    if len(matches) != 1 or not view.SelectEntity(ex._qi(matches[0], "Entity"), False):
        raise OpFailed(f"{ref}: cannot select a unique chamfer in {view.Name}")


def read_corner_notes(ex):
    """Measure generated C leaders on the open sheet, independently of native dimensions."""
    drawing = ex._qi(ex.model, "DrawingDoc")
    rows = []
    for sheet, group in drawing_sheets_in_order(drawing):
        for view in group[1:]:
            for note in view_notes(ex, view):
                text = str(note.GetText() or "").strip()
                if not re.match(r"^4\s*[-×xX]\s*C\s*[0-9]", text):
                    continue
                ann = ex._qi(note.GetAnnotation(), "Annotation")
                if (not ex._native_annotation_visible(ann) or ann.IsDangling() or ann.GetLeaderCount() != 1
                        or (ann.Layer and not ex.model.GetLayerManager().GetLayer(ann.Layer).Printable)):
                    raise ValueError(f"{view.Name}: hidden, unprintable or detached corner note")
                edge, = ex._native_annotation_targets(ann)
                ends = model_line_endpoints_mm(ex, edge)
                midpoint = [sum(axis)/2 for axis in zip(*ends, strict=True)]
                point, = project_model_points_mm(ex, view, [midpoint])
                lines, faces = _profile(ex, view)
                nominal = printable_nominal(ex, ann, drawing, sheet, pattern=r"4×C[0-9]+(?:\.[0-9]+)?")
                rows.append(dict(sheet=sheet, view=view.Name, role=standard_view_role(view), name=ann.GetName(),
                                 text=text, print_nominal=nominal, midpoint_mm=point, attached_mm=ends,
                                 profile_lines_mm=lines, chamfer_faces=faces))
    return rows


def read(ex, selected):
    drawing = ex._qi(ex.model, "DrawingDoc")
    result = {"sizes_mm": native_sheet_sizes(drawing), "views": []}
    unreadable = (AttributeError, TypeError, ValueError, OpFailed,
                  getattr(getattr(ex, "pythoncom", None), "com_error", OSError))
    strict = selected is not None
    if strict and ex._drawing_length_to_mm() != 1:
        raise OpFailed("view dimension checks require a millimetre drawing")
    for page, (sheet, group) in enumerate(drawing_sheets_in_order(drawing), 1):
        for view in group[1:]:
            if strict and (sheet, view.Name) not in selected:
                continue
            source = view.ReferencedDocument
            if strict and (source is None or not source.GetPathName()):
                raise OpFailed(f"{view.Name}: missing drawing model")
            dimensions, diameters = [], []
            for raw in view.GetDisplayDimensions() or ():
                display = ex._qi(raw, "DisplayDimension")
                annotation = ex._qi(display.GetAnnotation(), "Annotation")
                row = ex._native_view_dimension(display, view)
                if row is None and display.Type2 == 10:
                    try:
                        dimensions.append(_chamfer(ex, display, annotation, view, drawing, sheet))
                        continue
                    except unreadable:
                        pass  # Keep the unsupported entry, including in scoped exclusions.
                if row is None and display.Type2 in (3, 4, 5, 10):
                    dimensions.append({"status": "unsupported", "name": annotation.GetName(),
                                       "kind": {3: "angular", 4: "arc_length", 5: "radial", 10: "chamfer"}[display.Type2]})
                    continue
                if (row is None or (annotation.Layer and not ex.model.GetLayerManager().GetLayer(annotation.Layer).Printable)
                        or not display.GetUseDocUnits()):
                    if strict:
                        raise OpFailed(f"{view.Name}: unsupported, hidden, nonprinting or custom-unit dimension")
                    dimensions.append({"status": "unsupported"})
                    continue
                row["print_nominal"] = printable_nominal(ex, display, drawing, sheet)
                if not strict and row.get("kind") == "diameter":
                    diameters.append((row, annotation))
                if row.get("kind") == "ordinate":
                    row["annotation_id"] = annotation.GetName()
                    dim = ex._qi(display.GetDimension2(0), "Dimension")
                    points = dim.ReferencePoints or ()
                    row["axis"] = {"h": "x", "v": "y"}.get(_legacy_orientation(ex, display))
                    row["scale"] = view.ScaleDecimal
                    row["references_mm"] = [[float(c) * 1000 for c in ex._qi(pt, "MathPoint").ArrayData[:2]]
                                            for pt in points]
                    row["dangling"] = bool(annotation.IsDangling())
                dimensions.append(row)
            entry = {"page": page, "sheet": sheet, "view": view.Name,
                     "model": source.GetPathName() if source is not None else None,
                     "configuration": view.ReferencedConfiguration, "dimensions": dimensions}
            if any(d.get("kind") == "chamfer" and d.get("print_nominal") for d in dimensions):
                try:
                    entry["profile_lines_mm"], entry["chamfer_faces"] = _profile(ex, view)
                except unreadable:
                    entry["profile_lines_mm"] = None
            if not strict and source is not None:
                # Read the native transform, independently of dimension text and view names.
                try:
                    origin, *ends = project_model_points_mm(ex, view, [(0, 0, 0), (1, 0, 0), (0, 1, 0), (0, 0, 1)])
                    entry["model_projection"] = dict(
                        origin_mm=origin, axes_xy_per_mm=[[x - origin[0], y - origin[1]] for x, y in ends])
                except (AttributeError, TypeError, ValueError, getattr(getattr(ex, "pythoncom", None), "com_error", OSError)):
                    entry["model_projection"] = None
            if not strict and any(d.get("dangling") for d in dimensions):
                from .ordinate_repair import repair_circles

                try:
                    entry["repair_circles"] = repair_circles(ex, view, diameters)
                except (AttributeError, TypeError, ValueError, getattr(getattr(ex, "pythoncom", None), "com_error", OSError)) as exc:
                    entry["measurement_error"] = str(exc)
            result["views"].append(entry)
    return result
