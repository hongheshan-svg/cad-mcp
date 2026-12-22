"""Translate the shared shaft drawing layout to linked native Draft objects."""
from __future__ import annotations

import math
import re
from dataclasses import replace

from ...detailing import ViewPlan, continuous_shaft_axis_layout, dim_text_pos
from ...errors import CAPABILITY_UNSUPPORTED, NATIVE_ERROR, CadError
from ...standards import fit_text
from .adapter import MM, _items
from .drawing import (DESIGNED_PART, DIMENSION_ATTACHED, ORIENTATIONS, PICK_TOLERANCE_MM, PROFILE_VALID,
                      TOLERANCE_MM, _axes_match, _graphics, _members, _mm, _place_view, _sheet_point, _tag, _tag_value)

SHAFT_AXES = ("z", "-y")
FEATURE_DIMENSION = re.compile(r"step(\d+)_(len|dia)\Z")
BORE = "bore0_dia"
AXIS = "shaft_axis"
NOMINAL_DISPLAY = 1  # igDimDisplayTypeNominal


def validate(plan):
    if (plan.model_kind != "part" or [v.type for v in plan.views] != ["front"] or plan.sections or plan.asm_section
            or plan.bom or plan.balloons or plan.axes or plan.hole_table
            or any(v.breaks or v.detail or v.local_sections for v in plan.views)
            or any(d.kind not in {"linear", "diameter"} or (d.ref not in {BORE, "overall_z"} and not FEATURE_DIMENSION.fullmatch(d.ref))
                   or not (d.extra or {}).get("sheet_pts") or dim_text_pos(d.extra) is None for d in plan.dims)):
        raise CadError(CAPABILITY_UNSUPPORTED, "Solid Edge shaft drawings need a single continuous longitudinal view and supported dimensions")


def _visible_shoulders(steps):
    return all(abs(a[1] - b[1]) > TOLERANCE_MM for a, b in zip(steps, steps[1:]))


def _projected_box(com, view, metrics):
    low, high = metrics["bbox_bounds_mm"][-2:]
    radius = metrics["bbox_mm"][1] / 2
    p, q = (_sheet_point(com, view, xyz) for xyz in ((0, radius, low), (0, -radius, high)))
    return p[0], p[1], q[0], q[1]


def _make_section(com, view, metrics):
    xmin, ymin, xmax, ymax = _projected_box(com, view, metrics)
    pad = max(10.0, 12.0 * view.ScaleFactor)
    points = [(xmin - pad, ymin - pad), (xmax + pad, ymin - pad), (xmax + pad, ymax + pad), (xmin - pad, ymax + pad)]
    section = view.BrokenOutSectionProfiles.Add(view)
    profile = section.Profile
    profile.BeginEdit()
    for a, b in zip(points, points[1:] + points[:1]):
        profile.Lines2d.AddBy2Points(*(v * MM for v in (*a, *b)))
    if profile.Validate() != PROFILE_VALID:
        raise CadError(NATIVE_ERROR, "Solid Edge did not validate the longitudinal section boundary")
    profile.EndEdit()
    section.Depth = metrics["bbox_mm"][0] * MM / 2
    section.DepthPlaneOffset = 0.0
    view.Update()


def _dimension_value(name, metrics):
    if name == "overall_z":
        return metrics["bbox_mm"][2]
    if name == BORE and metrics["shaft_bore_mm"] is not None:
        return metrics["shaft_bore_mm"]
    hit = FEATURE_DIMENSION.fullmatch(name)
    if hit and int(hit[1]) < len(metrics["shaft_steps"]):
        return metrics["shaft_steps"][int(hit[1])][int(hit[2] == "dia")]
    raise CadError(NATIVE_ERROR, f"Solid Edge shaft model no longer supplies drawing dimension {name}")


def _suffix(requirement, diameter):
    code = requirement["code"]
    if not requirement["show_deviations"]:
        return code
    text = fit_text(diameter, code).removeprefix(f"Φ{diameter:g}")
    if text == code:
        raise CadError(CAPABILITY_UNSUPPORTED, f"The shared GB/T table has no verified fit deviations for {diameter:g}{code}")
    return text


def _witness(points, edges, vertical, ref):
    picks = []
    for wanted in points:
        if vertical:
            x, y = wanted
            candidates = [(abs(a[1] - y), edge, (x, a[1])) for edge, a, b in edges
                          if abs(a[1] - b[1]) <= PICK_TOLERANCE_MM
                          and min(a[0], b[0]) - PICK_TOLERANCE_MM <= x <= max(a[0], b[0]) + PICK_TOLERANCE_MM]
            allowed = lambda pick: pick[0] <= PICK_TOLERANCE_MM
        else:
            candidates = [(abs(wanted[1] - p[1]), edge, p) for edge, a, b in edges for p in (a, b)
                          if abs(wanted[0] - p[0]) <= PICK_TOLERANCE_MM]
            allowed = lambda pick: True
        hit = min(candidates, key=lambda pick: pick[0], default=None)
        if hit is None or not allowed(hit):
            raise CadError(NATIVE_ERROR, f"Solid Edge found no projected shaft witness for {ref}")
        _, obj, p = hit
        picks.append((obj.Reference, p[0] * MM, p[1] * MM, 0.0, not vertical))
    return picks


def _axis_points(com, view, metrics):
    start, end = metrics["bbox_bounds_mm"][-2:]
    return [_sheet_point(com, view, (0, 0, z)) for z in (start - 3, end + 3)]


def make(adapter, sheet, link, plan, model):
    validate(plan)
    if any((model.geotols, model.datums, model.roughness)) or (plan.dims and not _visible_shoulders(model.shaft_steps)):
        raise CadError(CAPABILITY_UNSUPPORTED, "Solid Edge shaft dimensions need visible shoulders and supported annotations")
    layout = continuous_shaft_axis_layout(plan, model)
    if layout is None:
        raise CadError(CAPABILITY_UNSUPPORTED, "Solid Edge could not fit a continuous shaft centerline and its labels")
    label_y, shift = layout
    initial = plan.views[0]
    planned = replace(initial, origin_on_sheet=(initial.origin_on_sheet[0], initial.origin_on_sheet[1] - shift))
    x, y = planned.origin_on_sheet
    metrics = adapter._read(link.ModelDocument)
    if metrics.get("base_type") != "shaft" or bool(metrics["shaft_bore_mm"]) != bool(planned.full_section):
        raise CadError(NATIVE_ERROR, "Solid Edge shaft drawing master does not match its planned section")
    com = adapter.com
    view = sheet.DrawingViews.AddPartView(link, ORIENTATIONS["right"], planned.scale, x * MM, y * MM, DESIGNED_PART)
    midpoint = (0.0, 0.0, metrics["bbox_mm"][2] / 2)
    view.SetRotationAngle(-math.pi / 2)
    view.Update()
    if not _axes_match(com, view, "front", planned.scale, midpoint, SHAFT_AXES):
        view.SetRotationAngle(math.pi / 2)
        view.Update()
    _place_view(com, view, planned, midpoint, SHAFT_AXES)
    if planned.full_section:
        _make_section(com, view, metrics)
    edges, _ = _graphics(com, view, planned, True)
    dimensions, fits, references = {}, {}, []
    for dim in plan.dims:
        extra = dim.extra
        points = [(px, py - shift) for px, py in extra["sheet_pts"]]
        vertical = dim.kind == "diameter"
        first, second = _witness(points, edges, vertical, dim.ref)
        annotation = sheet.Dimensions.AddDistanceBetweenObjects(*first, *second)
        annotation.MeasurementAxisDirection = vertical
        annotation.DisplayType = NOMINAL_DISPLAY
        tx, ty = dim_text_pos(extra)
        ty = label_y.get(dim.ref, ty) - shift
        if vertical:
            annotation.TrackDistance = tx * MM - first[1]
            annotation.SetTextOffsets(0.0, ty * MM - (first[2] + second[2]) / 2)
            annotation.PrefixString = "Φ"
        else:
            annotation.TrackDistance = ty * MM - first[2]
            annotation.SetTextOffsets(tx * MM - (first[1] + second[1]) / 2, 0.0)
        if extra.get("reference"):
            annotation.PrefixString, annotation.SuffixString = "(", ")"
            references.append(dim.ref)
        elif extra.get("fit"):
            fits[dim.ref] = extra["fit"]
            annotation.SuffixString = _suffix(extra["fit"], dim.value)
        _tag(annotation, dim.ref)
        dimensions[dim.ref] = [dim.kind, dim.view, dim.value, 2]
    start, end = _axis_points(com, view, metrics)
    center = sheet.CenterLines.Add(start[0] * MM, start[1] * MM, 0.0, end[0] * MM, end[1] * MM, 0.0)
    _tag(center, AXIS)
    return dimensions, {"scale": planned.scale, "section": bool(planned.full_section), "fits": fits, "references": references}


def _axis_object(sheet):
    found = [line for line in _items(sheet.CenterLines) if _tag_value(line) == AXIS]
    if len(found) != 1:
        raise CadError(NATIVE_ERROR, "Solid Edge drawing lost its shaft centerline")
    return found[0]


def _read_section(com, view, metrics, expected):
    profiles = view.BrokenOutSectionProfiles
    if not expected:
        if profiles.Count or view.IsCut:
            raise CadError(NATIVE_ERROR, "Solid Edge found an unexpected shaft section")
        return None
    if profiles.Count != 1 or not view.IsCut or not view.IsBrokenOutSectionTarget:
        raise CadError(NATIVE_ERROR, "Solid Edge drawing lost its native longitudinal section")
    native = profiles.Item(1)
    if native.TargetView is None or native.TargetView.Key != view.Key or not math.isclose(native.DepthPlaneOffset, 0, abs_tol=MM * TOLERANCE_MM):
        raise CadError(NATIVE_ERROR, "Solid Edge longitudinal section no longer passes through the shaft axis")
    lines = list(_items(native.Profile.Lines2d))
    points = [[_mm(com.values(line, method, sizes=(0, 0))) for method in ("GetStartPoint", "GetEndPoint")] for line in lines]
    if len(points) != 4 or any(not all(math.isfinite(n) for p in pair for n in p)
                              or sum(abs(a - b) <= TOLERANCE_MM for a, b in zip(*pair)) != 1 for pair in points):
        raise CadError(NATIVE_ERROR, "Solid Edge longitudinal section lost its rectangular boundary")
    x, y = zip(*(p for pair in points for p in pair))
    corners = [(min(x), min(y)), (max(x), min(y)), (max(x), max(y)), (min(x), max(y))]
    for p, q in zip(corners, corners[1:] + corners[:1]):
        if not any(math.dist(a, p) <= TOLERANCE_MM and math.dist(b, q) <= TOLERANCE_MM
                   for pair in points for a, b in (pair, pair[::-1])):
            raise CadError(NATIVE_ERROR, "Solid Edge longitudinal section lost its closed boundary")
    xmin, ymin, xmax, ymax = _projected_box(com, view, metrics)
    if not (min(x) < xmin and max(x) > xmax and min(y) < ymin and max(y) > ymax):
        raise CadError(NATIVE_ERROR, "Solid Edge section boundary no longer covers the complete shaft")
    hatches = sum(member.DVBoundaries2d.Count for member in _members(view.ModelMembers))
    if hatches < 2:
        raise CadError(NATIVE_ERROR, "Solid Edge longitudinal section lost its native hatch boundaries")
    planned = ViewPlan("front", view.ScaleFactor, (xmax - xmin, ymax - ymin), ((xmin + xmax) / 2, (ymin + ymax) / 2))
    edges, _ = _graphics(com, view, planned, True)
    for sign in (-1, 1):
        depth = sign * metrics["shaft_bore_mm"] / 2
        _, height = _sheet_point(com, view, (0, depth, 0))
        spans = sorted(sorted((a[0], b[0])) for _, a, b in edges
                       if all(abs(pt[1] - height) <= TOLERANCE_MM for pt in (a, b)))
        reached = xmin
        for a, b in spans:
            if a <= reached + TOLERANCE_MM:
                reached = max(reached, b)
        if reached < xmax - TOLERANCE_MM:
            raise CadError(NATIVE_ERROR, "Solid Edge longitudinal section lost a full-length projected bore wall")
    return {"view": "front", "axis_offset_mm": native.DepthPlaneOffset / MM, "hatch_boundaries": hatches, "associative": True}


def inspect(adapter, sheet, view, metrics, recipe):
    com = adapter.com
    shaft = recipe["shaft"]
    dimensions = recipe["dimensions"]
    if metrics.get("base_type") != "shaft" or bool(metrics["shaft_bore_mm"]) != shaft["section"]:
        raise CadError(NATIVE_ERROR, "Solid Edge drawing master lost its shaft geometry or bore")
    if not _axes_match(com, view, "front", shaft["scale"], (0, 0, 0), SHAFT_AXES) or (dimensions and not _visible_shoulders(metrics["shaft_steps"])):
        raise CadError(NATIVE_ERROR, "Solid Edge shaft view axes or dimensioned shoulders changed")
    section = _read_section(com, view, metrics, shaft["section"])
    center = _axis_object(sheet)
    actual = [_mm(com.values(center, method, sizes=(0, 0, 0))) for method in ("GetStartPoint", "GetEndPoint")]
    if any(not all(math.isfinite(v) for v in a) or math.dist(a, (*b, 0)) > TOLERANCE_MM
           for a, b in zip(actual, _axis_points(com, view, metrics))):
        raise CadError(NATIVE_ERROR, "Solid Edge shaft centerline is displaced or no longer spans the model")
    rows = []
    for annotation in _items(sheet.Dimensions):
        ref = _tag_value(annotation)
        if ref not in dimensions:
            raise CadError(NATIVE_ERROR, f"Solid Edge shaft drawing lost dimension identity {ref!r}")
        kind, _, _, _ = dimensions[ref]
        nominal = _dimension_value(ref, metrics)
        actual = float(annotation.Value) / MM
        prefix, suffix = ("Φ" if kind == "diameter" else ""), ""
        if ref in shaft["references"]:
            prefix, suffix = "(", ")"
        elif ref in shaft["fits"]:
            suffix = _suffix(shaft["fits"][ref], nominal)
        if (annotation.StatusOfDimension not in DIMENSION_ATTACHED or com.related_count(annotation) != 2
                or (annotation.OverrideString or "").strip() or annotation.DisplayType != NOMINAL_DISPLAY
                or bool(annotation.MeasurementAxisDirection) != (kind == "diameter")
                or not math.isclose(actual, nominal, rel_tol=0, abs_tol=TOLERANCE_MM)
                or ((annotation.PrefixString or "").strip(), (annotation.SuffixString or "").strip()) != (prefix, suffix)):
            raise CadError(NATIVE_ERROR, f"Solid Edge shaft dimension {ref} is detached, overridden or differs from the model or fit")
        rows.append({"name": ref, "kind": kind, "view": "front", "value_mm": actual, "associative": True, "nominal": True,
                     "prefix": prefix, "suffix": suffix})
    if sorted(row["name"] for row in rows) != sorted(dimensions):
        raise CadError(NATIVE_ERROR, "Solid Edge drawing lost planned shaft dimensions")
    return rows, section


def refresh(adapter, sheet, model, recipe):
    metrics = adapter._read(model)
    view = next(v for v in _items(sheet.DrawingViews) if _tag_value(v) == "front")
    center = _axis_object(sheet)
    start, end = _axis_points(adapter.com, view, metrics)
    center.SetStartPoint(start[0] * MM, start[1] * MM, 0.0)
    center.SetEndPoint(end[0] * MM, end[1] * MM, 0.0)
    for annotation in _items(sheet.Dimensions):
        ref = _tag_value(annotation)
        if ref in recipe["shaft"]["fits"]:
            annotation.SuffixString = _suffix(recipe["shaft"]["fits"][ref], _dimension_value(ref, metrics))
