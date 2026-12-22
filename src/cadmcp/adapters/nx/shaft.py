"""Translate stepped shafts and check their NX feature and solid geometry."""
from __future__ import annotations

from math import isclose, isfinite, pi
from xml.etree import ElementTree as ET

from ...errors import CAPABILITY_UNSUPPORTED, NATIVE_ERROR, SPEC_INVALID, CadError
from ...ir.resolve import MIN_SHAFT_BORE_WALL_MM, shaft_bore_wall


LENGTH_PREFIX = "CADMCP_ShaftL"
DIAMETER_PREFIX = "CADMCP_ShaftD"
BORE_CONTROL = "CADMCP_BoreD1"
TOLERANCE_MM = 0.002


def compile_shaft(part, version):
    if any((part.shaft_chamfer, part.shoulder_fillets, part.shaft_features, part.flange_holes,
            part.cross_holes, part.end_holes, part.center_holes, part.holes, part.pockets, part.bosses,
            part.finishes, part.gear, part.casting)):
        raise CadError(CAPABILITY_UNSUPPORTED, "NX shaft modeling supports straight steps with square shoulders")
    if len(part.shaft_bores) > 1 or any(not bore["through"] or bore["kw"] for bore in part.shaft_bores):
        raise CadError(CAPABILITY_UNSUPPORTED, "NX shaft modeling supports one plain concentric through bore")
    request = ET.Element("build_shaft", version=version, part_no=part.part_no, title=part.title, material=part.material or "")
    for index, (length, diameter) in enumerate(part.shaft_steps, 1):
        ET.SubElement(request, "step", index=str(index), length=str(length), diameter=str(diameter))
    if part.shaft_bores:
        bore = part.shaft_bores[0]
        ET.SubElement(request, "bore", name=bore["name"], diameter=str(bore["d"]))
    return request


def _near(actual, expected):
    return len(actual) == len(expected) and all(isclose(a, b, rel_tol=0, abs_tol=TOLERANCE_MM)
                                                for a, b in zip(actual, expected))


def read_shaft(result):
    steps = []
    surfaces = []
    try:
        for entry in result.findall("shaft_step"):
            index = int(entry.attrib["index"])
            length, diameter, start = (float(entry.attrib[key]) for key in ("length", "diameter", "z"))
            if index < 1 or not all(isfinite(value) for value in (length, diameter, start)) or min(length, diameter) <= 0:
                raise ValueError("invalid native cylinder dimensions")
            steps.append({"index": index, "feature": entry.attrib["feature"], "length_mm": length, "diameter_mm": diameter,
                          "axial_bounds_mm": [start, start + length]})
        for entry in result.findall("shaft_surface"):
            start, end, diameter = (float(entry.attrib[key]) for key in ("zmin", "zmax", "diameter"))
            if not all(isfinite(value) for value in (start, end, diameter)) or start >= end or diameter <= 0:
                raise ValueError("invalid native cylindrical face")
            surfaces.append((start, end, diameter))
    except (KeyError, ValueError) as exc:
        raise CadError(NATIVE_ERROR, f"NX returned invalid shaft readback: {exc}") from exc
    steps.sort(key=lambda row: row["index"])
    return {"shaft_steps": steps, "shaft_surfaces": [{"axial_bounds_mm": [start, end], "diameter_mm": diameter}
                                                     for start, end, diameter in sorted(set(surfaces))]}


def shaft_parameters(result, updates=None):
    values = {v.attrib["name"]: float(v.attrib["value"]) for v in result.findall("variable")
              if v.attrib["name"].startswith((LENGTH_PREFIX, DIAMETER_PREFIX))}
    values.update({name: value for name, value in (updates or {}).items() if name.startswith((LENGTH_PREFIX, DIAMETER_PREFIX))})
    count, remainder = divmod(len(values), 2)
    names = [(f"{LENGTH_PREFIX}{index}", f"{DIAMETER_PREFIX}{index}") for index in range(1, count + 1)]
    if not count or remainder or set(values) != {name for pair in names for name in pair} or any(
            not isfinite(value) or value <= 0 for value in values.values()):
        raise CadError(NATIVE_ERROR, "NX shaft lost its editable length or diameter controls")
    return [(values[length], values[diameter]) for length, diameter in names]


def shaft_bore_parameter(result, updates=None):
    try:
        values = [float(control.attrib["value"]) for control in result.findall("variable") if control.get("name") == BORE_CONTROL]
    except (KeyError, ValueError) as exc:
        raise CadError(NATIVE_ERROR, "NX returned an invalid through-bore diameter control") from exc
    if not values and result.get("shaft_bore") != "true":
        return None
    if result.get("shaft_bore") != "true" or len(values) != 1 or not isfinite(values[0]) or values[0] <= 0:
        raise CadError(NATIVE_ERROR, "NX shaft lost its editable through-bore diameter")
    return (updates or {}).get(BORE_CONTROL, values[0])


def validate_bore_wall(steps, bore):
    if (bore is not None
            and shaft_bore_wall(steps, 0, sum(length for length, _ in steps), bore) < MIN_SHAFT_BORE_WALL_MM):
        raise CadError(SPEC_INVALID, f"NX shaft bore and outer diameters leave less than {MIN_SHAFT_BORE_WALL_MM:g} mm of radial wall")


def shaft_drawing_bore(model, bounds):
    holes = model.findall("hole")
    if not holes and model.get("shaft_bore") != "true":
        return None
    try:
        hole, = holes
        diameter = float(hole.attrib["diameter"])
        center = tuple(map(float, hole.attrib["center"].split()))
        depth = tuple(map(float, hole.attrib["depth"].split()))
        if (model.get("shaft_bore") != "true" or hole.get("group") != "BORE1" or not isfinite(diameter) or diameter <= 0
                or not _near(center, (0, 0)) or not _near(depth, bounds)):
            raise ValueError("incorrect shaft bore geometry")
    except (KeyError, ValueError) as exc:
        raise CadError(NATIVE_ERROR, "NX drawing model lost its full-depth shaft bore") from exc
    return diameter


def _cylindrical_profile(intervals):
    """NX may merge adjacent cylindrical faces of the same radius."""
    profile = []
    for start, end, diameter in intervals:
        if profile and _near((profile[-1][1], profile[-1][2]), (start, diameter)):
            profile[-1] = (profile[-1][0], end, diameter)
        else:
            profile.append((start, end, diameter))
    return profile


def check_shaft(result, geometry, expected, bore=None):
    if result.get("profile") != "shaft" or len(geometry["shaft_steps"]) != len(expected):
        raise CadError(NATIVE_ERROR, "NX did not retain all native shaft steps")
    actual_parameters = shaft_parameters(result)
    if len(actual_parameters) != len(expected) or any(not _near(a, b) for a, b in zip(actual_parameters, expected)):
        raise CadError(NATIVE_ERROR, "NX shaft controls differ from the requested length or diameter")
    start = volume = 0.0
    intervals = []
    for index, (feature, (length, diameter)) in enumerate(zip(geometry["shaft_steps"], expected), 1):
        end = start + length
        feature_name = "Base" if index == 1 else f"ShaftStep_{index}"
        if (feature["index"] != index or feature["feature"] != feature_name
                or not _near((*feature["axial_bounds_mm"], feature["diameter_mm"]), (start, end, diameter))):
            raise CadError(NATIVE_ERROR, f"NX shaft step {index} differs from the requested axis location or dimensions")
        intervals.append((start, end, diameter))
        start = end
        volume += pi * diameter**2 / 4 * length
    measured_bore = shaft_bore_parameter(result)
    surfaces = [(*surface["axial_bounds_mm"], surface["diameter_mm"]) for surface in geometry["shaft_surfaces"]]
    if bore is None:
        if measured_bore is not None or geometry["holes"]:
            raise CadError(NATIVE_ERROR, "NX returned a bore in a solid shaft")
    else:
        validate_bore_wall(expected, bore)
        axial = (0, start, bore)
        matches = [surface for surface in surfaces if _near(surface, axial)]
        holes = geometry["holes"]
        if (measured_bore is None or not _near((measured_bore,), (bore,)) or len(holes) != 1 or holes[0]["name"] != "BORE1"
                or not _near(holes[0]["center_mm"], (0, 0))
                or not _near((*holes[0]["depth_bounds_mm"], holes[0]["diameter_mm"]), axial) or len(matches) != 1):
            raise CadError(NATIVE_ERROR, "NX did not retain the full-depth coaxial shaft bore")
        surfaces.remove(matches[0])
        volume -= pi * bore**2 / 4 * start
    radius = max(diameter for _, diameter in expected) / 2
    actual_profile = _cylindrical_profile(surfaces)
    expected_profile = _cylindrical_profile(intervals)
    if (len(actual_profile) != len(expected_profile) or any(not _near(a, b) for a, b in zip(actual_profile, expected_profile))
            or not _near(geometry["bbox_bounds_mm"], (-radius, radius, -radius, radius, 0, start))
            or not isclose(geometry["volume_mm3"], volume, rel_tol=1e-6, abs_tol=0.03)):
        raise CadError(NATIVE_ERROR, "NX shaft solid does not match the requested cylindrical profile, bounds or volume")
    return geometry
