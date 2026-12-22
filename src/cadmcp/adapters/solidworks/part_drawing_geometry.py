"""Resolve visible SolidWorks part geometry in drawing-sheet coordinates."""
from __future__ import annotations

import json
import math
import re

from .executor import MM, OpFailed, drawing_dimension_id, drawing_sheets_in_order


_SHAFT_BORE_DEPTHS = "CADMCP_SHAFT_BORE_DEPTHS"


def printable_nominal(ex, display, drawing, sheet, *, pattern=r"[+−-]?\d+(?:[.,]\d+)?"):
    try:
        data = ex._qi(display.GetDisplayData(), "DisplayData")
        texts = [(index, str(data.GetTextAtIndex(index) or "").strip()) for index in range(data.GetTextCount())]
        (index, text), = [(index, text) for index, text in texts if text]
        if not re.fullmatch(pattern, text):
            return None
        x, y = (float(value) / MM for value in data.GetTextPositionAtIndex(index)[:2])
        angle = float(data.GetTextAngleAtIndex(index))
        height = float(data.GetTextHeightAtIndex(index)) / MM
        if not all(map(math.isfinite, (x, y, angle, height))) or height <= 0:
            return None
        page = list(drawing.GetSheetNames()).index(sheet) + 1
    except (AttributeError, TypeError, ValueError, getattr(getattr(ex, "pythoncom", None), "com_error", OSError)):
        return None
    return {"page": page, "text": text, "anchor_mm": [x, y], "angle_rad": angle, "height_mm": height}


def _transform_point(ex, transform, coordinates):
    point = ex.math.CreatePoint(coordinates).MultiplyTransform(transform)
    return ex._qi(point, "MathPoint").ArrayData


def project_model_points_mm(ex, view, points):
    return [tuple(value / MM for value in _transform_point(ex, view.ModelToViewTransform,
                                                           tuple(coordinate * MM for coordinate in point))[:2])
            for point in points]


def visible_vertices(ex, view):
    document = view.ReferencedDocument
    for component in view.GetVisibleComponents() or ():
        for item in view.GetVisibleEntities2(component, ex.c.swViewEntityType_Vertex) or ():
            vertex = ex._qi(document.Extension.GetCorresponding2(item), "Vertex")
            if vertex is not None:
                point = _transform_point(ex, view.ModelToViewTransform, vertex.GetPoint())
                yield point[:2], ex._qi(item, "Entity")


def visible_circles(ex, view):
    """Yield native circular edges with their center and radius in model mm."""
    for component in view.GetVisibleComponents() or ():
        for raw in view.GetVisibleEntities2(component, ex.c.swViewEntityType_Edge) or ():
            edge = ex._qi(raw, "Edge")
            curve = ex._qi(edge.GetCurve(), "Curve")
            if curve is not None and curve.IsCircle():
                x, y, z, _, _, _, r = curve.CircleParams
                yield (x / MM, y / MM, z / MM), r / MM, raw


def _projected_hole_pair(ex, view, display, value, circles):
    """Match both witnesses to one pair of distinct equal-radius visible rims."""
    dim = ex._qi(display.GetDimension2(0), "Dimension")
    points = dim.ReferencePoints or ()
    if len(points) < 2:
        return None
    references = [tuple(v / MM for v in ex._qi(p, "MathPoint").ArrayData) for p in points[:2]]
    a, b = sorted(project_model_points_mm(ex, view, references))
    scale = float(view.ScaleDecimal)
    if not math.isfinite(scale) or scale <= 0 or not math.isfinite(value) or value <= 0:
        return None
    tol = .002 * scale
    if abs(a[1] - b[1]) > tol or not math.isclose(b[0] - a[0], value * scale, abs_tol=tol):
        return None
    visible = project_model_points_mm(ex, view, [point for point, _, _ in circles])
    matches = [[i for i, p in enumerate(visible) if math.dist(ref, p) <= tol] for ref in (a, b)]
    pairs = [(i, j) for i in matches[0] for j in matches[1] if i != j
             and math.isclose(circles[i][1], circles[j][1], abs_tol=.002)]
    if len(pairs) != 1:
        return None
    rims = [circles[i] for i in pairs[0]]
    if not all(math.isfinite(r) and r > 0 for _, r, _ in rims):
        return None
    [origin] = project_model_points_mm(ex, view, [(0., 0., 0.)])
    centers = [[round((v - base) / scale, 5) for v, base in zip(p, origin, strict=True)] for p in (a, b)]
    return centers, rims


def projected_hole_pitch(ex, view, display, value, circles):
    """Verify both witnesses against native circular rims in the drawing view."""
    pair = _projected_hole_pair(ex, view, display, value, circles)
    return pair[0] if pair else None


def formed_pitch_evidence(ex, view, display, row, value, circles):
    """SW may expose only projected witnesses for a dimension between inclined holes."""
    if (not row or row["kind"] != "linear" or not row["nominal"]
            or not math.isclose(row["value_mm"], value, abs_tol=.001)):
        return None
    annotation = ex._qi(display.GetAnnotation(), "Annotation")
    if annotation.IsDangling():
        return None
    pair = _projected_hole_pair(ex, view, display, value, circles)
    if pair is None:
        return None
    centers, rims = pair
    raw = annotation.GetAttachedEntities3() or ()
    return dict(associative=True, association_source="projected_hole_centers",
                native_id=drawing_dimension_id(row["name"]),
                get_attached_entities3_count=len(raw),
                get_attached_entities3_null_count=sum(entity is None for entity in raw),
                projected_hole_centers_mm=centers, projected_hole_radius_mm=rims[0][1],
                hole_rims_mm=[dict(center=list(c), radius=r) for c, r, _ in rims])


def verify_formed_pitch_print(path, plan, dimensions):
    """Compare the registered hole pair with the visible number at its own PDF anchor."""
    from ...pdf_delivery import inspect_view_dimension_print

    pitch = verify_saved_formed_pitch(plan, {"dimensions": dimensions})
    if pitch is None:
        return None
    nominal = pitch.get("print_nominal")
    if not nominal or not math.isclose(float(nominal["text"].replace(",", ".").replace("−", "-")),
                                       pitch["value_mm"], rel_tol=0, abs_tol=.001):
        raise ValueError("formed pitch has no matching display nominal")
    check, = inspect_view_dimension_print(path, [pitch])
    return dict(check, native_id=pitch["native_id"], projected_hole_centers_mm=pitch["projected_hole_centers_mm"])


def verify_saved_formed_pitch(plan, native):
    """Require the two measured rims to be the planned inner or outer pair."""
    expected = [d for d in plan.dims if d.ref == "tray_end_pitch" and "circle_radius" in (d.extra or {})]
    if not expected:
        return None
    dim, = expected
    rows = [r for r in native["dimensions"] if r.get("association_source") == "projected_hole_centers"]
    if len(rows) != 1:
        raise ValueError("missing or ambiguous saved formed hole pitch")
    row = rows[0]
    count, nulls = row.get("get_attached_entities3_count"), row.get("get_attached_entities3_null_count")
    if type(count) is not int or type(nulls) is not int or not 0 <= nulls <= count:
        raise ValueError("saved formed hole pitch lacks valid GetAttachedEntities3 counts")
    if (not row.get("native_id") or row["native_id"] != drawing_dimension_id(row["name"])
            or row["kind"] != "linear" or row["nominal"] is not True or row["associative"] is not True
            or not math.isclose(row["value_mm"], dim.value, abs_tol=.001)):
        raise ValueError("saved formed hole pitch identity or nominal value changed")
    radius = dim.extra["circle_radius"]
    rims = row["hole_rims_mm"]
    centers = row["projected_hole_centers_mm"]
    if (len(rims) != 2 or len(centers) != 2
            or not math.isclose(row["projected_hole_radius_mm"], radius, abs_tol=.002)
            or not all(math.isclose(rim["radius"], radius, abs_tol=.002) for rim in rims)):
        raise ValueError("saved formed hole pitch has unexpected rims")
    # The left view projects along X with -Y to the right. Exclude another
    # pair with the same pitch and diameter but different depth or height.
    for pair in (dim.extra["model_edge_points"], dim.extra["inner_centers"]):
        if all(math.dist(rim["center"], point) <= .002 and math.dist(center, (-point[1], point[2])) <= .002
               for point, rim, center in zip(sorted(pair, key=lambda p: -p[1]), rims, centers, strict=True)):
            return row
    raise ValueError("saved formed hole pitch references different hole centers")


def pick_extent(vertices, axis: int, high: bool, near: float):
    """Prefer a vertex on the outermost projected plane near the annotation."""
    if not vertices:
        raise OpFailed("no visible part vertices")
    side = (max if high else min)(p[axis] for p, _ in vertices)
    candidates = [(p, e) for p, e in vertices if abs(p[axis] - side) < 1e-7]
    return min(candidates, key=lambda item: abs(item[0][1-axis] - near))


def pick_wall_vertex(vertices, axis, point, half_span_mm, scale):
    """Require the planned wall coordinate and a vertex on its finite projected span."""
    tol = (.006 + .001 * scale) * MM  # sheet coordinates are rounded to 0.01 mm
    other = 1 - axis
    near = point[other] * MM
    hits = [(abs(p[other] - near), entity) for p, entity in vertices
            if abs(p[axis] - point[axis]*MM) <= tol and abs(p[other] - near) <= half_span_mm*scale*MM + tol]
    return min(hits, key=lambda pair: pair[0])[1] if hits else None


def select_extents(ex, view, orient, pos, expected):
    axis = 0 if orient == "h" else 1
    vertices = list(visible_vertices(ex, view))
    a, b = (pick_extent(vertices, axis, high, pos[1-axis] * MM) for high in (False, True))
    if not math.isclose(b[0][axis] - a[0][axis], expected * MM * view.ScaleDecimal, abs_tol=0.01 * MM):
        raise OpFailed("visible part vertices do not span the planned extent")
    data = ex.model.SelectionManager.CreateSelectData()
    data.View = view
    if not a[1].Select4(False, data) or not b[1].Select4(True, data):
        raise OpFailed("could not select the projected extent vertices")


def select_projected_rim(ex, view, rim):
    """Select a complete end circle projected edge-on, even if SW hides a silhouette."""
    from .hole_note_print import _edge_circle, _matches_rim

    matches = [edge for _, _, edge in visible_circles(ex, view)
               if _matches_rim(_edge_circle(ex, edge), rim)]
    if len(matches) != 1:
        raise OpFailed(f"expected one projected end rim, got {len(matches)}")
    data = ex.model.SelectionManager.CreateSelectData()
    data.View = view
    if not ex._qi(matches[0], "Entity").Select4(False, data):
        raise OpFailed("could not select the projected end rim")


def select_shaft_end_rims(ex, view, expected, *, axis=0):
    """A sectioned circular end can have no selectable projected vertices."""
    circles = list(visible_circles(ex, view))
    if not circles:
        raise OpFailed("no visible circular rims on the shaft ends")
    centers = project_model_points_mm(ex, view, [center for center, _, _ in circles])
    positions = [point[axis] for point in centers]
    ends = (min(positions), max(positions))
    if not math.isclose(ends[1] - ends[0], expected * view.ScaleDecimal, abs_tol=.002):
        raise OpFailed("the projected circular rims do not span the specified shaft length")
    data = ex.model.SelectionManager.CreateSelectData()
    data.View = view
    for index, end in enumerate(ends):
        _, _, raw = max((circle for x, circle in zip(positions, circles, strict=True) if abs(x - end) < .0005),
                        key=lambda circle: circle[1])
        if not ex._qi(raw, "Entity").Select4(bool(index), data):
            raise OpFailed("could not select the circular end rims in the shaft view")


def select_shaft_bore_rims(ex, view, axial_range):
    """Find the actual rim of a coaxial bore at each of its axial limits."""
    start, end, radius, _ = axial_range
    circles = list(visible_circles(ex, view))
    selection = ex.model.SelectionManager.CreateSelectData()
    selection.View = view
    for index, z in enumerate((start, end)):
        raw = next((edge for point, r, edge in circles if math.dist(point, (0, 0, z)) < 0.002
                    and math.isclose(r, radius, abs_tol=0.002)), None)
        if raw is None or not ex._qi(raw, "Entity").Select4(bool(index), selection):
            raise OpFailed(f"no selectable bore rim of radius {radius:g} mm at Z={z:g}")


def shaft_bore_witnesses(view, points, axial_range, side):
    """Pick end and shoulder edges just inside their material in the axial section."""
    start, end, radius, opening = axial_range
    offset = min(radius / 4, 0.8)
    center = view.Position[1] / MM
    return [(x, center + side * (radius + offset if z == opening else radius - offset) * view.ScaleDecimal)
            for (x, _), z in zip(points, (start, end), strict=True)]


def _display_dimensions(ex, view):
    dimensions = {}
    for raw in view.GetDisplayDimensions() or ():
        display = ex._qi(raw, "DisplayDimension")
        dimension = ex._qi(display.GetDimension2(0), "Dimension")
        if dimension is not None:
            dimensions[dimension.FullName] = display
    return dimensions


def place_shaft_bore_depth(ex, role, ref, points, position, method, axial_range, expected):
    """Keep one measured depth and remove every provisional dimension created by SolidWorks."""
    view = ex.views[role]
    original = _display_dimensions(ex, view)
    side = 1 if position[1] > view.Position[1] / MM else -1
    attempts = [None, *(shaft_bore_witnesses(view, points, axial_range, sign) for sign in (side, -side)), points]
    for witnesses in attempts:
        if not ex.model.ActivateView(view.Name):
            raise OpFailed(f"{ref}: could not activate the shaft section view")
        ex.model.ClearSelection2(True)
        try:
            if witnesses is None:
                select_shaft_bore_rims(ex, view, axial_range)
                getattr(ex.model, method)(position[0] * MM, position[1] * MM, 0.)
            else:
                ex._dim_between_edges(role, ref, witnesses, position, method)
        except OpFailed:
            pass
        finally:
            ex.model.ClearSelection2(True)

        added = {name: display for name, display in _display_dimensions(ex, view).items() if name not in original}
        matches = [name for name, display in added.items()
                   if (row := ex._native_view_dimension(display, view)) and row["kind"] == "linear"
                   and row["associative"] and row["nominal"]
                   and math.isclose(row["value_mm"], expected, rel_tol=0, abs_tol=.001)]
        keep = matches[0] if len(matches) == 1 else None
        for name, display in added.items():
            if name == keep:
                continue
            annotation = ex._qi(display.GetAnnotation(), "Annotation")
            ex.model.ClearSelection2(True)
            try:
                selected = annotation.Select3(False, None) or ex.model.Extension.SelectByID2(
                    name, "DIMENSION", 0., 0., 0., False, 0, None, 0)
                if not selected or not ex.model.Extension.DeleteSelection2(0):
                    raise OpFailed(f"{ref}: could not remove provisional dimension {name}")
            finally:
                ex.model.ClearSelection2(True)

        current = _display_dimensions(ex, view)
        if current.keys() != original.keys() | ({keep} if keep else set()):
            raise OpFailed(f"{ref}: native dimensions changed unexpectedly during depth placement")
        if keep:
            return current[keep]
    raise OpFailed(f"{ref}: could not associate the specified {expected:g} mm shaft bore depth")


def record_shaft_bore_depth(ex, view, display, ref, value):
    dimension = ex._qi(display.GetDimension2(0), "Dimension")
    identity = drawing_dimension_id(dimension.FullName) if dimension is not None else None
    if identity is None:
        raise OpFailed(f"{ref}: could not identify the native shaft bore depth")
    records = ex.readback.setdefault("shaft_bore_depths", [])
    records.append({"ref": ref, "id": identity, "view": view.Name, "value_mm": value})
    ex.op_set_custom_properties({_SHAFT_BORE_DEPTHS: json.dumps(records, separators=(",", ":"))})


def read_shaft_bore_depths(ex, *, sheets=None):
    extension = getattr(ex.model, "Extension", None)
    if extension is None:
        return []
    properties = extension.CustomPropertyManager("")
    if _SHAFT_BORE_DEPTHS not in (properties.GetNames() or ()):
        return []
    records = json.loads(properties.Get6(_SHAFT_BORE_DEPTHS, False)[2])
    drawing = ex._qi(ex.model, "DrawingDoc")
    views = {view.Name: (sheet, view) for sheet, group in drawing_sheets_in_order(drawing, view_groups=sheets)
             for view in group[1:]}
    evidence = []
    for record in records:
        ref, view_name = record["ref"], record["view"]
        if view_name not in views:
            raise OpFailed(f"{ref}: saved shaft bore depth view is missing")
        sheet, view = views[view_name]
        matches = [display for name, display in _display_dimensions(ex, view).items()
                   if drawing_dimension_id(name) == record["id"]]
        if len(matches) != 1:
            raise OpFailed(f"{ref}: saved shaft bore depth dimension is missing or ambiguous")
        display, = matches
        row = ex._native_view_dimension(display, view)
        annotation = ex._qi(display.GetAnnotation(), "Annotation")
        if (not row or row["kind"] != "linear" or not row["nominal"]
                or len(ex._native_annotation_targets(annotation)) != 2
                or not math.isclose(row["value_mm"], record["value_mm"], rel_tol=0, abs_tol=.001)):
            raise OpFailed(f"{ref}: saved shaft bore depth lost its native association or nominal value")
        nominal = printable_nominal(ex, display, drawing, sheet)
        if nominal is None or not math.isclose(float(nominal["text"].replace(",", ".").replace("−", "-")),
                                               row["value_mm"], rel_tol=0, abs_tol=.001):
            raise OpFailed(f"{ref}: could not verify the displayed shaft bore depth in {sheet}/{view_name}")
        evidence.append({**record, **row, "sheet": sheet, "print_nominal": nominal})
    return evidence


def _distance_to_segment(point, start, end):
    direction = tuple(b - a for a, b in zip(start, end, strict=True))
    length2 = sum(c * c for c in direction)
    if not length2:
        return math.dist(point, start)
    fraction = sum((p - a) * d for p, a, d in zip(point, start, direction, strict=True)) / length2
    t = max(0., min(1., fraction))
    return math.dist(point, (a + t * d for a, d in zip(start, direction, strict=True)))


def model_line_endpoints_mm(ex, entity):
    edge = ex._qi(entity, "Edge")
    curve = ex._qi(edge.GetCurve(), "Curve")
    if curve is None or not curve.IsLine():
        raise OpFailed("drawing witness is not a straight edge")
    return [tuple(value / MM for value in ex._qi(vertex, "Vertex").GetPoint())
            for vertex in (edge.GetStartVertex(), edge.GetEndVertex())]


def part_isometric_samples(ex, view):
    """Witness visible geometry of saved part or assembly isometric views."""
    part = getattr(view, "ReferencedDocument", None)
    document_type = getattr(part, "GetType", None)
    if not callable(document_type):
        return []
    kind = document_type()
    if kind == getattr(ex.c, "swDocASSEMBLY", 2):
        from .assembly_drawing import assembly_isometric_samples

        return assembly_isometric_samples(ex, view)
    if kind != ex.c.swDocPART:
        return []
    bodies = ex._qi(part, "PartDoc").GetBodies2(ex._k("swSolidBody", 0), True) or ()
    if len(bodies) != 1:
        return []
    body = ex._qi(bodies[0], "Body2")
    is_sheet = getattr(body, "IsSheetMetal", None)
    count_faces = getattr(body, "GetFaceCount", None)
    if not callable(is_sheet) or (not is_sheet() and (not callable(count_faces) or not 1 <= count_faces() <= 64)):
        return []
    lines = set()
    for component in view.GetVisibleComponents() or ():
        for raw in view.GetVisibleEntities2(component, ex.c.swViewEntityType_Edge) or ():
            edge = ex._qi(raw, "Edge")
            curve = ex._qi(edge.GetCurve(), "Curve")
            if curve is not None and curve.IsLine() and edge.GetStartVertex() is not None and edge.GetEndVertex() is not None:
                a, b = project_model_points_mm(ex, view, model_line_endpoints_mm(ex, edge))
                if math.dist(a, b) >= 4.:
                    lines.add(tuple(sorted((a, b))))
    if len(lines) < 3:
        return []
    longest = sorted(lines, key=lambda line: (-math.dist(*line), line))[:8]
    return [[tuple(a + (b - a) * fraction for a, b in zip(start, end, strict=True)) for fraction in (.25, .5, .75)]
            for start, end in longest]


def select_model_line_edges(ex, view, points, axis=None):
    """Select visible straight edges on the model datum planes or at exact picks."""
    edges = []
    for component in view.GetVisibleComponents() or ():
        for raw in view.GetVisibleEntities2(component, ex.c.swViewEntityType_Edge) or ():
            edge = ex._qi(raw, "Edge")
            curve = ex._qi(edge.GetCurve(), "Curve")
            if curve is None or not curve.IsLine():
                continue
            start, end = (ex._qi(v, "Vertex") for v in (edge.GetStartVertex(), edge.GetEndVertex()))
            if start is not None and end is not None:
                edges.append((raw, start.GetPoint(), end.GetPoint()))
    if not edges:
        raise OpFailed(f"{view.Name}: no visible straight model edges")
    selection = ex.model.SelectionManager
    data = selection.CreateSelectData()
    data.View = view
    for index, point in enumerate(points, 1):
        target = tuple(coordinate * MM for coordinate in point)
        eligible = edges
        if axis is not None:
            eligible = [edge for edge in edges if all(abs(p[axis] - target[axis]) <= .002 * MM for p in edge[1:])]
        if not eligible:
            raise OpFailed(f"{view.Name}: no visible edge on the datum plane at model point {point}")
        raw, start, end = min(eligible, key=lambda edge: _distance_to_segment(target, *edge[1:]))
        if axis is None and _distance_to_segment(target, start, end) > .02 * MM:
            raise OpFailed(f"{view.Name}: no visible edge at model point {point}")
        if not ex._qi(raw, "Entity").Select4(index > 1, data) or selection.GetSelectedObjectCount2(-1) != index:
            raise OpFailed(f"{view.Name}: could not select distinct model edges")


def create_virtual_sharp(ex, view, edges, point):
    """Generate witness geometry from two edges and keep its constrained point."""
    model = ex.model
    sketch = ex._qi(view.GetSketch(), "Sketch")
    before = len(sketch.GetSketchPoints2() or ()) if sketch is not None else 0
    previous_witness = view.GetWitnessGeomInfo()
    [pick] = project_model_points_mm(ex, view, [point])
    select_model_line_edges(ex, view, edges)
    free_point = ex._qi(model.SketchManager.CreatePoint(pick[0] * MM, pick[1] * MM, 0.), "SketchPoint")
    witness = view.GetWitnessGeomInfo()
    if free_point is None or witness is None or witness == previous_witness:
        raise OpFailed(f"{view.Name}: selected edges did not create a virtual sharp")
    model.ClearSelection2(True)
    selection = model.SelectionManager
    data = selection.CreateSelectData()
    data.View = view
    # CreatePoint leaves a second, free sketch point in addition to the virtual sharp.
    if (not free_point.Select4(False, data) or selection.GetSelectedObjectCount2(-1) != 1
            or not model.Extension.DeleteSelection2(0) or view.GetWitnessGeomInfo() != witness
            or len(ex._qi(view.GetSketch(), "Sketch").GetSketchPoints2() or ()) != before + 1):
        raise OpFailed(f"{view.Name}: could not isolate the constrained virtual sharp")
    model.ClearSelection2(True)
    return pick


def select_slot_center(ex, view, target):
    """Select the slot's center mark using the actual drawing-view sketch frame."""
    transform = ex._qi(view.GetSketch(), "Sketch").ModelToSketchTransform.Inverse()
    matches = []
    mark = ex._qi(view.GetFirstCenterMark(), "CenterMark")
    while mark is not None:
        annotation = ex._qi(mark.GetAnnotation(), "Annotation")
        if mark.GroupCount == 1 and annotation is not None and not annotation.IsDangling():
            point = _transform_point(ex, transform, mark.GetPosition(0))
            if math.dist(point[:2], [c * MM for c in target]) < 0.06 * MM:
                matches.append(point)
        mark = ex._qi(mark.GetNext(), "CenterMark")
    if len(matches) != 1:
        return False
    x, y, _ = matches[0]
    return ex.model.Extension.SelectByID2("", "CENTERMARKSYMS", x, y, 0., True, 0, None, 0)


def select_bend(ex, view, ref, points, orient, expected, blank_span):
    axis = 0 if orient == "h" else 1
    other = 1 - axis
    scale = view.ScaleDecimal
    start = points[0][axis] * MM
    ends = (start, start + blank_span * MM * scale)
    tolerance = .001 * MM
    matches = []
    for item, p, q in _view_bends(ex, view):
        if math.isclose(p[axis], q[axis], abs_tol=tolerance):
            for side in (-1, 1):
                datum = p[axis] + side * expected * MM * scale
                if any(abs(datum - end) < .03 * MM for end in ends):
                    matches.append((item, datum, p[axis], tuple(sorted((p[other], q[other])))))

    def same_bend(rows):
        _, datum, coord, _ = rows[0]
        return all(abs(row[1] - datum) <= tolerance and abs(row[2] - coord) <= tolerance for row in rows)

    if len(matches) > 1 and not same_bend(matches):
        target = points[1][axis] * MM
        matches = [row for row in matches if abs(row[1] - start) < .03 * MM and abs(row[2] - target) < .03 * MM]
    spans = sorted(row[3] for row in matches)
    if (not matches or not same_bend(matches)
            or any(first[1] > second[0] + tolerance for first, second in zip(spans, spans[1:]))):
        raise OpFailed(f"{ref}: no unique native bend line for the planned distance")
    # A cut across the bend can split its sketch line into several collinear segments.
    for item, datum, coordinate, (lo, hi) in sorted(matches, key=lambda row: row[3][1] - row[3][0], reverse=True):
        target = list(points[0])
        target[axis] = datum / MM
        target[other] = (lo + hi) / (2 * MM)
        if not ex._select_drawing_entity(view.Name, ref, target, ("EDGE",), 1):
            continue
        data = ex.model.SelectionManager.CreateSelectData()
        data.View = view
        if not ex._qi(item, "SketchSegment").Select4(True, data):
            raise OpFailed(f"{ref}: could not select the native bend line")
        return (datum + coordinate) / (2 * MM)
    raise OpFailed(f"{ref}: could not select the outer blank edge")


def flat_outline_pick_points(ex, view, points, orient):
    """Align both outline picks with the midpoint of a parallel bend line, away from rounded corners."""
    axis = 0 if orient == "h" else 1
    other = 1 - axis
    parallels = [(p, q) for _, p, q in _view_bends(ex, view) if abs(p[axis] - q[axis]) < MM * .001]
    if not parallels:
        raise OpFailed("the native flat view has no bend parallel to the expected pair of outline edges")
    p, q = max(parallels, key=lambda pair: abs(pair[1][other] - pair[0][other]))
    midpoint = (p[other] + q[other]) / (2 * MM)
    return [(point[axis], midpoint) if axis == 0 else (midpoint, point[axis]) for point in points]


def flat_bend_dimension_references(ex, view):
    """Match native dimension reference points to the displayed bend geometry."""
    transform = view.ModelToViewTransform
    origin = _transform_point(ex, transform, (0., 0., 0.))[:2]
    scale = float(view.ScaleDecimal)
    lines = [(a, b) for _, a, b in _view_bends(ex, view)]
    references = []
    for raw in view.GetDisplayDimensions() or ():
        display = ex._qi(raw, "DisplayDimension")
        if display.Type2 not in (2, 11, 12):
            continue
        annotation = ex._qi(display.GetAnnotation(), "Annotation")
        if not ex._native_annotation_visible(annotation):
            continue
        entities = ex._native_annotation_targets(annotation)
        if len(entities) != 2:
            continue
        types = ex._annotation_entity_types(annotation)
        slots = [i for i, entity in enumerate(entities)
                 if ex._is_flat_sketch_attachment(entity, types[i] if i < len(types) else None)]
        if not slots:
            continue
        dimension = ex._qi(display.GetDimension2(0), "Dimension")
        if dimension is None:
            continue
        points = dimension.ReferencePoints or ()
        row = {"name": dimension.FullName, "view": view.Name, "bend_lines": []}
        for i in slots:
            bend = None
            if i < len(points):
                p = ex._qi(points[i], "MathPoint").ArrayData
                paper = _transform_point(ex, transform, p)[:2]
                matches = [(a, b) for a, b in lines if _distance_to_segment(paper, a, b) <= .01 * MM]
                if len(matches) == 1:
                    bend = sorted(tuple(round((value - base) / (MM * scale), 5)
                                        for value, base in zip(endpoint, origin, strict=True))
                                  for endpoint in matches[0])
            row["bend_lines"].append(bend)
        references.append(row)
    return references


def _view_bends(ex, view):
    origin = _transform_point(ex, view.ModelToViewTransform, (0., 0., 0.))
    scale = view.ScaleDecimal
    # Flat-pattern sketch endpoints are already expressed in the view orientation.
    for item in view.GetBendLines() or ():
        line = ex._qi(item, "SketchLine")
        points = [ex._qi(v, "SketchPoint") for v in (line.GetStartPoint2(), line.GetEndPoint2())]
        p, q = [(origin[0] + scale * point.X, origin[1] + scale * point.Y) for point in points]
        yield item, p, q
