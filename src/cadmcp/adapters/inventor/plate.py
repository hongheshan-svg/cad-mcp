"""Editable hole centres and solid readback for generated Inventor plates."""
import json
import math

from ...errors import NATIVE_ERROR, CadError
from ...rules import rectangular_through_hole_conflict
from .adapter import MM, _items, _length_name

_MARKER = "CADMCP_PlateHoleControls"
_TOL = 1e-4  # mm


def _coordinate_names(group, index):
    suffix = _length_name(group).removeprefix("CADMCP_Dia_")
    return (f"CADMCP_HoleX_{suffix}_{index}", f"CADMCP_HoleY_{suffix}_{index}")


def add_positioned_centers(adapter, sketch, user, hole, box, points):
    tg, c = adapter.app.TransientGeometry, adapter.c
    # The dimension distances remain positive anywhere on the plate, including across X/Y zero.
    origin = (box.xmin - 1, box.ymin - 1)
    anchor = sketch.SketchPoints.Add(tg.CreatePoint2d(*(v * MM for v in origin)), False)
    anchor.Construction = True
    sketch.GeometricConstraints.AddGround(anchor)
    for index, instance in enumerate(hole.instances, 1):
        x, y, _ = instance.xyz
        target = sketch.SketchPoints.Add(tg.CreatePoint2d(x * MM, y * MM), True)
        text = (((origin[0] + x) / 2, origin[1] - 2), (origin[0] - 2, (origin[1] + y) / 2))
        names = _coordinate_names(hole.name, index)
        for name, value, offset, orientation, place in zip(names, (x, y), origin, (c.kHorizontalDim, c.kVerticalDim), text):
            user.AddByValue(name, value * MM, "mm")
            expression = f"{name} - ({offset:.15g} mm)"
            constraint = sketch.DimensionConstraints.AddTwoPointDistance(
                anchor, target, orientation, tg.CreatePoint2d(*(v * MM for v in place)), False)
            constraint.Parameter.Expression = expression
            if constraint.Driven or not math.isclose(constraint.Parameter.Value / MM, value - offset,
                                                      rel_tol=0, abs_tol=_TOL):
                raise CadError(NATIVE_ERROR, f"Inventor did not link the native hole location to {name}")
        if target.ConstraintStatus != c.kFullyConstrainedConstraintStatus:
            raise CadError(NATIVE_ERROR, f"Inventor hole {hole.name}[{index}] is not fully constrained")
        points.Add(target)


def record_positioned_holes(doc, c, holes):
    groups = {hole.name: len(hole.instances) for hole in holes}
    doc.AttributeSets.Add(_MARKER).Add("Groups", c.kStringType, json.dumps(groups, ensure_ascii=False))


def _positioned_groups(doc):
    attributes = getattr(doc, "AttributeSets", None)
    if attributes is None or not attributes.NameIsUsed(_MARKER):
        return None
    return json.loads(attributes.Item(_MARKER).Item("Groups").Value)


def signed_hole_controls(doc):
    return {name for group, count in (_positioned_groups(doc) or {}).items() for index in range(1, count + 1)
            for name in _coordinate_names(group, index)}


def _match_centers(actual, expected):
    if len(actual) != len(expected) or not all(math.isfinite(value) for row in (*actual, *expected) for value in row):
        return False
    remaining = list(actual)
    for row in expected:
        index = min(range(len(remaining)), key=lambda i: math.dist(row, remaining[i]))
        if math.dist(row, remaining.pop(index)) > _TOL:
            return False
    return True


def _cylinders(hole, c, z_bounds):
    measurements = []
    for face in _items(hole.SideFaces):
        if face.SurfaceType != c.kCylinderSurface:
            raise CadError(NATIVE_ERROR, f"Inventor hole {hole.Name} has a noncylindrical wall")
        cylinder = face.Geometry
        axis, base = cylinder.AxisVector, cylinder.BasePoint
        diameter = 2 * cylinder.Radius / MM
        center = (base.X / MM, base.Y / MM)
        z = [edge.Geometry.Center.Z / MM for edge in _items(face.Edges)
             if edge.GeometryType in {c.kCircleCurve, c.kCircularArcCurve}]
        if (not all(map(math.isfinite, (*center, diameter, axis.X, axis.Y, axis.Z, *z))) or diameter <= 0
                or math.dist((axis.X, axis.Y, abs(axis.Z)), (0, 0, 1)) > 1e-7
                or len(z) < 2 or math.dist((min(z), max(z)), z_bounds) > _TOL):
            raise CadError(NATIVE_ERROR, f"Inventor hole {hole.Name} does not have a measured through wall")
        measured = (*center, diameter, min(z), max(z))
        if not any(math.dist(measured, prior) <= _TOL for prior in measurements):
            measurements.append(measured)
    return measurements


def read_positioned_plate(adapter, doc):
    groups = _positioned_groups(doc)
    if groups is None:
        return None  # Older IPTs keep their existing inspection and editing behaviour.
    component = doc.ComponentDefinition
    bodies = component.SurfaceBodies
    if bodies.Count != 1 or not bodies.Item(1).IsSolid:
        raise CadError(NATIVE_ERROR, "Inventor drilled plate must regenerate as one solid body")
    report = adapter._solid(doc, part=True, bounds=getattr(component, "PreciseRangeBox", None))
    x_min, x_max, y_min, y_max, z_min, z_max = report["bbox_bounds_mm"]
    user, c = component.Parameters.UserParameters, adapter.c
    features = {feature.Name: feature for feature in _items(component.Features.HoleFeatures) if not feature.Suppressed}
    if features.keys() != groups.keys():
        raise CadError(NATIVE_ERROR, "Inventor drilled plate lost an original hole group")
    through_holes = []
    for group, count in groups.items():
        feature = features[group]
        diameter_name = _length_name(group)
        diameter = user.Item(diameter_name).Value / MM
        expected = [tuple(user.Item(name).Value / MM for name in _coordinate_names(group, index))
                    for index in range(1, count + 1)]
        if (not math.isfinite(diameter) or diameter <= 0 or feature.HoleDiameter is None
                or feature.HoleDiameter.Expression.strip().casefold() != diameter_name.casefold()):
            raise CadError(NATIVE_ERROR, f"Inventor hole {group} lost its native diameter control")
        centers = list(_items(feature.HoleCenterPoints))
        if any(point.ConstraintStatus != c.kFullyConstrainedConstraintStatus for point in centers):
            raise CadError(NATIVE_ERROR, f"Inventor hole {group} is no longer fully constrained")
        points = [(p.X / MM, p.Y / MM) for point in centers if (p := point.Geometry3d) is not None]
        if not _match_centers(points, expected):
            raise CadError(NATIVE_ERROR, f"Inventor hole {group} did not follow the coordinate parameters")
        actual = _cylinders(feature, c, (z_min, z_max))
        if not _match_centers(actual, [(*center, diameter, z_min, z_max) for center in expected]):
            raise CadError(NATIVE_ERROR, f"Inventor hole {group} has mismatched cylindrical walls")
        for x, y, d, lo, hi in sorted(actual):
            index = min(range(len(expected)), key=lambda i: math.dist((x, y), expected[i])) + 1
            through_holes.append({"name": group, "center_mm": [x, y], "diameter_mm": d, "depth_bounds_mm": [lo, hi],
                                  "position_index": index, "coordinate_controls": dict(zip("xy", _coordinate_names(group, index)))})
    measured = [(hole["name"], hole["center_mm"], hole["diameter_mm"]) for hole in through_holes]
    if conflict := rectangular_through_hole_conflict(report["bbox_bounds_mm"], measured):
        raise CadError(NATIVE_ERROR, f"Inventor {conflict}")
    area = (x_max - x_min) * (y_max - y_min) - sum(math.pi * (d / 2)**2 for _, _, d in measured)
    if not math.isclose(report["volume_mm3"], area * (z_max - z_min), rel_tol=1e-7, abs_tol=0.01):
        raise CadError(NATIVE_ERROR, "Inventor drilled plate volume does not match its through holes")
    return {**report, "through_holes": through_holes}
