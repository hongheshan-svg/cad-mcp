"""Validate Creo's relation-driven round cuts against the actual plate solid."""
from __future__ import annotations

import json
import math
import re

from ...rules import rectangular_through_hole_conflict
from .edit import EQ_LINE, LENGTH_TO_MM, unit_factor

PREFIX = "CADMCP_PLATE_GROUP_"
POSITION_PREFIX = "CADMCP_PLATE_POS_"
METADATA_PREFIXES = (PREFIX, POSITION_PREFIX)
CONTROL_PREFIXES = ("CADMCP_HOLEX_", "CADMCP_HOLEY_")
TOL = 0.003  # mm


def plate_groups(part, parameters):
    if (part.base_type != "extrude" or not part.profile or part.profile.shape != "rect"
            or part.profile.data["corner_radius"] or any((part.bosses, part.pockets, part.finishes, part.gear, part.casting))
            or not part.holes or any(h.at is not None or h.name not in parameters for h in part.holes)):
        return {}
    return {hole.name: (parameters[hole.name], [h.xyz[:2] for h in hole.instances]) for hole in part.holes}


def group_parameters(groups):
    return {f"{PREFIX}{i}": json.dumps([group, parameter, len(points)], ensure_ascii=False, separators=(",", ":"))
            for i, (group, (parameter, points)) in enumerate(groups.items(), 1)}


def _groups(parameters):
    groups = {}
    for name, value in parameters.items():
        if not name.startswith(PREFIX):
            continue
        row = json.loads(value)
        if (not isinstance(row, list) or len(row) != 3 or not all(isinstance(v, str) and v for v in row[:2])
                or type(row[2]) is not int or row[2] < 1 or row[0] in groups):
            raise ValueError(f"Invalid Creo plate hole group metadata {name}")
        groups[row[0]] = (row[1], row[2])
    return groups


def _near(a, b):
    return math.isclose(a, b, abs_tol=TOL, rel_tol=0)


def coordinate_name(parameter, index, axis):
    return f"{CONTROL_PREFIXES[axis]}{parameter.removeprefix('CADMCP_DIA_')}_{index}"


def _locations(parameters, groups, required):
    positions = {}
    used = set()
    for attr, value in parameters.items():
        if not attr.startswith(POSITION_PREFIX):
            continue
        group, index, pair = json.loads(value)
        if (not isinstance(group, str) or group not in groups or type(index) is not int
                or not 1 <= index <= groups[group][1] or not isinstance(pair, list) or len(pair) != 2
                or any(not isinstance(s, str) or not re.fullmatch(r"[Dd][0-9]+", s) for s in pair)):
            raise ValueError(f"Invalid Creo plate position metadata {attr}")
        symbols = {s.upper() for s in pair}
        if (group, index) in positions or len(symbols) != 2 or used & symbols:
            raise ValueError(f"Creo reused a plate location dimension in {group}")
        used.update(symbols)
        positions[group, index] = pair
    if (required or positions) and len(positions) != sum(count for _, count in groups.values()):
        raise ValueError("Creo did not retain two independent dimensions for each plate hole")
    return positions


def _measure_group(cylinders, name, diameter, bounds, expected_count):
    holes = []
    span = bounds[4:]
    for face in cylinders:
        x, y, _ = map(float, face["origin_mm"])
        dx, dy, dz = map(float, face["axis"])
        low, high = map(float, face["span_mm"])
        actual, area = float(face["diameter_mm"]), float(face["area_mm2"])
        if (face["internal"] is not True or not all(math.isfinite(v) for v in (x, y, area))
                or not math.isclose(math.dist((dx, dy, abs(dz)), (0, 0, 1)), 0, abs_tol=1e-7)
                or area <= 0 or not _near(actual, diameter) or math.dist((low, high), span) > TOL
                or not all(math.isfinite(v) for v in (low, high))):
            raise ValueError(f"Creo plate cut {name} has a wall outside its controlled diameter or through span")
        hole = next((h for h in holes if math.dist(h["center_mm"], (x, y)) <= TOL), None)
        if hole is None:
            hole = {"name": name, "center_mm": [x, y], "depth_bounds_mm": [low, high],
                    "diameter_mm": actual, "area_mm2": 0.}
            holes.append(hole)
        hole["area_mm2"] += area
    expected_area = math.pi * diameter * (span[1] - span[0])
    if len(holes) != expected_count or any(not math.isclose(h.pop("area_mm2"), expected_area, abs_tol=0.035, rel_tol=0.0002)
                                           for h in holes):
        raise ValueError(f"Creo plate cut {name} did not retain {expected_count} full cylindrical walls")
    return sorted(holes, key=lambda h: h["center_mm"])


def _same_centers(actual, expected):
    remaining = [h["center_mm"] for h in actual]
    for center in expected:
        matches = [point for point in remaining if math.dist(point, center) <= TOL]
        if len(matches) != 1:
            return False
        remaining.remove(matches[0])
    return not remaining


def _target_center(hole, updates):
    controls = hole.get("coordinate_controls", {})
    return [updates.get(controls.get(axis), current) for axis, current in zip("xy", hole["center_mm"])]


def check_plate_edits(plate, updates):
    parameters = plate["plate_diameter_parameters"]
    candidates = []
    for h in plate["holes"]:
        parameter = parameters[h["name"]]
        diameter = updates.get(parameter, h["diameter_mm"])
        if not math.isfinite(diameter) or diameter <= 0:
            raise ValueError(f"Creo plate hole control {parameter} must be a positive diameter")
        center = _target_center(h, updates)
        if not all(math.isfinite(coordinate) for coordinate in center):
            raise ValueError(f"Creo plate hole {h['name']} requires finite coordinates")
        candidates.append((h["name"], center, diameter))
    if conflict := rectangular_through_hole_conflict(plate["bbox_bounds_mm"], candidates):
        raise ValueError(conflict)


def read_plate(creo, tk, file, *, design=None, box=None, volume_mm3=None, expect_values=None, before=None,
               preserve_centers=False):
    parameters = {entry["name"].upper(): entry["value"] for entry in creo.parameter_list(file_=file) or ()}
    groups = _groups(parameters)
    if design is not None and groups != {group: (diameter, len(points)) for group, (diameter, points) in design.items()}:
        raise ValueError("Creo did not retain the native plate hole group metadata")
    if not groups:
        if before is not None:
            raise ValueError("Creo edit removed the plate hole group metadata")
        return None
    if tk is None:
        raise ValueError("Creo TOOLKIT is required to verify this drilled plate")
    bindings = _locations(parameters, groups, required=design is not None)
    factor = unit_factor(creo.file_get_length_units(file_=file), LENGTH_TO_MM)
    if factor is None:
        raise ValueError(f"Unknown Creo model length unit for {file}")
    native = tk.call("model.plate_holes", name=file.removesuffix(".prt"), features=list(groups))["groups"]
    box = creo.geometry_bound_box(file_=file) if box is None else box
    # Creo (x, y, z) to IR (x, -z, y).
    bounds = [box["xmin"], box["xmax"], -box["zmax"], -box["zmin"], box["ymin"], box["ymax"]]
    bounds = [float(value) * factor for value in bounds]
    length, width, thickness = (high - low for low, high in zip(bounds[::2], bounds[1::2]))
    if not all(math.isfinite(v) and v > 0 for v in (length, width, thickness)):
        raise ValueError("Creo drilled plate has invalid extents")
    assignments = {}
    for line in creo.file_relations_get(file_=file) or ():
        if match := EQ_LINE.match(line):
            assignments.setdefault(match[1].upper(), []).append("".join(match[2].upper().split()))
    dimensions = {row["name"].upper(): float(row["value"]) * factor
                  for row in creo.dimension_list_detail(file_=file) or ()}
    holes, identities, controls = [], {}, {}
    for group, (parameter, count) in groups.items():
        diameter = float(parameters[parameter])
        if not math.isfinite(diameter) or diameter <= 0 or (parameter in (expect_values or {})
               and not _near(diameter, expect_values[parameter])):
            raise ValueError(f"Creo plate hole control {parameter} did not retain a valid requested value")
        data = native[group]
        if type(data["id"]) is not int or data["id"] <= 0 or data["id"] in identities.values():
            raise ValueError(f"Creo plate cut {group} has an invalid native feature ID")
        symbols = {symbol.upper() for symbol in data["dimensions"]}
        if len(symbols) != count or any(not _near(dimensions.get(symbol, math.inf), diameter)
                or len(assignments.get(symbol, ())) != 1
                or assignments[symbol][0].split("[", 1)[0] != parameter for symbol in symbols):
            raise ValueError(f"Creo plate cut {group} lost its native diameter relations")
        identities[group] = data["id"]
        measured = _measure_group(data["cylinders"], group, diameter, bounds, count)
        if design is not None and not _same_centers(measured, design[group][1]):
            raise ValueError(f"Creo plate cut {group} differs from the specified hole centers")
        if before is not None and preserve_centers and not _same_centers(
            measured, [_target_center(h, expect_values or {}) for h in before["holes"] if h["name"] == group]
        ):
            raise ValueError(f"Creo plate cut {group} did not retain the requested centers during the edit")
        if bindings:
            remaining = measured.copy()
            for index in range(1, count + 1):
                position_symbols = bindings[group, index]
                offsets = [dimensions.get(symbol.upper(), math.nan) for symbol in position_symbols]
                if (not all(math.isfinite(v) and v > 0 for v in offsets)
                        or any(symbol.upper() in assignments or symbol.upper() in symbols for symbol in position_symbols)):
                    raise ValueError(f"Creo plate cut {group} lost a driving location dimension")
                origin = (bounds[0], bounds[2])
                center = [datum + value for datum, value in zip(origin, offsets)]
                matches = [h for h in remaining if math.dist(h["center_mm"], center) <= TOL]
                if len(matches) != 1:
                    raise ValueError(f"Creo location dimensions for {group} hole {index} differ from the measured center")
                hole = matches[0]
                remaining.remove(hole)
                names = {}
                for axis, (symbol, datum, value) in enumerate(zip(position_symbols, origin, hole["center_mm"])):
                    key = coordinate_name(parameter, index, axis)
                    if key in controls or (key in (expect_values or {}) and not _near(value, expect_values[key])):
                        raise ValueError(f"Creo did not retain the requested position {key}")
                    names["xy"[axis]] = key
                    controls[key] = {"dimension": symbol, "origin_mm": datum, "value": value}
                hole["coordinate_controls"] = names
                hole["position_index"] = index
        holes.extend(measured)

    if before is not None and identities != before["plate_cut_ids"]:
        raise ValueError("Creo edit did not preserve the original plate cut features")
    if before is not None and {k: c["dimension"] for k, c in controls.items()} != {
        k: c["dimension"] for k, c in before["plate_position_controls"].items()
    }:
        raise ValueError("Creo edit did not preserve the original location dimensions")
    if conflict := rectangular_through_hole_conflict(bounds, [(h["name"], h["center_mm"], h["diameter_mm"]) for h in holes]):
        raise ValueError(conflict)
    if volume_mm3 is None:
        volume_mm3 = float(creo.file_massprops(file_=file)["volume"]) * factor**3
    expected = (length * width - math.pi / 4 * sum(h["diameter_mm"]**2 for h in holes)) * thickness
    if not math.isclose(volume_mm3, expected, abs_tol=0.2, rel_tol=0.000005):
        raise ValueError("Creo plate volume differs from its measured rectangular stock and through holes")
    return {"holes": holes, "plate_cut_ids": identities, "bbox_bounds_mm": bounds,
            "plate_position_controls": controls,
            "plate_diameter_parameters": {group: parameter for group, (parameter, _) in groups.items()}}


def position_variables(plate):
    return [{"name": name, "value": control["value"], "unit": "mm", "kind": "signed", "driven": False}
            for name, control in (plate or {}).get("plate_position_controls", {}).items()]
