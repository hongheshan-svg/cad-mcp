"""Ordered shaft profiles and independent Solid Edge cylindrical-face readback."""
from __future__ import annotations

import math

from ...errors import CAPABILITY_UNSUPPORTED, NATIVE_ERROR, SPEC_INVALID, CadError
from ...ir.resolve import MIN_SHAFT_BORE_WALL_MM, shaft_bore_wall
from .adapter import BASE_NAME, FEATURE_OK, GEOMETRY_TOLERANCE, MM, QUERY_CYLINDER, _items, _same

SHAFT_MARKER = "shaft-v1"
LENGTH_PREFIX = "CADMCP_ShaftL"
DIAMETER_PREFIX = "CADMCP_ShaftD"
BORE_CONTROL = "CADMCP_BoreD1"
PROFILE_EPS = 1e-7  # mm, used to classify coincident sketch coordinates
AXIS_SEGMENT = ((0.0, -2.0), (0.0, -1.0))  # X/Z, outside the material contour


def spec_shape(part):
    if any((part.shaft_chamfer, part.shoulder_fillets, part.shaft_features, part.flange_holes,
            part.cross_holes, part.end_holes, part.center_holes, part.holes, part.pockets, part.bosses,
            part.finishes, part.gear, part.casting)):
        raise CadError(CAPABILITY_UNSUPPORTED, "Solid Edge shaft modeling supports square shoulders and straight steps")
    if len(part.shaft_bores) > 1 or any(not bore["through"] or bore["kw"] for bore in part.shaft_bores):
        raise CadError(CAPABILITY_UNSUPPORTED, "Solid Edge shaft modeling supports one plain coaxial through bore")
    return part.shaft_steps, part.shaft_bores[0]["d"] if part.shaft_bores else None


def _near(a, b):
    return math.isclose(a, b, rel_tol=0, abs_tol=PROFILE_EPS)


def _same_line(a, b):
    return all(math.dist(p, q) <= PROFILE_EPS for p, q in zip(a, b)) or all(
        math.dist(p, q) <= PROFILE_EPS for p, q in zip(a, reversed(b)))


def _meridian(steps, bore):
    """Positive X half of the XZ meridian, including the bore wall or the Z axis."""
    inner = (bore or 0.0) / 2
    z = 0.0
    points = [(inner, z)]
    for length, diameter in steps:
        radius = diameter / 2
        if not _near(points[-1][0], radius):
            points.append((radius, z))
        z += length
        points.append((radius, z))
    points.append((inner, z))
    return list(zip(points, points[1:] + points[:1]))


def _validate_wall(steps, bore, code):
    if bore is not None and shaft_bore_wall(steps, 0, sum(length for length, _ in steps), bore) < MIN_SHAFT_BORE_WALL_MM - PROFILE_EPS:
        raise CadError(code, f"Solid Edge shaft bore leaves less than {MIN_SHAFT_BORE_WALL_MM:g} mm radial wall")


def _section_profile(adapter, doc, steps, bore):
    plane, _ = adapter._origin_plane(doc, 1)
    profile = doc.ProfileSets.Add().Profiles.Add(plane)

    def line(start, end):
        a = adapter.com.values(profile, "Convert3DCoordinate", start[0] * MM, 0.0, start[1] * MM, sizes=(0, 0))
        b = adapter.com.values(profile, "Convert3DCoordinate", end[0] * MM, 0.0, end[1] * MM, sizes=(0, 0))
        return profile.Lines2d.AddBy2Points(*a, *b)

    for start, end in _meridian(steps, bore):
        line(start, end)
    axis = profile.SetAxisOfRevolution(line(*AXIS_SEGMENT))
    adapter._close_profile(profile)
    return profile, axis


def make_shaft(adapter, doc, steps, bore):
    _validate_wall(steps, bore, SPEC_INVALID)
    profile, axis = _section_profile(adapter, doc, steps, bore)
    model = adapter.com.revolve(doc.Models, profile, axis)
    _feature(model).Name = BASE_NAME
    profile.Visible = False
    model.Recompute()


def _feature(model):
    if model.RevolvedProtrusions.Count != 1:
        raise CadError(NATIVE_ERROR, "Solid Edge shaft must retain one ordered revolved protrusion")
    return model.RevolvedProtrusions.Item(1)


def _profile_shape(com, profile):
    def model_point(line, method):
        xy = com.values(line, method, sizes=(0, 0))
        x, y, z = (value / MM for value in com.values(profile, "Convert2DCoordinate", *xy, sizes=(0, 0, 0)))
        if not all(math.isfinite(value) for value in (x, y, z)) or not _near(y, 0):
            raise CadError(NATIVE_ERROR, "Solid Edge shaft profile is outside the XZ origin plane")
        return x, z

    meridian = []
    for item in _items(profile.Lines2d):
        segment = (model_point(item, "GetStartPoint"), model_point(item, "GetEndPoint"))
        if not _same_line(segment, AXIS_SEGMENT):
            meridian.append(segment)
    if not meridian:
        raise CadError(NATIVE_ERROR, "Solid Edge shaft lost its meridian profile")
    radius = min(p[0] for segment in meridian for p in segment)
    end = max(p[1] for segment in meridian for p in segment)
    inside = ((radius, 0), (radius, end))
    axial = []
    for (r0, z0), (r1, z1) in meridian:
        if _near(r0, r1) and not _near(z0, z1) and not _same_line(((r0, z0), (r1, z1)), inside):
            axial.append((min(z0, z1), max(z0, z1), 2 * r0))
    steps = []
    position = 0.0
    for low, high, diameter in sorted(axial):
        if diameter <= 2 * radius or not _near(low, position):
            raise CadError(NATIVE_ERROR, "Solid Edge shaft profile has a step gap, overlap or invalid radius")
        steps.append((high - low, diameter))
        position = high
    if not steps or radius < -PROFILE_EPS or not _near(position, end):
        raise CadError(NATIVE_ERROR, "Solid Edge shaft profile lost its continuous outer surface")
    bore = None if _near(radius, 0) else 2 * radius
    remaining = list(meridian)
    for expected in _meridian(steps, bore):
        index = next((i for i, actual in enumerate(remaining) if _same_line(actual, expected)), None)
        if index is None:
            raise CadError(NATIVE_ERROR, "Solid Edge shaft profile is no longer a closed orthogonal meridian")
        remaining.pop(index)
    if remaining:
        raise CadError(NATIVE_ERROR, "Solid Edge shaft profile contains unexpected material edges")
    return steps, bore


def _cylinders(adapter, model):
    intervals = []
    for face in _items(model.Body.Faces(QUERY_CYLINDER)):
        cylinder = face.Geometry
        axis, = adapter.com.values(cylinder, "GetAxisVector", sizes=(3,))
        center, = adapter.com.values(cylinder, "GetBasePoint", sizes=(3,))
        diameter = 2 * float(cylinder.Radius) / MM
        low, high = adapter._bounds(face)[-2:]
        if (not all(math.isfinite(v) for v in (*axis, *center, diameter)) or diameter <= 0 or low >= high
                or math.dist(tuple(abs(v) for v in axis), (0, 0, 1)) > 1e-7
                or not _same(tuple(v / MM for v in center[:2]), (0, 0))):
            raise CadError(NATIVE_ERROR, "Solid Edge shaft contains an invalid or off-axis cylindrical face")
        intervals.append((low, high, diameter))
    return intervals


def _merged(intervals):
    """The kernel may merge equal adjacent cylinders or split a full cylinder at a seam."""
    result = []
    for low, high, diameter in sorted(intervals, key=lambda row: (row[2], row[0], row[1])):
        if result and _same((result[-1][2],), (diameter,)) and low <= result[-1][1] + GEOMETRY_TOLERANCE:
            old_low, old_high, old_diameter = result[-1]
            result[-1] = (old_low, max(old_high, high), old_diameter)
        else:
            result.append((low, high, diameter))
    return result


def read_shaft(adapter, model):
    feature = _feature(model)
    if feature.Name != BASE_NAME or feature.Status != FEATURE_OK or feature.Axis is None:
        raise CadError(NATIVE_ERROR, "Solid Edge shaft revolution is missing, incomplete or failed")
    steps, bore = _profile_shape(adapter.com, feature.Profile)
    _validate_wall(steps, bore, NATIVE_ERROR)
    report = adapter._geometry(model)
    total = sum(length for length, _ in steps)
    radius = max(diameter for _, diameter in steps) / 2
    volume = sum(math.pi * (diameter**2 - (bore or 0.0)**2) * length / 4 for length, diameter in steps)
    expected = []
    z = 0.0
    for length, diameter in steps:
        expected.append((z, z + length, diameter))
        z += length
    if bore is not None:
        expected.append((0.0, total, bore))
    measured = _merged(_cylinders(adapter, model))
    expected = _merged(expected)
    if (len(expected) != len(measured) or any(not _same(a, b) for a, b in zip(measured, expected))
            or not _same(report["bbox_bounds_mm"], (-radius, radius, -radius, radius, 0, total))
            or not math.isclose(report["volume_mm3"], volume, rel_tol=1e-6, abs_tol=0.03)):
        raise CadError(NATIVE_ERROR, "Solid Edge shaft body disagrees with the full revolution profile, bounds or volume")
    holes = []
    if bore is not None:
        low, high, diameter = next(row for row in measured if _same(row, (0.0, total, bore)))
        holes = [{"name": "BORE1", "center_mm": [0.0, 0.0], "depth_bounds_mm": [low, high], "diameter_mm": diameter}]
    return {**report, "base_type": "shaft", "feature_names": [BASE_NAME], "shaft_steps": [list(s) for s in steps],
            "shaft_bore_mm": bore, "holes": holes, "shaft_surfaces": [
                {"axial_bounds_mm": [low, high], "diameter_mm": diameter} for low, high, diameter in sorted(measured)]}


def verify_shape(report, steps, bore):
    actual = report["shaft_steps"]
    measured_bore = report["shaft_bore_mm"]
    if (len(actual) != len(steps) or any(not _same(a, b) for a, b in zip(actual, steps))
            or (bore is None) != (measured_bore is None)
            or (bore is not None and not _same((measured_bore,), (bore,)))):
        raise CadError(NATIVE_ERROR, "Solid Edge did not retain the requested shaft length, diameter or bore")


def controls(report):
    values = {}
    for index, (length, diameter) in enumerate(report["shaft_steps"], 1):
        values[f"{LENGTH_PREFIX}{index}"] = length
        values[f"{DIAMETER_PREFIX}{index}"] = diameter
    if report["shaft_bore_mm"] is not None:
        values[BORE_CONTROL] = report["shaft_bore_mm"]
    return values


def edit_shaft(adapter, doc, model, before, updates):
    steps = [(updates.get(f"{LENGTH_PREFIX}{i}", length), updates.get(f"{DIAMETER_PREFIX}{i}", diameter))
             for i, (length, diameter) in enumerate(before["shaft_steps"], 1)]
    bore = updates.get(BORE_CONTROL, before["shaft_bore_mm"])
    _validate_wall(steps, bore, SPEC_INVALID)
    feature = _feature(model)
    profile, axis = _section_profile(adapter, doc, steps, bore)
    feature.Profile = profile
    feature.Axis = axis
    profile.Visible = False
    model.Recompute()
    return steps, bore
