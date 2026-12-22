"""Translate and verify native breaks in an axial shaft view."""
from __future__ import annotations

from math import isclose, isfinite
from xml.etree import ElementTree as ET

from ...detailing import BREAK_GAP, shaft_dia_z
from ...errors import NATIVE_ERROR, CadError


def add_shaft_breaks(entry, view, model):
    entry.set("axial_bounds", f"{model.bbox.zmin} {model.bbox.zmax}")
    for start, end in view.breaks:
        ET.SubElement(entry, "break", start=str(start), end=str(end), gap=str(BREAK_GAP))


def shaft_break_witnesses(dim, view, model, points):
    """Geometry is selected before NX folds the drawing, using the full-length projection."""
    midpoint = (model.bbox.zmin + model.bbox.zmax) / 2
    if dim.kind == "diameter":
        axial = (shaft_dia_z(model, int(dim.ref[4:].split("_")[0]), view.scale),) * 2
    else:
        axial = dim.at
    return [(view.origin_on_sheet[0] + (z - midpoint) * view.scale, point[1]) for z, point in zip(axial, points)]


def read_shaft_breaks(result):
    views = []
    try:
        for entry in result.findall("broken_view"):
            breaks = [{"axial_bounds_mm": [float(cut.attrib["start"]), float(cut.attrib["end"])],
                       "gap_mm": float(cut.attrib["gap"]), "visible": cut.get("visible") == "true"}
                      for cut in entry.findall("break")]
            views.append({"view": entry.attrib["view"], "piece_count": int(entry.attrib["pieces"]),
                          "scale": float(entry.attrib["scale"]), "sheet_width_mm": float(entry.attrib["sheet_width"]),
                          "sheet_bounds_x_mm": [float(entry.attrib["left"]), float(entry.attrib["right"])],
                          "center_y_mm": float(entry.attrib["center_y"]),
                          "breaks": sorted(breaks, key=lambda cut: cut["axial_bounds_mm"]),
                          "valid": entry.get("valid") == "true"})
    except (KeyError, ValueError) as exc:
        raise CadError(NATIVE_ERROR, f"NX returned invalid broken-view geometry: {exc}") from exc
    return views


def shaft_breaks_match(result, views, steps):
    try:
        planned = [tuple(map(float, value.split(","))) for value in result.get("shaft_breaks", "").split()]
    except ValueError:
        return False
    if any(len(cut) != 2 or not all(map(isfinite, cut)) for cut in planned):
        return False
    if not planned:
        return not views
    if len(views) != 1:
        return False
    view = views[0]
    cuts = view["breaks"]
    left, right = view["sheet_bounds_x_mm"]
    scale = view["scale"]
    if (not view["valid"] or view["view"] != "front" or view["piece_count"] != len(planned) + 1 or len(cuts) != len(planned)
            or not all(isfinite(value) for value in (left, right, scale, view["sheet_width_mm"], view["center_y_mm"])) or scale <= 0
            or not 0 <= left < right <= view["sheet_width_mm"]):
        return False
    removed = 0.0
    last = steps[0]["axial_bounds_mm"][0]
    for cut, (want_start, want_end) in zip(cuts, sorted(planned)):
        start, end = cut["axial_bounds_mm"]
        if (not cut["visible"] or not last < start < end or not isclose(start, want_start, abs_tol=0.002)
                or not isclose(end, want_end, abs_tol=0.002) or not isclose(cut["gap_mm"], BREAK_GAP, abs_tol=0.15)
                or not any(z0 + 0.002 < start < end < z1 - 0.002 for z0, z1 in (step["axial_bounds_mm"] for step in steps))):
            return False
        last = end
        removed += end - start
    full = steps[-1]["axial_bounds_mm"][1] - steps[0]["axial_bounds_mm"][0]
    return isclose(right - left, (full - removed) * scale + len(cuts) * BREAK_GAP, rel_tol=0, abs_tol=0.25)


def check_broken_view(view, entry):
    left, right = view["sheet_bounds_x_mm"]
    center_x, center_y = (float(value) for value in entry.attrib["origin"].split())
    cuts = [[float(cut.attrib[key]) for key in ("start", "end")] for cut in entry.findall("break")]
    if (not isclose((left + right) / 2, center_x, rel_tol=0, abs_tol=0.15)
            or not isclose(view["center_y_mm"], center_y, rel_tol=0, abs_tol=0.15)
            or not isclose(view["scale"], float(entry.attrib["scale"]), rel_tol=0, abs_tol=0.0001)
            or len(cuts) != len(view["breaks"])
            or any(not isclose(a, b, rel_tol=0, abs_tol=0.002) for want, actual in zip(cuts, view["breaks"])
                   for a, b in zip(want, actual["axial_bounds_mm"]))):
        raise CadError(NATIVE_ERROR, "NX broken shaft view differs from the planned cuts, scale or center")
