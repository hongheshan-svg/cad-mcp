"""Create and recheck native toleranced spans and hole-to-midplane offsets."""

import json
import math
from decimal import Decimal

from .executor import MM, OpFailed, drawing_dimension_id
from .part_drawing_geometry import _distance_to_segment, model_line_endpoints_mm, project_model_points_mm


_PROPERTY = "CADMCP_SECTION_FLOOR_DIMENSIONS"
_GROOVE_PROPERTY = "CADMCP_GROOVE_WIDTH_DIMENSIONS"
_DISTANCE_PROPERTY = "CADMCP_EDGE_DISTANCES"
_WITNESS_TOLERANCE_MM = .002


def _digits(values):
    return max(0, *(-Decimal(f"{value:.12g}").as_tuple().exponent for value in values))


def _projected_match(ends, point, axis, projection):
    """Match a line, not a nearby fillet tangent or a point at an intersection."""
    second = 2 if projection == "front" else 1
    normal = 3 - second
    across, along = (0, second) if axis == "x" else (second, 0)
    offset, position = point if axis == "x" else reversed(point)
    lo, hi = sorted(endpoint[along] for endpoint in ends)
    return (all(abs(endpoint[across] - offset) <= 1e-6 for endpoint in ends)
            and abs(ends[0][normal] - ends[1][normal]) <= 1e-6 and lo < position < hi)


def _dimension_model_edges(ex, native, ref, view, points, axis, pos, method):
    part = ex._qi(native.ReferencedDocument, "PartDoc")
    bodies = part.GetBodies2(ex._k("swSolidBody", 0), False) or ()
    if len(bodies) != 1:
        raise OpFailed(f"{ref}: expected one solid body")
    # Include hidden edges. SelectByID2 at drawing coordinates can snap to
    # adjacent rounded corners even when the requested line is visible.
    candidates = [[], []]
    normal = 1 if view == "front" else 2
    for raw in ex._qi(bodies[0], "Body2").GetEdges() or ():
        edge = ex._qi(raw, "Edge")
        if not ex._qi(edge.GetCurve(), "Curve").IsLine():
            continue
        ends = [tuple(v / MM for v in ex._qi(vertex, "Vertex").GetPoint())
                for vertex in (edge.GetStartVertex(), edge.GetEndVertex())]
        for point, choices in zip(points, candidates, strict=True):
            if len(point) == 3:
                if _distance_to_segment(point, *ends) <= _WITNESS_TOLERANCE_MM and all(
                        abs(end[i]-point[i]) <= _WITNESS_TOLERANCE_MM for end in ends for i in ("xyz".index(axis), 2)):
                    choices.append((ends[0][normal], raw))
            elif _projected_match(ends, point, axis, view):
                choices.append((ends[0][normal], raw))
    depths = []
    ex.model.ActivateView(native.Name)
    ex.model.ClearSelection2(True)
    try:
        for index, choices in enumerate(candidates):
            if not choices:
                raise OpFailed(f"{ref}: no straight model edge at {points[index]} in {view}")
            depth, raw = (max if view == "top" else min)(choices, key=lambda item: item[0])
            if (not native.SelectEntity(ex._qi(raw, "Entity"), bool(index))
                    or ex.model.SelectionManager.GetSelectedObjectCount2(-1) != index + 1):
                raise OpFailed(f"{ref}: unable to select distinct model edges")
            depths.append(depth)
        display = getattr(ex.model, method)(pos[0] * MM, pos[1] * MM, 0.)
    finally:
        ex.model.ClearSelection2(True)
    if display is None:
        raise OpFailed(f"{ref}: native edge dimension was not created")
    ex.readback.setdefault("dim_refs", []).append(ref)
    return ex._qi(display, "DisplayDimension"), depths


def _witnesses(ex, view, display, points, ref, axis="z", projection=None):
    annotation = ex._qi(display.GetAnnotation(), "Annotation")
    entities = ex._native_annotation_targets(annotation)
    kinds = tuple(ex._annotation_entity_types(annotation))
    if len(entities) != 2 or ((axis == "z" and not projection or kinds) and kinds != (ex._k("swSelEDGES", 1),) * 2):
        raise OpFailed(f"{ref}: dimension requires both native edges")
    index = "xyz".index(axis)
    if axis != "z" and not projection:
        # Drawing-context vertices can mix sheet and part coordinates.
        model = ex._qi(view.ReferencedDocument, "ModelDoc2")
        entities = [model.Extension.GetCorresponding2(edge) for edge in entities]
        if any(edge is None for edge in entities):
            raise OpFailed(f"{ref}: cannot resolve groove edges in the part")
    edges = sorted((model_line_endpoints_mm(ex, edge) for edge in entities), key=lambda endpoints: endpoints[0][index])
    for point, ends in zip(points, edges, strict=True):
        if projection:
            if not _projected_match(ends, point, axis, projection):
                raise OpFailed(f"{ref}: actual edge {ends} misses the specified projection {point}")
            continue
        if (any(abs(endpoint[index] - point[index]) > _WITNESS_TOLERANCE_MM for endpoint in ends)
                or (axis != "z" and any(abs(endpoint[2] - point[2]) > _WITNESS_TOLERANCE_MM for endpoint in ends))
                or _distance_to_segment(point, *ends) > _WITNESS_TOLERANCE_MM):
            raise OpFailed(f"{ref}: selected edge {ends} does not contain the specified point {point}")
    return edges


def _dimension_midplane(ex, native, ref, target, position):
    x, y, z = target["center_mm"]
    left, right = target["sides_mm"]
    h = target["mid_y_mm"]
    a, b, rim, mid = project_model_points_mm(ex, native, [
        (left, h, z), (right, h, z), (x, y + target["radius_mm"], z), ((left + right) / 2, h, z)])
    model = ex.model
    model.ActivateView(native.Name)
    model.ClearSelection2(True)
    try:
        for index, point in enumerate((a, b), 1):
            if not ex._select_drawing_entity(native.Name, ref, point, ("EDGE",), index):
                raise OpFailed(f"{ref}: adjacent outer side not selected")
        if ex._qi(model, "DrawingDoc").InsertCenterLine2() is None:
            raise OpFailed(f"{ref}: cannot create an associative centerline")
        model.EditRebuild3()
        model.ClearSelection2(True)
        if (not ex._select_drawing_entity(native.Name, ref, rim, ("EDGE",), 1, arc=True)
                or not model.Extension.SelectByID2("", "CENTERLINE", mid[0]*MM, mid[1]*MM, 0., True, 0, None, 0)
                or model.SelectionManager.GetSelectedObjectCount2(-1) != 2):
            raise OpFailed(f"{ref}: could not select hole and centerline")
        display = model.AddHorizontalDimension2(position[0]*MM, position[1]*MM, 0.)
        if display is None:
            raise OpFailed(f"{ref}: cannot create a native horizontal dimension")
        ex.readback.setdefault("dim_refs", []).append(ref)
        return ex._qi(display, "DisplayDimension")
    finally:
        model.ClearSelection2(True)


def _midplane_witnesses(ex, display, target, ref):
    annotation = ex._qi(display.GetAnnotation(), "Annotation")
    entities = ex._native_annotation_targets(annotation)
    if len(entities) != 2 or tuple(ex._annotation_entity_types(annotation)) != (1, 103):
        raise OpFailed(f"{ref}: expected a native hole edge and centerline")
    curve = ex._qi(ex._qi(entities[0], "Edge").GetCurve(), "Curve")
    circle = curve.CircleParams if curve.IsCircle() else None
    if (not circle or abs(abs(circle[5]) - 1) > 1e-8
            or math.dist([v / MM for v in circle[:3]], target["center_mm"]) > 1e-6
            or abs(circle[6] / MM - target["radius_mm"]) > 1e-6):
        raise OpFailed(f"{ref}: wrong hole rim {circle}")
    center = ex._qi(ex._qi(entities[1], "CenterLine").GetAnnotation(), "Annotation")
    sides = ex._native_annotation_targets(center)
    if len(sides) != 2 or tuple(ex._annotation_entity_types(center)) != (1, 1):
        raise OpFailed(f"{ref}: centerline requires two native side edges")
    edges = sorted((model_line_endpoints_mm(ex, side) for side in sides), key=lambda e: e[0][0])
    for ends, x in zip(edges, target["sides_mm"], strict=True):
        if not _projected_match(ends, (x, target["mid_y_mm"]), "x", "top"):
            raise OpFailed(f"{ref}: centerline is not attached to the specified plate sides {edges}")
    return edges


def _measure(ex, view, display, record):
    ref = record["ref"]
    row = ex._native_view_dimension(display, view)
    if (not row or row["kind"] != "linear" or not row["associative"] or not row["nominal"]
            or not math.isclose(row["value_mm"], record["value_mm"], rel_tol=0, abs_tol=.001)):
        raise OpFailed(f"{ref}: native dimension does not measure {record['value_mm']:g} mm: {row}")
    if target := record.get("midplane"):
        edges = _midplane_witnesses(ex, display, target, ref)
    else:
        edges = _witnesses(ex, view, display, record["witness_points_mm"], ref, record.get("axis", "z"), record.get("projection"))
    if record.get("projection"):
        normal = 1 if record["projection"] == "front" else 2
        if any(abs(ends[0][normal] - depth) > 1e-6 for ends, depth in zip(edges, record["edge_depths_mm"], strict=True)):
            raise OpFailed(f"{ref}: edge changed through the projection depth")
    dim = ex._qi(display.GetDimension2(0), "Dimension")
    tolerance = ex._qi(dim.Tolerance, "DimensionTolerance")
    symmetric = record["tolerance_type"] == "symmetric"
    upper = tolerance.GetMaxValue() / MM
    lower = tolerance.GetMinValue() / MM
    kind = ex._k("swTolSYMMETRIC", 4) if symmetric else ex._k("swTolBILAT", 2)
    precision = display.GetPrimaryTolPrecision2
    nominal_precision = display.GetPrimaryPrecision2
    nominal_precision = nominal_precision() if callable(nominal_precision) else nominal_precision
    if (tolerance.Type != kind or nominal_precision != _digits((record["value_mm"],))
            or (precision() if callable(precision) else precision) != record["tolerance_precision"]
            or any(not math.isclose(actual, expected, rel_tol=0, abs_tol=1e-8 if record.get("projection") else .0001)
                   for actual, expected in zip((lower, upper), record["deviations_mm"], strict=True))):
        raise OpFailed(f"{ref}: saved deviations or display precision do not match the specification")
    return {**record, **row, "deviations_mm": [lower, upper], "nominal_precision": nominal_precision, "attached_edges_mm": edges}


def create(ex, view, ref, value, points, position, deviations, *, axis="z", projected=False, midplane=None):
    native_view = ex.views[view]
    model_points = ([(x, 0., h) if view == "front" else (x, h, 0.) for x, h in points] if projected else points)
    picks = project_model_points_mm(ex, native_view, model_points)
    if axis == "x":
        method, pos = "AddHorizontalDimension2", ((picks[0][0] + picks[1][0]) / 2, position[1])
    else:
        method, pos = "AddVerticalDimension2", (position[0], (picks[0][1] + picks[1][1]) / 2)
    if midplane:
        display = _dimension_midplane(ex, native_view, ref, midplane, position)
    elif projected:
        display, depths = _dimension_model_edges(ex, native_view, ref, view, points, axis, position, method)
    elif axis in ("x", "y"):
        # The top lip and the floor of a through groove project onto the
        # same line. Select the 3-D witness before adding the dimension.
        display, _ = _dimension_model_edges(ex, native_view, ref, view, points, axis, pos, method)
    else:
        display = ex._qi(ex._dim_between_edges(view, ref, picks, pos, method), "DisplayDimension")
    try:
        lower, upper = deviations
        symmetric = math.isclose(lower, -upper, rel_tol=0, abs_tol=1e-10)
        precision = _digits(deviations)
        nominal_precision = _digits((value,))
        keep = ex._k("swDoNotChangePrecisionSetting", -1)
        if (max(precision, nominal_precision) > 8 or not ex._set_bilateral(display, upper, lower, ref, symmetric=symmetric)
                or display.SetPrecision3(nominal_precision, keep, precision, keep) != 0):
            raise OpFailed(f"{ref}: could not set native tolerances and precision")
        dim = ex._qi(display.GetDimension2(0), "Dimension")
        record = {"ref": ref, "id": drawing_dimension_id(dim.FullName), "view": native_view.Name, "view_role": view,
                  "value_mm": value, "deviations_mm": list(deviations), "witness_points_mm": [list(p) for p in points],
                  "tolerance_type": "symmetric" if symmetric else "bilateral", "tolerance_precision": precision}
        if projected:
            record["projection"] = view
            if midplane:
                record["midplane"] = midplane
                depths = [midplane["center_mm"][2]] * 2
            record["edge_depths_mm"] = depths
        if axis != "z" or projected:
            record["axis"] = axis
        if record["id"] is None:
            raise OpFailed(f"{ref}: could not identify the native section thickness dimension")
        evidence = _measure(ex, native_view, display, record)
    except OpFailed:
        ex._delete_dimension(display)
        raise
    group, key = ("section_floor_dimensions", _PROPERTY) if axis == "z" else ("groove_width_dimensions", _GROOVE_PROPERTY)
    if projected:
        group, key = "edge_distances", _DISTANCE_PROPERTY
    records = ex.readback.setdefault(group, [])
    records.append(record)
    ex.op_set_custom_properties({key: json.dumps(records, separators=(",", ":"))})
    return evidence


def read(ex, *, sheets=None, grooves=False, projected=False, expected=None):
    extension = getattr(ex.model, "Extension", None)
    properties = extension.CustomPropertyManager("") if extension is not None else None
    key = _DISTANCE_PROPERTY if projected else _GROOVE_PROPERTY if grooves else _PROPERTY
    present = properties is not None and key in (properties.GetNames() or ())
    records = json.loads(properties.Get6(key, False)[2]) if present else []
    if expected and records != expected:
        raise OpFailed(f"Saved drawing lost or changed dimension bindings for {[r['ref'] for r in expected]}")
    if not present:
        return []
    by_view = {}
    if sheets is None:
        sheets = ex._qi(ex.model, "DrawingDoc").GetViews() or ()
    for group in sheets:
        by_view.update((view.Name, view) for view in group[1:])
    evidence = []
    for record in records:
        view = by_view.get(record["view"])
        if view is not None:
            for raw in view.GetDisplayDimensions() or ():
                display = ex._qi(raw, "DisplayDimension")
                dim = ex._qi(display.GetDimension2(0), "Dimension")
                if dim is not None and drawing_dimension_id(dim.FullName) == record["id"]:
                    evidence.append(_measure(ex, view, display, record))
                    break
            else:
                raise OpFailed(f"{record['ref']}: saved toleranced dimension is missing")
        else:
            raise OpFailed(f"{record['ref']}: saved dimension view is missing")
    return evidence
