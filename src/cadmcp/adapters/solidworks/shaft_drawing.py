"""Native sleeve sections and two-step flanged pins with linked dimensions."""
from __future__ import annotations

import json
import math
import re
from pathlib import Path

from ...standards import fmt_deviation, limit_deviations
from .executor import MM, OpFailed
from .shaft import controlled_shaft, read as read_shaft

RECIPE = "CADMCP_ShaftDrawing"
BORE = "bore0_dia"
DIMENSION = re.compile(r"step(\d+)_(len|dia)\Z")
EPSILON = 0.035  # mm in projection space
PIN_REFS = {"step0_dia", "step1_dia", "step0_len", "step1_len", "overall_z"}


def bind_flange_pin(plan, part, model_file, ops):
    """Only the explicitly identified trial uses this five-dimension drawing contract."""
    from ...detailing import shaft_open_step
    from ...errors import SPEC_INVALID, CadError
    from ..native import NativeOp

    if getattr(part, "properties", {}).get("TrialGeometry") != "FlangePin":
        return
    dimensions = [op.args for op in ops if op.op == "shaft_dimension"]
    if (plan.layout != "shaft" or not controlled_shaft(part) or part.shaft_bores or len(part.shaft_steps) != 2
            or part.shaft_steps[0][1] >= part.shaft_steps[1][1] or plan.sections
            or [v.type for v in plan.views] != ["front"] or plan.views[0].breaks
            or plan.views[0].full_section or plan.views[0].local_sections
            or any(part.shaft_tolerances) or part.shaft_diameter_deviations
            or len(dimensions) != len(PIN_REFS) or {a["ref"] for a in dimensions} != PIN_REFS):
        raise CadError(SPEC_INVALID, "Flanged trial pin requires five dimensions on its unbroken solid shaft view")
    model = dict(shaft_steps=part.shaft_steps, bbox_mm=(0, 0, sum(s[0] for s in part.shaft_steps)))
    reference = f"step{shaft_open_step(part)}_len"
    planned = {}
    for args in dimensions:
        ref = args["ref"]
        expected = _model_value(model, ref)
        diameter = ref.endswith("_dia")
        kind = "diameter" if diameter else "linear"
        if (args["view"] != "front" or args["kind"] != kind or args.get("hide_text")
                or args.get("orient") != ("v" if diameter else "h") or len(args.get("pts") or ()) != 2):
            raise CadError(SPEC_INVALID, f"{ref}: expected a visible flanged pin {kind} dimension")
        planned[ref] = expected
        args.update(expected=expected, required=True, managed=dict(
            kind=kind, reference=ref == reference, fit=None, solid_pair=True))
    index = next(i for i, op in enumerate(ops) if op.op == "save_as")
    ops.insert(index, NativeOp("record_shaft_drawing", {"refs": list(planned)}))
    export, = (op.args for op in ops if op.op == "export" and op.args["format"] == "pdf")
    export.update(required=True, reopen_saved=True, expected_flange_pin=dict(model=str(model_file), values=planned))


def verify_saved_pin(ex, expected):
    """Reopen verification must agree with the planned values and the identities assigned before saving."""
    source = Path(expected["model"]).resolve()
    result = read(ex, expected_sources=[source], expected_bindings=ex.readback.get("shaft_dimensions", {}))
    if not result or not result.get("solid_pair"):
        raise OpFailed("SolidWorks lost the flanged pin's saved dimension bindings")
    for row in result["dimensions"]:
        if not math.isclose(row["value_mm"], expected["values"][row["ref"]], rel_tol=0, abs_tol=.001):
            raise OpFailed(f"{row['ref']}: saved shaft dimension differs from the flanged pin design")
    return result["dimensions"]


def _check_pin_rims(ex, model, ref, entities):
    """Distinguish equal-length stages by the two attached model circles."""
    from .hole_note_print import _edge_circle, _matches_rim

    (first, small), (last, large) = model["shaft_steps"]
    ends = {"step0_len": [(0., [small]), (first, [small, large])],
            "step1_len": [(first, [small, large]), (first+last, [large])],
            "overall_z": [(0., [small]), (first+last, [large])]}
    circles = [_edge_circle(ex, entity) for entity in entities]
    for z, diameters in ends[ref]:
        hits = [circle for circle in circles if any(
            _matches_rim(circle, dict(center_mm=[0., 0., z], axis=[0., 0., 1.], diameter_mm=d)) for d in diameters)]
        if len(hits) != 1:
            raise OpFailed(f"{ref}: wrong or missing flanged pin rim at Z={z:g}")
        circles.remove(hits[0])


def plan_dimensions(plan, part):
    if (plan.layout != "shaft" or not controlled_shaft(part) or not part.shaft_bores
            or [view.type for view in plan.views] != ["front"] or plan.views[0].breaks
            or not plan.views[0].full_section or plan.views[0].local_sections or plan.sections
            or not any(dim.ref == BORE for dim in plan.dims)):
        return None
    if any(d.view != "front" or d.kind not in {"linear", "diameter"}
           or (d.ref not in {"overall_z", BORE} and not DIMENSION.fullmatch(d.ref)) for d in plan.dims):
        return None
    return {d.ref: {"kind": d.kind, "reference": bool((d.extra or {}).get("reference")),
                    "fit": (d.extra or {}).get("fit"),
                    **({"numeric_diameter": True} if "shaft_diameter_deviations" in (d.extra or {}) else {})}
            for d in plan.dims}


def dimension_key(native):
    parts = str(native.FullName).split("@")
    if len(parts) < 2 or not all(parts[:2]):
        raise OpFailed("SolidWorks did not return a persistent shaft dimension identity")
    return "@".join(parts[:2])


def _fit_text(fit, diameter):
    if not fit:
        return "", None
    code = fit["code"]
    if not fit["show_deviations"]:
        return code, {"code": code, "mode": "code"}
    deviations = limit_deviations(diameter, code)
    if deviations is None:
        raise OpFailed(f"No verified fit deviations for {diameter:g}{code}")
    upper, lower = deviations
    suffix = f"{code}({fmt_deviation(upper)}/{fmt_deviation(lower)})"
    return suffix, {"code": code, "mode": "deviations", "upper_mm": upper, "lower_mm": lower}


def format_dimension(ex, display, native, record, value, *, write=False):
    prefix = "<MOD-DIAM>" if record["kind"] == "diameter" else ""
    suffix, fit = _fit_text(record["fit"], value)
    p_field = ex._k("swDimensionTextPrefix", 1)
    s_field = ex._k("swDimensionTextSuffix", 2)
    nominal_tolerance = ex._k("swTolNONE", 0)
    if write:
        display.SetText(p_field, prefix)
        display.SetText(s_field, suffix)
        display.ShowParenthesis = record["reference"]
        if not record.get("numeric_diameter"):
            native.Tolerance.Type = nominal_tolerance
    if (display.GetText(p_field) != prefix or display.GetText(s_field) != suffix
            or bool(display.ShowParenthesis) != record["reference"]
            or (not record.get("numeric_diameter") and native.Tolerance.Type != nominal_tolerance)):
        raise OpFailed(f"SolidWorks shaft dimension {dimension_key(native)} has stale fit text or reference formatting")
    result = {"prefix": prefix, "suffix": suffix, "reference": record["reference"]}
    if fit is not None:
        result["fit"] = fit
    return result


def _coord_count(value):
    if not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0 or value != int(value):
        raise OpFailed("SolidWorks returned an invalid drawing polyline record")
    return int(value)


def _inline_assembly_curve(raw, i, previous):
    """Recognize SW 2024's (0,17) inline run only between two joined straight segments."""
    # Despite the second field, the observed run has no geometry block. Require
    # the complete 9-point record, identical style, and both 3D joins in metres.
    end = i + 9 + 3*9
    if previous != i-15 or end+15 > len(raw):
        return False
    line = (0, 0, 0, 0, -1, 1, -1, 0, 2)
    return (tuple(raw[previous:previous+9]) == line and tuple(raw[end:end+9]) == line
            and tuple(raw[i+2:i+9]) == (*line[2:8], 9)
            and all(map(math.isfinite, raw[i+9:end]))
            and math.dist(raw[i-3:i], raw[i+9:i+12]) <= 1e-9
            and math.dist(raw[end-3:end], raw[end+9:end+12]) <= 1e-9)


def _paired_assembly_curves(raw, start):
    """SW 2024 can clip the first of two matching curves at an occlusion.

    Only skip the complete five-record group. The partial curve, its mate
    and the bordering lines must never serve as print evidence.
    """
    line = (0, 0, 0, 0, -1, 1, -1, 0, 2)
    if tuple(raw[start:start+9]) != line:
        return None
    first = start+15
    if (first+9 > len(raw) or tuple(raw[first:first+8]) != (0, 17, *line[2:8])
            or raw[first+8] not in (5, 6)):
        return None
    middle = first+9+3*int(raw[first+8])
    second = middle+15
    if not _inline_assembly_curve(raw, second, middle) or tuple(raw[second:second+2]) != (0, 17):
        return None
    end = second+36
    if not all(map(math.isfinite, raw[start:end+15])):
        return None
    a, b = raw[start+9:first], raw[middle+9:second]
    partial, complete = raw[first+9:middle], raw[second+9:end]
    if (math.dist(a[3:], partial[:3]) > 1e-9 or math.dist(a[:3], complete[-3:]) > 1e-9
            or math.dist(b[3:], raw[end+12:end+15]) > 1e-9):
        return None
    # Opposite parallel flanks, matching chord lengths before the clipped final step.
    u, v = ([p-q for p, q in zip(edge[:3], edge[3:])] for edge in (a, b))
    if min(math.hypot(*u), math.hypot(*v)) < 1e-9 or math.dist(
            [x/math.hypot(*u) for x in u], [-x/math.hypot(*v) for x in v]) > 1e-7:
        return None
    def lengths(data):
        return [math.dist(data[i:i+3], data[i+3:i+6]) for i in range(0, len(data)-3, 3)]
    short, full = lengths(partial), lengths(complete)
    complete_steps = len(short)-1
    if min(full) <= 1e-9 or not 1e-9 < short[-1] < full[complete_steps]:
        return None
    if math.dist(short[:-1], full[:complete_steps]) > 1e-9 or math.dist(full, full[::-1]) > 1e-9:
        return None
    return end+15


def polylines(raw, *, assembly_outline=False):
    """Read the documented GetPolylines7 variable-length records."""
    output = []
    i, previous = 0, None
    while i < len(raw):
        # SW 2024 retains the full allocation when a mode excludes lines; the
        # unused remainder is zero-filled, including partial record lengths.
        if raw[i] == 0 and not any(raw[i:]):
            break
        if i + 9 > len(raw):
            raise OpFailed("SolidWorks returned a truncated drawing polyline")
        kind, geometry_size = map(_coord_count, raw[i:i + 2])
        if assembly_outline and (kind, geometry_size) == (0, 0):
            end = _paired_assembly_curves(raw, i)
            if end is not None:
                previous, i = None, end
                continue
        if (assembly_outline and (kind, geometry_size) == (0, 17)
                and _inline_assembly_curve(raw, i, previous)):
            # Do not use the exceptional record itself as evidence of a printed edge.
            previous, i = i, i + 36
            continue
        previous = i
        if (kind, geometry_size) not in ((0, 0), (1, 12)):
            raise OpFailed("SolidWorks returned an unknown drawing polyline type")
        header = i + 2 + geometry_size + 6
        if header >= len(raw):
            raise OpFailed("SolidWorks lost the drawing polyline point count")
        count = _coord_count(raw[header])
        start = header + 1
        i = start + 3 * count
        if count < 2 or i > len(raw) or not all(map(math.isfinite, raw[start:i])):
            raise OpFailed("SolidWorks returned an incomplete drawing polyline")
        output.append(tuple((raw[j] / MM, raw[j + 1] / MM) for j in range(start, i, 3)))
    return output


def _native_polylines(ex, view, mode, *, assembly_outline=False):
    # Early-bound makepy normally returns (edge array, output polyline array).
    # An explicit by-reference variant also covers a late-bound returned view.
    argument_error = getattr(ex.pythoncom, "com_error", TypeError)
    try:
        returned = view.GetPolylines7(mode)
    except (TypeError, argument_error):
        returned = None
    if isinstance(returned, tuple) and len(returned) == 2 and (returned[1] is None or isinstance(returned[1], (list, tuple))):
        return polylines(returned[1] or (), assembly_outline=assembly_outline)
    slot = ex.win32.VARIANT(ex.pythoncom.VT_BYREF | ex.pythoncom.VT_VARIANT, None)
    returned = view.GetPolylines7(mode, slot)
    if slot.value is not None:
        return polylines(slot.value, assembly_outline=assembly_outline)
    if isinstance(returned, tuple) and len(returned) == 2 and isinstance(returned[1], (list, tuple)):
        return polylines(returned[1], assembly_outline=assembly_outline)
    return []


def _section_geometry(ex, view, model):
    outlines = _native_polylines(ex, view, 1)
    vertices = [p for poly in outlines for p in poly]
    if not vertices:
        raise OpFailed("SolidWorks returned no visible sectional geometry")
    low, high = min(x for x, _ in vertices), max(x for x, _ in vertices)
    bottom, top = min(y for _, y in vertices), max(y for _, y in vertices)
    length, diameter = model["bbox_mm"][2], model["bbox_mm"][0]
    scale = next((ratio for ratio in (float(view.ScaleDecimal), 1.) if ratio > 0
                  and abs(high - low - ratio * length) <= EPSILON
                  and abs(top - bottom - ratio * diameter) <= EPSILON), None)
    if scale is None:
        raise OpFailed("SolidWorks longitudinal view does not span the complete shaft at its drawing scale")
    center = (bottom + top) / 2
    offset = float(model["shaft_bore_mm"]) * scale / 2
    walls = []
    for sign in (-1, 1):
        height = center + sign * offset
        paths = sorted(sorted((a[0], b[0])) for poly in outlines for a, b in zip(poly, poly[1:])
                       if max(abs(a[1] - height), abs(b[1] - height)) <= EPSILON)
        cursor = low
        for start, stop in paths:
            if start <= cursor + EPSILON:
                cursor = max(cursor, stop)
        if abs(cursor - high) > EPSILON:
            raise OpFailed("SolidWorks longitudinal section lost a full-length visible bore wall")
        walls.append({"height_mm": sign * model["shaft_bore_mm"] / 2, "axial_bounds_mm": [0., length]})
    hatch_counts = [0, 0]
    for path in _native_polylines(ex, view, 2):
        lowest, highest = min(y for _, y in path), max(y for _, y in path)
        if highest <= center - offset + EPSILON:
            hatch_counts[0] += 1
        elif lowest >= center + offset - EPSILON:
            hatch_counts[1] += 1
        else:
            raise OpFailed("SolidWorks shaft section hatching crosses the bore cavity")
    if not all(hatch_counts):
        raise OpFailed("SolidWorks shaft section is missing hatches on one side of the bore")
    return {"view": "front", "axis_offset_mm": 0., "associative": True, "walls": walls,
            "hatch_counts": hatch_counts}


def _section(ex, view, model, refresh):
    features = view.GetBreakOutSections() or ()
    if len(features) != 1:
        raise OpFailed("SolidWorks shaft drawing lost its unique native longitudinal section")
    feature = ex._qi(features[0], "Feature")
    definition = ex._qi(feature.GetDefinition(), "BrokenOutSectionFeatureData")
    depth = model["bbox_mm"][0] / 2
    if not math.isclose(definition.Depth / MM, depth, abs_tol=0.002):
        if not refresh:
            raise OpFailed("SolidWorks shaft section no longer cuts through the shaft axis")
        if not definition.AccessSelections(ex.model, None):
            raise OpFailed("SolidWorks could not access the existing longitudinal cut")
        modified = False
        try:
            definition.EditSketch = False
            definition.Depth = depth * MM
            modified = bool(feature.ModifyDefinition(definition, ex.model, None))
        finally:
            if not modified:
                definition.ReleaseSelectionAccess()
        if not modified or not ex.model.EditRebuild3():
            raise OpFailed("SolidWorks could not refresh its native shaft section depth")
    return _section_geometry(ex, view, model)


def _model_value(model, ref):
    if ref == "overall_z":
        return model["bbox_mm"][2]
    if ref == BORE:
        return model["shaft_bore_mm"]
    match = DIMENSION.fullmatch(ref)
    if not match or int(match[1]) >= len(model["shaft_steps"]):
        raise OpFailed(f"SolidWorks shaft source no longer supplies {ref}")
    return model["shaft_steps"][int(match[1])][1 if match[2] == "dia" else 0]


def _work_axis(ex, view, total):
    axes = view.GetCenterLines() or ()
    if len(axes) != 1:
        raise OpFailed("SolidWorks shaft drawing lost its unique native centerline")
    axis = ex._qi(axes[0], "CenterLine")
    annotation = ex._qi(axis.GetAnnotation(), "Annotation")
    if not ex._native_annotation_visible(annotation) or len(ex._native_annotation_targets(annotation)) != 2:
        raise OpFailed("SolidWorks shaft centerline is not linked to both bore walls")
    sketch = ex._qi(view.GetCenterLineSketch(), "Sketch")
    segments = sketch.GetSketchSegments() if sketch is not None else ()
    if not segments or len(segments) != 1:
        raise OpFailed("SolidWorks shaft centerline has no unique native drawn segment")
    length = ex._qi(segments[0], "SketchSegment").GetLength() / MM
    paper_scale = float(view.ScaleDecimal)
    scale = next((ratio for ratio in (paper_scale, 1.) if ratio > 0 and paper_scale > 0
                  and total - EPSILON <= length / ratio <= total + 10. / paper_scale), None)
    if scale is None:
        raise OpFailed("SolidWorks shaft centerline no longer spans the complete bore")
    return {"name": "shaft_axis", "view": "front", "associative": True, "line_length_mm": length / scale}


def read(ex, *, refresh=False, sheets=None, expected_sources=(), include_targets=False, expected_bindings=None):
    properties = ex.model.Extension.CustomPropertyManager("")
    if RECIPE not in (properties.GetNames() or ()):
        return None
    saved = properties.Get6(RECIPE, False)
    try:
        recipe = json.loads(saved[2] if isinstance(saved, tuple) else saved)
    except (TypeError, ValueError, IndexError) as exc:
        raise OpFailed("SolidWorks shaft drawing has invalid native dimensions metadata") from exc
    if sheets is None:
        sheets = ex._qi(ex.model, "DrawingDoc").GetViews() or ()
    if len(sheets) != 1 or len(sheets[0]) != 2 or sheets[0][1].Name != recipe["view"]:
        raise OpFailed("SolidWorks shaft drawing does not retain its single planned longitudinal view")
    view = sheets[0][1]
    source = view.ReferencedDocument
    if expected_sources and (source is None or Path(source.GetPathName()).resolve() not in {
            Path(path).resolve() for path in expected_sources}):
        raise OpFailed("SolidWorks shaft drawing resolved a different copy of its native model")
    model = read_shaft(ex, model=source) if source is not None else None
    if model is None:
        raise OpFailed("SolidWorks shaft drawing does not reference its controlled native shaft")
    solid = model["shaft_bore_mm"] is None
    if solid:
        records = recipe["dimensions"]
        if (len(model["shaft_steps"]) != 2 or model["shaft_steps"][0][1] >= model["shaft_steps"][1][1]
                or set(records) != PIN_REFS or (expected_bindings is not None and expected_bindings != records)
                or len({r["native"] for r in records.values()}) != len(PIN_REFS)
                or sum(bool(r["reference"]) for r in records.values()) != 1
                or any(r.get("solid_pair") is not True or r["kind"] != ("diameter" if ref.endswith("_dia") else "linear")
                       or r["fit"] is not None or (r["reference"] and not ref.endswith("_len"))
                       for ref, r in records.items())):
            raise OpFailed("SolidWorks flanged pin lost its five distinct native dimension bindings")
    else:
        ex.model.ViewZoomtofit2()  # SolidWorks generates polylines only inside the visible bounds after a model change.
        section = _section(ex, view, model, refresh)
        centerline = _work_axis(ex, view, model["bbox_mm"][2])
    expected = {row["native"]: (ref, row) for ref, row in recipe["dimensions"].items()}
    dimensions = []
    seen = set()
    for display in view.GetDisplayDimensions() or ():
        native = display.GetDimension2(0)
        if native is None or (key := dimension_key(native)) not in expected:
            if solid:
                raise OpFailed("Unexpected native dimension on the flanged pin view")
            continue
        ref, record = expected[key]
        value = native.SystemValue / MM
        annotation = display.GetAnnotation()
        entities = ex._native_annotation_targets(annotation)
        if (key in seen or not ex._native_annotation_visible(annotation) or not display.ShowDimensionValue
                or display.GetOverride() or len(entities) != 2
                or not math.isclose(value, _model_value(model, ref), rel_tol=0, abs_tol=.001 if solid else .02)):
            raise OpFailed(f"SolidWorks shaft dimension {ref} is detached, overridden or differs from the solid")
        if solid:
            actual = ex._native_view_dimension(display, view)
            if not actual or actual["kind"] != record["kind"] or not actual["nominal"] or not actual["associative"]:
                raise OpFailed(f"{ref}: expected a visible nominal flanged pin dimension")
            if record["kind"] == "linear":
                _check_pin_rims(ex, model, ref, entities)
        seen.add(key)
        styling = format_dimension(ex, display, native, record, value, write=refresh and bool(record["fit"]))
        targets = ex.drawing_dimension_targets(view, entities) if include_targets and record["kind"] == "linear" else []
        dimensions.append({"name": key, "ref": ref, "kind": record["kind"], "view": "front", "value_mm": value,
                           "associative": True, "nominal": True, **styling,
                           **({"attachment_targets": targets} if targets else {})})
    if seen != expected.keys():
        raise OpFailed("SolidWorks shaft drawing lost original native dimensions")
    if solid:
        return {"views": ["front"], "dimensions": dimensions, "solid_pair": True}
    return {"views": ["front"], "dimensions": dimensions, "section": section, "centerlines": [centerline], "dangling": 0}
