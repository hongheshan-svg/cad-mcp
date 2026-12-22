"""Read plate dimensions generated from CATIA Part Design and Sketcher controls."""
from __future__ import annotations

import json
import math
import re

from ...detailing import VIEW_AXES, equally_spaced_on_circle, parse_through_hole_callout
from ...errors import NATIVE_ERROR, CadError
from .holes import HOLE_PREFIX

STOCK_CONTROLS = {"x": ("CADMCP_StockLengthX", 0), "y": ("CADMCP_StockLengthY", 1)}
STOCK_DATUM = "CADMCP_StockDatum"
STOCK_FIX = "CADMCP_FixStockDatum"
STOCK_SIDES = tuple((f"CADMCP_AlignStockEdge{i + 1}", kind) for i, kind in enumerate((10, 13, 10, 13)))
SKETCH_FIX = 0  # catCstTypeReference
SKETCH_LENGTH = 5  # catCstTypeLength
DRIVING = 0  # catCstModeDrivingDimension
LINEAR_DRAWING_TYPES = {0, 1, 2}  # catDimDistance, catDimDistanceOffset, catDimLength
DIAMETER_DRAWING_TYPES = {9, 10, 11, 12}  # catDimDiameter and its tangent, cylinder and edge variants
AXIAL_VIEWS = {"top", "bottom"}
GENERATED_DIMENSION_STATUS = {0, 7, 8, 11}  # on generated geometry, 3D driven/drivable, or 3D feature
NO_FAKE_VALUE = 0
DIM_NAME = "CADMCP_Overall_"
DIM_MANIFEST = "CADMCP_AssociativeDimensions"
HOLE_DIM_NAME = "CADMCP_ThroughHole_"
POSITION_DIM_NAME = "CADMCP_HolePosition_"
HOLE_DIM_MANIFEST = "CADMCP_ThroughHoleDimensions"


def _prefix(count):
    return (f"{count}×" if count > 1 else "") + "<DIAMETER>"


def _items(collection):
    return (collection.Item(i) for i in range(1, collection.Count + 1))


def _equal(a, b):
    return math.isclose(a, b, rel_tol=0, abs_tol=.005)


def add_stock_constraints(part, sketch, edges, datum, bounds):
    fixed = sketch.Constraints.AddMonoEltCst(SKETCH_FIX, part.CreateReferenceFromObject(datum))
    fixed.Name = STOCK_FIX
    for (name, kind), edge in zip(STOCK_SIDES, edges, strict=True):
        control = sketch.Constraints.AddMonoEltCst(kind, part.CreateReferenceFromObject(edge))
        control.Name = name
    for name, edge in STOCK_CONTROLS.values():
        reference = part.CreateReferenceFromObject(edges[edge])
        constraint = sketch.Constraints.AddMonoEltCst(SKETCH_LENGTH, reference)
        constraint.Name = name
        constraint.Mode = DRIVING
        lo, hi = bounds[2 * edge:2 * edge + 2]
        constraint.Dimension.Value = hi - lo


def stock_constraint(pad, axis):
    return pad.Sketch.Constraints.Item(STOCK_CONTROLS[axis][0])


def _controls_geometry(part, control, kind, element):
    expected = part.CreateReferenceFromObject(element)
    return (int(control.Type) == kind and int(control.Status) == 0 and not control.IsInactive()
            and control.GetConstraintElement(1).DisplayName == expected.DisplayName)


def model_lengths(read_array, part, pad, measured, edge_prefix):
    """Only import from a single managed rectangular Pad and its stock lengths."""
    if part.Bodies.Count != 1:
        return {}, False
    sketch = pad.Sketch
    constraints = {str(c.Name): c for c in _items(sketch.Constraints)}
    if len(constraints) != sketch.Constraints.Count:
        raise CadError(NATIVE_ERROR, "CATIA sketch contains duplicate dimension control names")
    lengths = {name for name, _ in STOCK_CONTROLS.values()}
    frame = {STOCK_FIX, *(name for name, _ in STOCK_SIDES)}
    anchored = bool(constraints.keys() & frame)
    if anchored:
        if constraints.keys() != lengths | frame:
            raise CadError(NATIVE_ERROR, "CATIA stock datum or profile constraints are incomplete")
        edges = [sketch.GeometricElements.Item(f"{edge_prefix}{i}") for i in range(1, 5)]
        datum = edges[0].StartPoint
        if (str(datum.Name) != STOCK_DATUM or not _controls_geometry(part, constraints[STOCK_FIX], SKETCH_FIX, datum)
                or math.dist(read_array("LineEnds", edges[0])[:2], measured["bounds_mm"][0:3:2]) > .005
                or any(not _controls_geometry(part, constraints[name], kind, edge)
                       for (name, kind), edge in zip(STOCK_SIDES, edges, strict=True))):
            raise CadError(NATIVE_ERROR, "CATIA profile no longer preserves the fixed stock datum and rectangular edges")
    elif not constraints.keys() <= lengths:
        return {}, False
    widths = measured["bbox_mm"]
    found = {"overall_z": widths[2]}  # The native Pad's first limit.
    for axis, (name, index) in STOCK_CONTROLS.items():
        if name not in constraints:
            continue  # CATParts authored before stock constraints are supported.
        control = constraints[name]
        edge = sketch.GeometricElements.Item(f"{edge_prefix}{index + 1}")
        if (not _controls_geometry(part, control, SKETCH_LENGTH, edge)
                or not _equal(float(control.Dimension.Value), widths[index])):
            raise CadError(NATIVE_ERROR, f"CATIA stock constraint {name} does not measure its native rectangle edge")
        found[f"overall_{axis}"] = widths[index]
    return found, anchored


def _read(dim):
    value = dim.GetValue()
    return value, (int(dim.DimStatus) in GENERATED_DIMENSION_STATUS and int(value.FakeDimType) == NO_FAKE_VALUE)


def compile_hole_dimensions(plan, model, features):
    """Resolve each callout to the native, same-diameter Hole features it describes."""
    planned = {dim.ref: dim for dim in plan.dims if dim.kind == "callout" and dim.view in AXIAL_VIEWS}
    result, index = {}, 1
    for group in model.holes:
        count = len(group.instances)
        names = [f"{HOLE_PREFIX}{number:04d}" for number in range(index, index + count)]
        index += count
        dim = planned.get(group.name)
        if dim is None or group.name in {"overall_x", "overall_y", "overall_z"} or not group.plain_through_hole:
            continue
        callout = parse_through_hole_callout(dim.text, 1.)
        if callout is None or not _equal(callout[0], group.drill) or callout[1:] != (count, bool(group.circular)):
            continue
        same_size = {name for name, row in features.items() if _equal(row["diameter_mm"], group.drill)}
        if same_size != set(names):
            continue  # Different callout groups with the same diameter cannot be distinguished by value.
        if any(features[name]["face"] != group.face
               or math.dist(features[name]["center_mm"], inst.xyz[:2]) > .005
               for name, inst in zip(names, group.instances, strict=True)):
            continue
        result[group.name] = {"features": names, "diameter_mm": group.drill,
                              "suffix": " 通 均布" if group.circular else " 通"}
    return result


def compile_hole_positions(plan, features):
    result = {}
    for dim in plan.dims:
        if (dim.kind != "ordinate" or dim.view not in AXIAL_VIEWS or dim.axis not in ("x", "y")
                or dim.value is None or dim.value <= 0 or dim.at is None):
            continue
        x, y = dim.at
        model_point = (-x if dim.view == "bottom" else x, y)
        group = sorted(name for name, hole in features.items()
                       if dim.axis in hole.get("offsets_mm", {})
                       and math.isclose(hole["offsets_mm"][dim.axis], dim.value, rel_tol=0, abs_tol=.00051))
        if any(math.dist(model_point, features[name]["center_mm"]) <= .005 for name in group):
            result[dim.ref] = {"features": group, "axis": dim.axis, "view": dim.view, "value_mm": dim.value}
    return result


def position_axis(read_array, dim):
    if int(dim.NbExtLine) != 2:
        return None
    coords = read_array("DimExtensions", dim)
    if len(coords) != 12:
        return None
    axes = []
    for start in (0, 6):
        xs, ys = coords[start:start + 6:2], coords[start + 1:start + 6:2]
        dx, dy = max(xs) - min(xs), max(ys) - min(ys)
        if dx <= .001 and dy > .001:
            axes.append("x")
        elif dy <= .001 and dx > .001:
            axes.append("y")
    return axes[0] if len(axes) == 2 and axes[0] == axes[1] else None


def generate_dimensions(read_array, drawing, sheet, plan, targets, hole_dims, hole_positions, hole_features, view_prefix):
    wanted = {dim.ref for dim in plan.dims if dim.kind == "linear" and dim.ref in targets}
    if not (wanted or hole_dims or hole_positions):
        return {}
    offsets = [hole.get("offsets_mm", {}) for hole in hole_features.values()]
    sheet.GenerateDimensions()
    candidates, generated = {}, []
    for view in _items(sheet.Views):
        if not view.IsGenerative():
            continue
        name = view.Name.removeprefix(view_prefix)
        axes = {axis[-1] for axis in VIEW_AXES.get(name, ())}
        dimensions = view.Dimensions
        for i, dim in enumerate(_items(dimensions), start=1):
            value, linked = _read(dim)
            millimeters, kind = float(value.Value), int(dim.DimType)
            possible = []
            if linked and kind in LINEAR_DRAWING_TYPES:
                possible = [ref for ref, mm in targets.items() if ref[-1] in axes and _equal(millimeters, mm)]
                position_axes = {axis for offset in offsets for axis, mm in offset.items() if _equal(millimeters, mm)}
                if position_axes and name in AXIAL_VIEWS:
                    axis = position_axis(read_array, dim)
                    possible = [ref for ref in possible if ref[-1] == axis]
                    if axis in position_axes:
                        possible = [] if possible else [
                            ref for ref, info in hole_positions.items() if info["axis"] == axis
                            and info["view"] == name and _equal(millimeters, info["value_mm"])
                        ]
            elif linked and kind in DIAMETER_DRAWING_TYPES and name in AXIAL_VIEWS:
                possible = [ref for ref, info in hole_dims.items() if _equal(millimeters, info["diameter_mm"])]
            generated.append((dimensions, i, dim, name, possible))
            if len(possible) == 1:
                ref = possible[0]
                candidates[ref] = candidates.get(ref, 0) + 1

    managed, hole_manifest = {}, {}
    for collection, i, dim, view_name, possible in reversed(generated):
        ref = possible[0] if len(possible) == 1 else None
        if ref in wanted and candidates[ref] == 1:
            dim.Name = DIM_NAME + ref[-1]
            managed[ref] = {"name": dim.Name, "view": view_name}
        elif ref in hole_dims and ref not in managed and candidates[ref] == len(hole_dims[ref]["features"]):
            info = hole_dims[ref]
            name = HOLE_DIM_NAME + info["features"][0].removeprefix(HOLE_PREFIX)
            dim.Name = name
            dim.GetValue().SetPSText(1, _prefix(len(info["features"])), info["suffix"])
            hole_manifest[name] = {"ref": ref, "features": info["features"], "suffix": info["suffix"]}
            managed[ref] = {"name": name, "view": view_name, "hole_features": info["features"], "suffix": info["suffix"]}
        elif ref in hole_positions and ref not in managed and candidates[ref] == len(hole_positions[ref]["features"]):
            info = hole_positions[ref]
            index = info["features"][0].removeprefix(HOLE_PREFIX)
            name = f"{POSITION_DIM_NAME}{view_name}_{info['axis']}_{index}"
            dim.Name = name
            hole_manifest[name] = {"ref": ref, "features": info["features"], "axis": info["axis"], "view": view_name}
            managed[ref] = {"name": name, "view": view_name, "hole_features": info["features"], "axis": info["axis"]}
        else:
            collection.Remove(i)
    if overall := wanted.intersection(managed):
        drawing.Parameters.CreateString(DIM_MANIFEST, ",".join(sorted(overall)))
    if hole_manifest:
        drawing.Parameters.CreateString(HOLE_DIM_MANIFEST, json.dumps(hole_manifest, ensure_ascii=False, sort_keys=True))
    return managed


def read_hole_manifest(drawing):
    markers = _markers(drawing, HOLE_DIM_MANIFEST)
    if not markers:
        return {}
    error = "CATIA drawing has an invalid or duplicate hole dimension manifest"
    if len(markers) != 1:
        raise CadError(NATIVE_ERROR, error)
    try:
        result = json.loads(markers[0])
    except (TypeError, ValueError) as exc:
        raise CadError(NATIVE_ERROR, error) from exc
    if not isinstance(result, dict) or not result:
        raise CadError(NATIVE_ERROR, error)
    referenced = set()
    for name, binding in result.items():
        if (not isinstance(binding, dict) or not isinstance(binding.get("ref"), str) or not binding["ref"]
                or not isinstance(binding.get("features"), list)
                or not binding["features"] or not all(isinstance(item, str) and re.fullmatch(HOLE_PREFIX + r"[0-9]{4,}", item)
                                                      for item in binding["features"])):
            raise CadError(NATIVE_ERROR, error)
        features = set(binding["features"])
        index = binding["features"][0].removeprefix(HOLE_PREFIX)
        if len(features) != len(binding["features"]):
            raise CadError(NATIVE_ERROR, error)
        if "axis" in binding:
            view, axis = binding.get("view"), binding.get("axis")
            if (view not in ("top", "bottom") or axis not in ("x", "y") or (view, axis) == ("bottom", "x")
                    or name != f"{POSITION_DIM_NAME}{view}_{axis}_{index}"
                    or not binding["ref"].startswith(f"ord:{view}.{axis}=")):
                raise CadError(NATIVE_ERROR, error)
        else:
            if (referenced.intersection(features) or name != HOLE_DIM_NAME + index
                    or binding.get("suffix") not in (" 通", " 通 均布")):
                raise CadError(NATIVE_ERROR, error)
            referenced.update(features)
    return result


def read_managed_dimensions(read_array, read_dim_text, view_name, dimensions, hole_manifest):
    result = []
    names = {DIM_NAME + axis for axis in "xyz"}
    axes = {axis[-1] for axis in VIEW_AXES.get(view_name, ())}
    for dim in _items(dimensions):
        name = str(getattr(dim, "Name", ""))
        is_position = name.startswith(POSITION_DIM_NAME)
        is_hole = name.startswith(HOLE_DIM_NAME)
        if name not in names and not (is_hole or is_position):
            continue
        value, verified = _read(dim)
        millimeters, kind = float(value.Value), int(dim.DimType)
        if not verified or not math.isfinite(millimeters) or millimeters <= 0:
            raise CadError(NATIVE_ERROR, f"CATIA native dimension {name} lost its generated geometry or uses a fake value")
        row = {"name": name, "view": view_name, "value_mm": millimeters}
        if is_position:
            info = hole_manifest.get(name)
            if (not info or info.get("view") != view_name or kind not in LINEAR_DRAWING_TYPES
                    or position_axis(read_array, dim) != info["axis"]):
                raise CadError(NATIVE_ERROR, f"CATIA native hole position {name} lost its projected datum direction")
            row.update(ref=info["ref"], hole_features=info["features"], axis=info["axis"])
        elif is_hole:
            info = hole_manifest.get(name)
            if (not info or view_name not in AXIAL_VIEWS or kind not in DIAMETER_DRAWING_TYPES
                    or read_dim_text(value) != (_prefix(len(info["features"])), info["suffix"])):
                raise CadError(NATIVE_ERROR, f"CATIA native hole dimension {name} lost its diameter or through-hole text")
            row.update(ref=info["ref"], hole_features=info["features"], suffix=info["suffix"])
        elif kind in LINEAR_DRAWING_TYPES and name[-1] in axes:
            row["ref"] = f"overall_{name[-1]}"
        else:
            raise CadError(NATIVE_ERROR, f"CATIA native dimension {name} lost its projected axis")
        result.append(row)
    return result


def _markers(drawing, name):
    return [str(param.Value) for param in _items(drawing.Parameters) if str(param.Name).rsplit("\\", 1)[-1] == name]


def verify_manifest(drawing, values, hole_manifest):
    marks = _markers(drawing, DIM_MANIFEST)
    expected = marks[0].split(",") if len(marks) == 1 else []
    if (len(marks) > 1 or expected != sorted(row["ref"] for row in values if "hole_features" not in row)
            or set(hole_manifest) != {row["name"] for row in values if "hole_features" in row}
            or len({row["ref"] for row in values}) != len(values)):
        raise CadError(NATIVE_ERROR, "CATIA drawing lost a managed dimension or contains duplicate generated dimensions")


def verify_values(values, targets, holes):
    for row in values:
        ref = row["ref"]
        if "axis" in row:
            offsets = [holes.get(name, {}).get("offsets_mm", {}).get(row["axis"]) for name in row["hole_features"]]
            if any(value is None or not _equal(row["value_mm"], value) for value in offsets):
                raise CadError(NATIVE_ERROR, f"CATIA hole position {ref} does not agree with every native datum offset it labels")
        elif "hole_features" in row:
            actual = [holes[name] for name in row["hole_features"] if name in holes]
            if len(actual) != len(row["hole_features"]) or any(not _equal(row["value_mm"], hole["diameter_mm"]) for hole in actual):
                raise CadError(NATIVE_ERROR, f"CATIA through-hole dimension {ref} does not agree with every native hole it labels")
            if row["suffix"].endswith("均布") and not equally_spaced_on_circle([hole["center_mm"] for hole in actual], .005):
                raise CadError(NATIVE_ERROR, f"CATIA through-hole dimension {ref} labels a circle that is no longer equally spaced")
        elif ref not in targets or not _equal(row["value_mm"], targets[ref]):
            raise CadError(NATIVE_ERROR, f"CATIA generated dimension {ref} does not agree with the current native model")
