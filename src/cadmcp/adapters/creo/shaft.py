"""Native Creo controls and physical readback for straight stepped shafts."""
from __future__ import annotations

import math
import re
from collections import Counter
from hashlib import sha256

from ...ir.resolve import MIN_SHAFT_BORE_WALL_MM, shaft_bore_wall
from .edit import EQ_LINE, LENGTH_TO_MM, unit_factor

MARKER = "CADMCP_SHAFT_CONTROLS"
BORE = "CADMCP_BORE_D1"
END_PLANE = "MP_End1"
SECTION = "CADMCP_SHAFT_LONG"
GEOMETRY_EPS = 1e-4  # mm
RELATION_EPS = 1e-5  # mm


def controlled_shaft(part):
    return (
        part.base_type == "shaft"
        and not any((part.shaft_chamfer, part.shoulder_fillets, part.shaft_features, part.flange_holes,
                     part.cross_holes, part.end_holes, part.center_holes, part.holes, part.pockets, part.bosses,
                     part.finishes, part.gear, part.casting))
        and len(part.shaft_bores) <= 1
        and all(b["through"] and not b["kw"] for b in part.shaft_bores)
    )


def step_feature(index):
    return "Base" if index == 1 else f"ShaftStep{index}"


def step_datum(index):
    return f"CADMCP_SHAFT_START_{index}"


def _controls(count, bore_feature):
    lengths = [(f"CADMCP_SHAFT_L{i}",) for i in range(1, count + 1)]
    links = []
    for i, length in enumerate(lengths, 1):
        links.extend(((step_feature(i), "length", length),
                      (step_feature(i), "diameter", (f"CADMCP_SHAFT_D{i}",))))
        if i > 1:
            links.append((step_datum(i), "length", tuple(x[0] for x in lengths[:i - 1])))
    links.append((END_PLANE, "length", tuple(x[0] for x in lengths)))
    if bore_feature is not None:
        links.append((bore_feature, "diameter", (BORE,)))
    return links


def _factor(creo, file):
    factor = unit_factor(creo.file_get_length_units(file_=file), LENGTH_TO_MM)
    if factor not in (1.0, 10.0, 1000.0, 25.4, 304.8):
        raise ValueError(f"unknown Creo shaft length unit for {file}")
    return factor


def _expression(parameters, factor):
    unit = {1.0: "mm", 10.0: "cm", 1000.0: "m", 25.4: "inch", 304.8: "foot"}[factor]
    rhs = " + ".join(f"{name}[{unit}]" for name in parameters)
    if len(parameters) > 1:
        rhs = f"({rhs})"
    return rhs if factor == 1 else f"{rhs} / {factor:g}"


def _rows(creo, file):
    return {row["name"].upper(): row for row in creo.parameter_list(file_=file) or ()}


def _near(a, b, tolerance=GEOMETRY_EPS):
    return math.isclose(a, b, rel_tol=0, abs_tol=tolerance)


def _normalize(formula):
    return "".join(formula.split()).upper()


def _fingerprint(relations):
    return sha256("\n".join(sorted(_normalize(line) for line in relations)).encode()).hexdigest()


def bind_shaft(creo, name, steps, bore, dimensions, diameters):
    file = f"{name.lower()}.prt"
    links = _controls(len(steps), bore["name"] if bore else None)
    values = {f"CADMCP_SHAFT_{kind}{i}": value for i, step in enumerate(steps, 1)
              for kind, value in zip("LD", step)}
    if bore:
        values[BORE] = bore["d"]
    reserved = {*values, MARKER}
    if reserved & _rows(creo, file).keys():
        raise ValueError("Creo shaft control names already exist in the start part or spec parameters")

    factor = _factor(creo, file)
    existing = list(creo.file_relations_get(file_=file) or ())
    assigned = {match[1].upper() for line in existing if (match := EQ_LINE.match(line))}
    additions = []
    symbols = set()
    for feature, kind, parameters in links:
        if kind == "diameter":
            reported = diameters.get(feature)
            symbol = reported[0] if isinstance(reported, list) and len(reported) == 1 else ""
        else:
            symbol = dimensions.get(feature, "")
        if not isinstance(symbol, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", symbol):
            raise ValueError(f"Creo did not identify the native {kind} of {feature}")
        normalized = symbol.upper()
        if normalized in symbols or normalized in assigned or normalized in reserved:
            raise ValueError(f"Creo shaft relation conflicts with the existing assignment of {symbol}")
        symbols.add(normalized)
        additions.append(f"{symbol} = {_expression(parameters, factor)}")
    if assigned & reserved:
        raise ValueError("Creo shaft controls conflict with the existing part relations")

    for key, value in values.items():
        creo.parameter_set(name=key, value=value, type_="DOUBLE", file_=file)
    marker = f"1:{len(steps)}:{int(bool(bore))}:{_fingerprint(additions)}"
    creo.parameter_set(name=MARKER, value=marker, type_="STRING", file_=file)
    creo.file_relations_set(file_=file, relations=[*existing, *additions])
    return {"parameters_mm": values, "relations": additions}


def _read_relations(creo, file, factor, values, links, fingerprint):
    expected = {}
    counts = Counter()
    for _, _, parameters in links:
        expression = _normalize(_expression(parameters, factor))
        expected[expression] = sum(values[p] for p in parameters)
        counts[expression] += 1
    found = Counter()
    native = {row["name"].upper(): row.get("value") for row in creo.dimension_list_detail(file_=file) or ()
              if row.get("name") and not row.get("dwg_dim")}
    assigned = set()
    drives = []
    relations = []
    for line in creo.file_relations_get(file_=file) or ():
        match = EQ_LINE.match(line)
        if not match:
            continue
        lhs, rhs = match[1].upper(), _normalize(match[2])
        if lhs in values or lhs == MARKER:
            raise ValueError(f"Creo shaft has conflicting relation assignments for {lhs}")
        if lhs in assigned and (rhs in expected or lhs in drives):
            raise ValueError(f"Creo shaft has conflicting relation assignments for {lhs}")
        assigned.add(lhs)
        if rhs in expected:
            value = native.get(lhs)
            if value is None or not _near(float(value) * factor, expected[rhs], RELATION_EPS):
                raise ValueError(f"Creo shaft driving dimension {lhs} does not match its control")
            found[rhs] += 1
            drives.append(lhs)
            relations.append(line)
    if found != counts or _fingerprint(relations) != fingerprint:
        raise ValueError("Creo shaft model has missing or changed native driving relations")
    return drives


def _merged_spans(spans):
    merged = []
    for diameter, start, end in sorted(spans, key=lambda row: (row[1], row[0], row[2])):
        if merged and _near(diameter, merged[-1][0]) and start <= merged[-1][2] + GEOMETRY_EPS:
            previous_diameter, previous_start, previous_end = merged[-1]
            merged[-1] = (previous_diameter, previous_start, max(end, previous_end))
        else:
            merged.append((diameter, start, end))
    return merged


def _measure(tk, file, steps, bore):
    solid = tk.call("model.shaft_geometry", name=file.removesuffix(".prt"))
    outer, inner = [], []
    for surface in solid["cylinders"]:
        axis = tuple(float(value) for value in surface["axis"])
        x, y, _ = map(float, surface["origin_mm"])
        low, high = map(float, surface["span_mm"])
        diameter = float(surface["diameter_mm"])
        if (len(axis) != 3 or not (_near(math.hypot(*axis[:2]), 0, 1e-7) and _near(abs(axis[2]), 1, 1e-7))
                or not _near(math.hypot(x, y), 0) or not math.isfinite(diameter)
                or not math.isfinite(low) or not math.isfinite(high) or high <= low or diameter <= 0
                or not isinstance(surface["internal"], bool)):
            raise ValueError("Creo shaft has a non-coaxial or invalid cylindrical face")
        (inner if surface["internal"] else outer).append((diameter, low, high))
    z = 0.0
    expected = []
    for length, diameter in steps:
        expected.append((diameter, z, z + length))
        z += length
    actual_outer, expected_outer = _merged_spans(outer), _merged_spans(expected)
    actual_inner = _merged_spans(inner)
    for actual, target in ((actual_outer, expected_outer), (actual_inner, [(bore, 0.0, z)] if bore else [])):
        if len(actual) != len(target) or any(not all(_near(a, b) for a, b in zip(left, right))
                                            for left, right in zip(actual, target)):
            raise ValueError("Creo shaft cylindrical face spans do not match the controlled profile or through bore")
    nx, ny, nz = map(float, solid["end_datum"]["normal"])
    _, _, end_z = map(float, solid["end_datum"]["origin_mm"])
    if not (_near(math.hypot(nx, ny), 0, 1e-7) and _near(abs(nz), 1, 1e-7) and _near(end_z, z)):
        raise ValueError("Creo shaft end datum does not follow the controlled total length")
    return {"outer_spans_mm": [list(row) for row in actual_outer],
            "bore_span_mm": list(actual_inner[0]) if actual_inner else None, "end_z_mm": end_z}


def read_shaft(creo, tk, file, *, volume_mm3=None):
    rows = _rows(creo, file)
    marker = rows.get(MARKER)
    if marker is None:
        if {"CADMCP_SHAFT_L1", "CADMCP_SHAFT_D1"} <= rows.keys():
            raise ValueError("Creo shaft model is missing its native control marker")
        return None
    match = re.fullmatch(r"1:([1-9][0-9]{0,8}):([01]):([0-9a-f]{64})", str(marker.get("value")))
    if not match or str(marker.get("type", "")).upper() != "STRING":
        raise ValueError("Creo shaft has an invalid native control marker")
    if tk is None:
        raise ValueError("Creo Toolkit is required to verify this shaft")
    count, has_bore = int(match[1]), bool(int(match[2]))
    if count * 2 >= len(rows):
        raise ValueError("Creo shaft model is missing its numeric controls")
    links = _controls(count, BORE if has_bore else None)
    values = {}
    for key in sorted({p for _, _, parameters in links for p in parameters}):
        row = rows.get(key, {})
        value = row.get("value")
        if (str(row.get("type", "")).upper() != "DOUBLE" or isinstance(value, bool)
                or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0):
            raise ValueError(f"Creo shaft requires a positive numeric control {key}")
        values[key] = float(value)
    steps = [(values[f"CADMCP_SHAFT_L{i}"], values[f"CADMCP_SHAFT_D{i}"]) for i in range(1, count + 1)]
    length = sum(l for l, _ in steps)
    bore = values.get(BORE)
    if bore and shaft_bore_wall(steps, 0.0, length, bore) < MIN_SHAFT_BORE_WALL_MM - 1e-8:
        raise ValueError(f"Creo shaft bore leaves less than {MIN_SHAFT_BORE_WALL_MM:g} mm radial wall")
    factor = _factor(creo, file)
    drives = _read_relations(creo, file, factor, values, links, match[3])
    geometry = _measure(tk, file, steps, bore)
    if volume_mm3 is None:
        volume_mm3 = float(creo.file_massprops(file_=file)["volume"]) * factor ** 3
    target_volume = math.pi / 4 * sum(l * (d ** 2 - (bore or 0) ** 2) for l, d in steps)
    if not math.isclose(volume_mm3, target_volume, rel_tol=1e-6, abs_tol=1e-4):
        raise ValueError("Creo shaft solid volume does not match the controlled profile")
    return {**geometry, "parameters_mm": values, "driving_dimensions": drives, "volume_mm3": volume_mm3}
