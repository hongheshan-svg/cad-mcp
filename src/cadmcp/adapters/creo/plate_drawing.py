"""Bind Creo hole location dimensions to native plate geometry."""
from __future__ import annotations

import json
import math
import re

from ...detailing import VIEW_AXES
from .plate import coordinate_name
from .revision import set_text

PREFIX = "CADMCP_PLATE_ORD_"
PITCH_PREFIX = "CADMCP_PLATE_PITCH_"
PITCH_SYMBOL = "CADMCP_PITCH_"
TOL = 0.02  # mm, including sheet pick and drafting precision


def _lower(bounds, axis):
    index = {"x": 0, "y": 2}[axis[-1]]
    return -bounds[index + 1] if axis.startswith("-") else bounds[index]


def plan_ordinates(plan, groups, box):
    result = {}
    bounds = [box.xmin, box.xmax, box.ymin, box.ymax]
    for dim in plan.dims:
        extra = dim.extra or {}
        if dim.kind != "ordinate" or dim.view not in {"top", "bottom"} or dim.at is None or not extra.get("ordinate_arc"):
            continue
        axes = VIEW_AXES[dim.view]
        sign = [-1 if axis.startswith("-") else 1 for axis in axes]
        centers = [(parameter, index, (point[0] * sign[0], point[1] * sign[1]))
                   for parameter, points in groups.values() for index, point in enumerate(points, 1)]
        if not any(math.dist(center, dim.at) <= TOL for _, _, center in centers):
            continue
        index = int(extra["orient"] == "v")
        axis = axes[index]
        if abs(dim.at[index] - dim.value - _lower(bounds, axis)) > TOL:
            continue  # Only bind dimensions measured from a stock edge.
        members = [coordinate_name(parameter, hole, index) for parameter, hole, center in centers
                   if abs(center[index] - dim.at[index]) <= TOL]
        result[dim.ref] = {"axis": axis, "members": members, "value": dim.value}
    return result


def record_ordinate(creo, drawing, native_id, association, view):
    for index, name in enumerate(association["members"], 1):
        set_text(creo, drawing, f"{PREFIX}{native_id}_{index}",
                 json.dumps([association["axis"], name, view], separators=(",", ":")))


def ordinate_metadata(parameters):
    bindings = {}
    for name, value in parameters.items():
        if not name.startswith(PREFIX):
            continue
        key = re.fullmatch(r"([0-9]+)_([1-9][0-9]*)", name.removeprefix(PREFIX))
        axis, control, view = json.loads(value)
        if not key or axis not in {"x", "-x", "y", "-y"} or not isinstance(control, str) or not isinstance(view, str):
            raise ValueError(f"Invalid Creo plate drawing ordinate metadata {name}")
        bindings.setdefault(int(key[1]), {})[int(key[2])] = (axis, control, view)
    return {native_id: [members[index] for index in sorted(members)] for native_id, members in bindings.items()}


def check_ordinate(dimensions, native_id, view, expected):
    matches = [d for d in dimensions if d.get("id") == native_id and str(d.get("view", "")).casefold() == view.casefold()
               and d.get("kind") == "ordinate" and d.get("associative") is True and d.get("nominal") is True]
    if len(matches) != 1 or not math.isclose(matches[0]["value_mm"], expected, abs_tol=TOL, rel_tol=0):
        raise ValueError(f"Creo ordinate {native_id} in {view} no longer locates its original holes at {expected:g} mm")


def verify_ordinates(annotations, bindings, plate):
    if not plate or not plate["plate_position_controls"]:
        raise ValueError("Creo drawing lost its measured plate hole controls")
    controls = plate["plate_position_controls"]
    dimensions = annotations["dimensions"]
    for native_id, entries in bindings.items():
        for axis, control, view in entries:
            value = controls[control]["value"]
            expected = (-value if axis.startswith("-") else value) - _lower(plate["bbox_bounds_mm"], axis)
            check_ordinate(dimensions, native_id, view, expected)


def reissue_ordinates(annotations, bindings, operations):
    """Choose existing native labels from their regenerated values and owned hole controls."""
    available = set(bindings)
    result = []
    for op in operations:
        planned = op.args["expected_ordinate"]
        view = op.args["view"].casefold()
        members = set(planned["members"])
        same_baseline = [native_id for native_id, entries in bindings.items()
                         if all(axis == planned["axis"] and name.casefold() == view for axis, _, name in entries)]
        if not same_baseline:
            raise ValueError(f"Creo plate drawing has no original ordinate baseline for {op.ref}")
        choices = []
        for native_id in same_baseline:
            if native_id not in available or not members.intersection(control for _, control, _ in bindings[native_id]):
                continue
            try:
                check_ordinate(annotations["dimensions"], native_id, view, planned["value"])
            except ValueError:
                continue
            choices.append(native_id)
        if choices:
            kept = min(choices, key=lambda native_id: (members != {control for _, control, _ in bindings[native_id]}, native_id))
            available.remove(kept)
            result.append((op, kept, None))
        else:
            result.append((op, None, min(same_baseline)))
    return result, available


def _row_geometry(points, axis):
    along = "xy".index(axis[-1])
    sign = -1 if axis.startswith("-") else 1
    ordered = sorted(points, key=lambda point: sign * point[along])
    gaps = [round(sign * (b[along] - a[along]), 3) for a, b in zip(ordered, ordered[1:])]
    if (len(ordered) < 3 or not gaps or gaps[0] <= 0 or max(gaps) - min(gaps) > .002
            or max(point[1 - along] for point in ordered) - min(point[1 - along] for point in ordered) > .003):
        raise ValueError("Creo hole pitch no longer describes a straight, evenly spaced row")
    return {"value": abs(ordered[-1][along] - ordered[0][along]), "ends": [ordered[0], ordered[-1]],
            "prefix": f"{len(gaps)}×{gaps[0]:g}(=", "suffix": ")"}


def plan_pitches(plan, groups):
    symbols = {group: f"{PITCH_SYMBOL}{i}" for i, group in enumerate(groups, 1)}
    result = {}
    for dim in plan.dims:
        group = dim.ref.removesuffix(".pitch")
        if not (dim.extra or {}).get("pitch") or group not in groups or dim.view not in {"top", "bottom"}:
            continue
        parameter, points = groups[group]
        geometry = _row_geometry(points, dim.axis)
        result[dim.ref] = {**geometry, "parameter": parameter, "axis": dim.axis, "symbol": symbols[group]}
    return result


def pitch_binding(association, view):
    return association["parameter"], association["axis"], view


def record_pitch(creo, drawing, native_id, association, view):
    set_text(creo, drawing, f"{PITCH_PREFIX}{native_id}", json.dumps(pitch_binding(association, view), separators=(",", ":")))


def pitch_metadata(parameters):
    result = {}
    for key, value in parameters.items():
        if not key.startswith(PITCH_PREFIX):
            continue
        suffix = key.removeprefix(PITCH_PREFIX)
        row = json.loads(value)
        if (not re.fullmatch(r"0|[1-9][0-9]*", suffix) or not isinstance(row, list) or len(row) != 3
                or not all(isinstance(v, str) for v in row) or not row[0].startswith("CADMCP_DIA_")
                or row[1] not in {"x", "-x", "y", "-y"} or row[2].upper() not in {"V_TOP", "V_BOTTOM"}):
            raise ValueError(f"Invalid Creo plate pitch metadata {key}")
        result[int(suffix)] = tuple(row)
    if len({binding[0] for binding in result.values()}) != len(result):
        raise ValueError("Creo drawing has duplicate managed hole pitches")
    return result


def check_pitch(dimensions, native_id, view, expected):
    matches = [d for d in dimensions if d.get("id") == native_id and d.get("drawing_owned") is True
               and d.get("kind") == "linear" and d.get("view", "").casefold() == view.casefold()
               and d.get("name", "").upper().startswith(PITCH_SYMBOL)]
    if len(matches) == 1:
        dim = matches[0]
        ends = dim.get("pitch_ends_mm", ())
        if (len(ends) == 2 and all(len(point) == 2 for point in ends)
                and any(all(math.dist(actual, target) <= TOL for actual, target in zip(order, expected["ends"], strict=True))
                        for order in (ends, ends[::-1]))
                and dim["associative"] is True and dim["nominal"] is True
                and math.isclose(dim["value_mm"], expected["value"], abs_tol=TOL, rel_tol=0)
                and (dim.get("prefix"), dim.get("suffix")) == (expected["prefix"], expected["suffix"])):
            return dim
    raise ValueError(f"Creo pitch {native_id} in {view} does not match its measured first and last holes or displayed spacing")


def verify_pitches(annotations, bindings, plate):
    dimensions = annotations.get("dimensions", ())
    marked = [d["id"] for d in dimensions if d.get("name", "").upper().startswith(PITCH_SYMBOL)]
    if len(marked) != len(bindings) or set(marked) != bindings.keys():
        raise ValueError("Creo drawing lost a managed native hole pitch or its metadata")
    verified = []
    if bindings and not plate:
        raise ValueError("Creo pitch requires a measured native plate")
    groups = {parameter: group for group, parameter in (plate or {}).get("plate_diameter_parameters", {}).items()}
    for native_id, (parameter, axis, view) in bindings.items():
        group = groups.get(parameter)
        points = [hole["center_mm"] for hole in plate["holes"] if hole["name"] == group]
        row = check_pitch(dimensions, native_id, view, _row_geometry(points, axis))
        verified.append({"group": group, "axis": axis, **row})
    return verified
