"""Persist and verify a surface finish that points at a sectioned pocket floor."""

import json
import math

from ...annotation_refs import roughness_um
from .executor import MM, OpFailed, drawing_sheets_in_order
from .part_drawing_geometry import _distance_to_segment, model_line_endpoints_mm, project_model_points_mm


_PROPERTY = "CADMCP_POCKET_FLOOR_FINISHES"


def _measure(ex, view, symbol, record):
    ref, point = record["ref"], record["floor_point_mm"]
    annotation = ex._qi(symbol.GetAnnotation(), "Annotation")
    targets = ex._native_annotation_targets(annotation)
    content = ex._surface_finish_content(symbol)
    ra = roughness_um(content["roughness_text"])
    machining = ex._const(("swSFMachining_Req", "swSFMachiningReq", "swSFMACHINING_REQ"))
    if (not ex._native_annotation_visible(annotation) or len(targets) != 1
            or tuple(ex._annotation_entity_types(annotation)) != (ex._k("swSelEDGES", 1),)
            or not symbol.IsAttached() or annotation.GetLeaderCount() != 1 or symbol.HasExtraLeader()
            or content["symbol"] != machining or ra is None or not math.isclose(ra, record["ra_um"], abs_tol=1e-9)):
        raise OpFailed(f"{ref}: native machining symbol, Ra value or leader is incomplete")
    [target] = targets
    ends = model_line_endpoints_mm(ex, target)
    if any(abs(end[2] - point[2]) > .002 for end in ends) or _distance_to_segment(point, *ends) > .002:
        raise OpFailed(f"{ref}: surface finish is attached outside the specified pocket floor")
    leader = symbol.GetLeaderAtIndex(0) or ()
    if len(leader) != 6 or not all(math.isfinite(value) for value in leader):
        raise OpFailed(f"{ref}: cannot measure the native surface finish leader")
    origin, tip = ([value / MM for value in leader[i:i+2]] for i in (0, 3))
    expected_tip, *projected_edge = project_model_points_mm(ex, view, [point, *ends])
    if _distance_to_segment(tip, *projected_edge) > .05 or math.dist(tip, expected_tip) > 1.0:
        raise OpFailed(f"{ref}: printed leader tip is away from the selected floor edge")
    return {**record, "ra_um": ra, "edge_endpoints_mm": ends, "leader_tip_mm": tip, "symbol_position_mm": origin}


def record(ex, view, symbol, ref, ra, point):
    annotation = ex._qi(symbol.GetAnnotation(), "Annotation")
    entry = {"ref": ref, "ra_um": ra, "name": annotation.GetName(), "view": view.Name, "floor_point_mm": list(point)}
    if not entry["name"]:
        raise OpFailed(f"{ref}: cannot identify the created native surface finish")
    evidence = _measure(ex, view, symbol, entry)
    entries = ex.readback.setdefault("pocket_floor_finishes", [])
    entries.append(entry)
    ex.op_set_custom_properties({_PROPERTY: json.dumps(entries, separators=(",", ":"))})
    return evidence


def read(ex, *, sheets=None):
    extension = getattr(ex.model, "Extension", None)
    if extension is None:
        return []
    properties = extension.CustomPropertyManager("")
    if _PROPERTY not in (properties.GetNames() or ()):
        return []
    entries = json.loads(properties.Get6(_PROPERTY, False)[2])
    drawing = ex._qi(ex.model, "DrawingDoc")
    order = drawing_sheets_in_order(drawing, view_groups=sheets)
    views = {view.Name: (page, name, view) for page, (name, group) in enumerate(order, 1) for view in group[1:]}
    result = []
    for entry in entries:
        location = views.get(entry["view"])
        if location is None:
            raise OpFailed(f"{entry['ref']}: section view for pocket floor surface finish is missing")
        page, sheet, view = location
        symbol = ex._qi(view.GetFirstSFSymbol(), "SFSymbol")
        while symbol is not None and ex._qi(symbol.GetAnnotation(), "Annotation").GetName() != entry["name"]:
            symbol = ex._qi(symbol.GetNext(), "SFSymbol")
        if symbol is None:
            raise OpFailed(f"{entry['ref']}: saved pocket floor surface finish is missing")
        result.append({"page": page, "sheet": sheet, **_measure(ex, view, symbol, entry)})
    return result
