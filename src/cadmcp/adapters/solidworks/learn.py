"""学习现有工程图时额外回读：图纸页（图幅、比例、模板）、视图（类型、比例）、尺寸公差与配合。
每一项单独容错：读不到就跳过，不影响其他内容。"""
from __future__ import annotations

from math import degrees
from typing import Any

from ...general_tolerances import declarations
from .executor import MM, view_notes

# swDimensionToleranceType_e
TOL_TYPES = {0: "none", 1: "basic", 2: "bilateral", 3: "limit", 4: "symmetric", 5: "min", 6: "max",
             7: "fit", 8: "fit_with_tol", 9: "fit_tol_only", 10: "block"}
# swDrawingViewTypes_e
VIEW_TYPES = {1: "sheet", 2: "section", 3: "detail", 4: "projected", 5: "auxiliary", 6: "standard", 7: "named", 8: "relative",
              9: "flat_pattern", 10: "broken", 11: "alternate_position"}
# swDwgPaperSizes_e
PAPER = {6: "A4", 7: "A4竖", 8: "A3", 9: "A2", 10: "A1", 11: "A0", 12: "custom"}


def annular_measurements(ex):
    """Read a small single solid only. Preserve native SI parameters of analytical surfaces."""
    return measure_small_solid(ex, ex.model, annular=True)


def measure_small_solid(ex, document, *, annular=False):
    part = ex._qi(document, "PartDoc")
    solids = part.GetBodies2(ex._k("swSolidBody", 0), False) or ()
    if len(solids) != 1:
        return None
    body = ex._qi(solids[0], "Body2")
    if not 4 <= body.GetFaceCount() <= 14:
        return None
    faces = []
    for raw in body.GetFaces() or ():
        face = ex._qi(raw, "Face2")
        surface = ex._qi(face.GetSurface(), "Surface")
        if surface.IsPlane():
            row = {"plane": list(surface.PlaneParams)}
        elif surface.IsCylinder():
            row = {"cylinder": list(surface.CylinderParams)}
        elif surface.IsCone():
            row = {"cone": list(surface.ConeParams)}
        else:
            return None
        edges = face.GetEdges() or ()
        if not 2 <= len(edges) <= (4 if annular else 8):
            return None
        circles = []
        for raw_edge in edges:
            curve = ex._qi(ex._qi(raw_edge, "Edge").GetCurve(), "Curve")
            if curve is not None and curve.IsCircle():
                circles.append(list(curve.CircleParams))
        if annular and len(circles) < 2:
            return None
        area = face.GetArea() * 1e6
        faces.append(dict(**row, area_mm2=area, circles=circles) if annular else
                     dict(**row, area=area, edges=circles))
    mass = body.GetMassProperties(1.)
    result = dict(volume_mm3=mass[3] * 1e9, area_mm2=mass[4] * 1e6, faces=faces)
    if not annular:
        from .plate import _exact_box
        result.update(bounds_mm=[v * 1000 for v in _exact_box(ex, body)], center_mm=[v * 1000 for v in mass[:3]])
    return result


def _safe(fn, default=None):
    try:
        return fn()
    except Exception:  # noqa: BLE001
        return default


def _printable_tolerance_notes(ex, sheet_views, size):
    width, height = size
    notes = []
    for view in sheet_views:
        for note in view_notes(ex, view):
            text = note.GetText()
            if text and declarations([text]) and ex._native_annotation_visible(note.GetAnnotation()):
                extent = note.GetExtent()
                if not extent or len(extent) != 6:
                    return None
                x0, y0, _, x1, y1, _ = extent
                if x1 > 0 and x0 < width and y1 > 0 and y0 < height:
                    notes.append(text)
    return notes


def drawing_extras(ex) -> dict[str, Any]:
    from ...learn.records import sheet_name

    drawing = ex._qi(ex.model, "DrawingDoc")
    sheets, views, dims = [], [], []
    sheet_sizes = {}
    for name in _safe(lambda: drawing.GetSheetNames(), ()) or ():
        sheet = _safe(lambda n=name: drawing.Sheet(n))
        if sheet is None:
            continue
        props = _safe(lambda s=sheet: s.GetProperties2(), ()) or ()
        row: dict[str, Any] = {"name": str(name)}
        if len(props) >= 7:
            w, h = float(props[5]) / MM, float(props[6]) / MM
            if w > 0 and h > 0:
                sheet_sizes[str(name)] = (float(props[5]), float(props[6]))
            row.update(size=sheet_name(w, h), w=round(w), h=round(h), paper=PAPER.get(int(props[0])),
                       first_angle=bool(props[4]))
            if props[3]:
                row["scale"] = f"{float(props[2]):g}:{float(props[3]):g}"
        row["template"] = str(_safe(lambda s=sheet: s.GetTemplateName(), "") or "")
        sheets.append(row)
    printable_notes = []
    measured_sheets = True
    all_views = _safe(lambda: drawing.GetViews(), ()) or ()
    for sheet_views in all_views:
        size = _safe(lambda: sheet_sizes.get(sheet_views[0].Name)) if sheet_views else None
        measured = _safe(lambda: _printable_tolerance_notes(ex, sheet_views, size)) if size else None
        if measured is None:
            measured_sheets = False
        else:
            printable_notes.extend(measured)
        for index, view in enumerate(sheet_views or ()):
            if index == 0:  # 第一个是图纸页本身
                continue
            views.append({"type": VIEW_TYPES.get(_safe(lambda v=view: int(v.Type), 0), "other"),
                          "scale": _safe(lambda v=view: round(float(v.ScaleDecimal), 6)),
                          "orientation": str(_safe(lambda v=view: v.GetOrientationName(), "") or "")})
            for display in _safe(lambda v=view: v.GetDisplayDimensions(), ()) or ():
                row = _dimension(ex, display)
                if row:
                    dims.append(row)
    result = {"sheets": sheets, "views": views, "dims": dims}
    if all_views and measured_sheets:
        result["printable_tolerance_notes"] = printable_notes
    return result


def _dimension(ex, display) -> dict | None:
    dim = _safe(lambda: display.GetDimension2(0))
    if dim is None:
        return None
    dimension_type = _safe(lambda: int(display.Type2), 0)
    kind = {3: "angular", 4: "arc_length", 5: "radial", 6: "diameter", 10: "chamfer", 16: "angular"}.get(dimension_type, "linear")
    unit = "deg" if kind == "angular" else "mm"
    angle = None
    if kind == "chamfer":
        # SystemValue alone can be the chamfer angle even for a C2 display.
        measured = _safe(lambda: ex._qi(dim, "Dimension").GetSystemChamferValues(0., 0.))
        value = None
        if measured and measured[0]:
            _, length, radians = measured
            value, angle = length / MM, degrees(radians)
    else:
        value = _safe(lambda: ex._dim_value(display, dim)[0])
    row: dict[str, Any] = {"kind": kind, "value": round(value, 4) if value is not None else None, "unit": unit}
    if angle is not None:
        row["angle_deg"] = round(angle, 4)
    prefix = _safe(lambda: display.GetText(ex._k("swDimensionTextPrefix", 1)), "") or ""
    suffix = _safe(lambda: display.GetText(ex._k("swDimensionTextSuffix", 2)), "") or ""
    if prefix or suffix:
        row["text"] = f"{prefix} {suffix}".strip()
    tol = _safe(lambda: dim.Tolerance) if kind != "chamfer" else None
    if tol is not None:
        tolerance_type = TOL_TYPES.get(_safe(lambda: int(tol.Type), 0), "other")
        if tolerance_type != "none":
            row["tol"] = tolerance_type
            upper = _safe(lambda: tol.GetMaxValue())
            lower = _safe(lambda: tol.GetMinValue())
            if isinstance(upper, (int, float)) and isinstance(lower, (int, float)):
                if tolerance_type == "symmetric" and lower == 0:
                    lower = -upper
                if unit == "deg":
                    upper, lower = degrees(upper), degrees(lower)
                else:
                    upper, lower = upper / MM, lower / MM
                row["upper"], row["lower"] = round(upper, 4), round(lower, 4)
            hole = _safe(lambda: tol.GetHoleFitValue(), "") or ""
            shaft = _safe(lambda: tol.GetShaftFitValue(), "") or ""
            if hole or shaft:
                row["fit"] = "/".join(x for x in (hole, shaft) if x)
    return row
