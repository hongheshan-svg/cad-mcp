"""Save and recheck numeric deviations on an associated shaft diameter."""

import json
import math
from decimal import Decimal

from .executor import MM, OpFailed, drawing_dimension_id


_PROPERTY = "CADMCP_SHAFT_DIAMETER_TOLERANCES"


def _measure(ex, view, display, record):
    ref = record["ref"]
    row = ex._native_view_dimension(display, view)
    annotation = ex._qi(display.GetAnnotation(), "Annotation")
    if (not row or row["kind"] != "diameter" or not row["associative"] or not row["nominal"]
            or row["prefix"] != "<MOD-DIAM>" or row["suffix"]
            or len(ex._native_annotation_targets(annotation)) != 2):
        raise OpFailed(f"{ref}: expected a visible native diameter dimension attached to two outlines")
    precision = display.GetPrimaryTolPrecision2
    precision = precision() if callable(precision) else precision
    actual = row.get("diameter_tolerance", {})
    if (precision != record["precision"] or any(
            not math.isclose(actual.get(side, math.nan), limit, rel_tol=0, abs_tol=1e-9)
            for side, limit in zip(("lower", "upper"), record["deviations_mm"], strict=True))):
        raise OpFailed(f"{ref}: native shaft diameter deviations or display precision differ from the specification")
    return {**record, **row}


def _clear_top_outline(ex, display, ref, top_mm):
    ex.model.GraphicsRedraw2()
    annotation = ex._qi(display.GetAnnotation(), "Annotation")
    data = ex._qi(annotation.GetDisplayData(), "DisplayData")
    starts = [data.GetTextPositionAtIndex(i)[1] for i in range(data.GetTextCount())
              if data.GetTextAtIndex(i).strip()]
    if not starts or not all(map(math.isfinite, starts)):
        raise OpFailed(f"{ref}: could not locate the visible shaft diameter text")
    shift = (top_mm + 1.) * MM - min(starts)
    if shift > .1 * MM:
        position = annotation.GetPosition
        x, y, z = position() if callable(position) else position
        if not annotation.SetPosition2(x, y + shift, z):
            raise OpFailed(f"{ref}: could not move the diameter text above the shaft outline")


def set_numeric_diameter(ex, view, display, ref, value, deviations, top_mm=None):
    display = ex._qi(display, "DisplayDimension")
    try:
        lower, upper = deviations
        precision = max(0, *(-Decimal(f"{number:.15g}").as_tuple().exponent for number in deviations))
        keep = ex._k("swDoNotChangePrecisionSetting", -1)
        ex._set_dimension_affixes(display, "<MOD-DIAM>", "")
        if (precision > 8 or not ex._set_bilateral(display, upper, lower, ref)
                or display.SetPrecision3(keep, keep, precision, keep) != 0):
            raise OpFailed(f"{ref}: could not set native diameter deviations and display precision")
        if top_mm is not None:
            _clear_top_outline(ex, display, ref, top_mm)
        native = ex._qi(display.GetDimension2(0), "Dimension")
        identity = drawing_dimension_id(native.FullName) if native is not None else None
        if identity is None:
            raise OpFailed(f"{ref}: could not identify the native diameter dimension")
        record = {"ref": ref, "id": identity, "view": view.Name, "deviations_mm": list(deviations),
                  "precision": precision}
        measured = _measure(ex, view, display, record)
        if not math.isclose(measured["value_mm"], value, rel_tol=0, abs_tol=.001):
            raise OpFailed(f"{ref}: expected native diameter {value:g} mm, got {measured['value_mm']:g} mm")
    except OpFailed:
        ex._delete_dimension(display)
        raise
    records = ex.readback.setdefault("shaft_diameter_tolerances", [])
    records.append(record)
    ex.op_set_custom_properties({_PROPERTY: json.dumps(records, separators=(",", ":"))})
    return measured


def read(ex, *, sheets=None):
    extension = getattr(ex.model, "Extension", None)
    if extension is None:
        return []
    properties = extension.CustomPropertyManager("")
    if _PROPERTY not in (properties.GetNames() or ()):
        return []
    records = json.loads(properties.Get6(_PROPERTY, False)[2])
    if sheets is None:
        sheets = ex._qi(ex.model, "DrawingDoc").GetViews() or ()
    views = {view.Name: view for group in sheets for view in group[1:]}
    evidence = []
    for record in records:
        view = views.get(record["view"])
        if view is None:
            raise OpFailed(f"{record['ref']}: saved numeric shaft diameter view is missing")
        for raw in view.GetDisplayDimensions() or ():
            display = ex._qi(raw, "DisplayDimension")
            native = ex._qi(display.GetDimension2(0), "Dimension")
            if native is not None and drawing_dimension_id(native.FullName) == record["id"]:
                evidence.append(_measure(ex, view, display, record))
                break
        else:
            raise OpFailed(f"{record['ref']}: saved native shaft diameter is missing")
    return evidence
