"""Editable Inventor shaft steps and independent cylindrical solid verification."""
from __future__ import annotations

import math

from ...errors import CAPABILITY_UNSUPPORTED, NATIVE_ERROR, CadError
from ...ir.resolve import MIN_SHAFT_BORE_WALL_MM, shaft_bore_wall
from ..base import BuildResult
from .adapter import MM, _destination, _items, _regen
from .assembly import add_part_coordinate_systems

LENGTH = "CADMCP_ShaftL"
DIAMETER = "CADMCP_ShaftD"
BORE = "CADMCP_BoreD1"
TOLERANCE_MM = 1e-4


def _near(a, b):
    return math.isclose(a, b, rel_tol=0, abs_tol=TOLERANCE_MM)


def _step_name(index):
    return "Base" if index == 1 else f"ShaftStep{index}"


def _shaft_controls(component):
    controls = {p.Name: p.Value / MM for p in _items(component.Parameters.UserParameters)
                if p.Name.startswith((LENGTH, DIAMETER)) or p.Name == BORE}
    if not controls:
        return None
    count = sum(name.startswith(LENGTH) for name in controls)
    required = {f"{prefix}{index}" for index in range(1, count + 1) for prefix in (LENGTH, DIAMETER)}
    if not count or controls.keys() - {BORE} != required:
        raise CadError(NATIVE_ERROR, "Inventor shaft has missing or unpaired step controls")
    steps = [(controls[f"{LENGTH}{index}"], controls[f"{DIAMETER}{index}"]) for index in range(1, count + 1)]
    bore = controls.get(BORE)
    if any(not math.isfinite(value) or value <= 0 for value in controls.values()):
        raise CadError(NATIVE_ERROR, "Inventor shaft dimensions must remain positive and finite")
    if bore is not None and shaft_bore_wall(steps, 0, sum(length for length, _ in steps), bore) < MIN_SHAFT_BORE_WALL_MM - 1e-8:
        raise CadError(NATIVE_ERROR, f"Inventor shaft bore leaves less than {MIN_SHAFT_BORE_WALL_MM:g} mm radial wall")
    return steps, bore


def _axis_center(sketch, geometry, *, hole=False):
    origin = sketch.ModelToSketchSpace(geometry.CreatePoint(0, 0, 0))
    center = sketch.SketchPoints.Add(origin, hole)
    sketch.GeometricConstraints.AddGround(center)
    return center


def build_shaft(adapter, spec, part, out_dir):
    if any((part.shaft_chamfer, part.shoulder_fillets, part.shaft_features, part.flange_holes, part.cross_holes,
            part.end_holes, part.center_holes, part.holes, part.pockets, part.bosses, part.finishes, part.gear, part.casting)):
        raise CadError(CAPABILITY_UNSUPPORTED, "Inventor shaft modeling supports straight steps and square shoulders")
    if len(part.shaft_bores) > 1 or any(not bore["through"] or bore["kw"] for bore in part.shaft_bores):
        raise CadError(CAPABILITY_UNSUPPORTED, "Inventor shaft modeling supports one plain coaxial through bore")
    path = _destination(out_dir, spec.name, adapter.ext["part"])
    doc = adapter._new_document("part")
    try:
        adapter._set_identity(doc, part.part_no, part.title)
        cd, tg, c = doc.ComponentDefinition, adapter.app.TransientGeometry, adapter.c
        user = cd.Parameters.UserParameters
        xy = cd.WorkPlanes.Item(3)
        extrudes = cd.Features.ExtrudeFeatures
        previous_lengths = []
        for index, (length, diameter) in enumerate(part.shaft_steps, 1):
            l_name, d_name = f"{LENGTH}{index}", f"{DIAMETER}{index}"
            user.AddByValue(l_name, length * MM, "mm")
            user.AddByValue(d_name, diameter * MM, "mm")
            plane = xy
            if previous_lengths:
                plane = cd.WorkPlanes.AddByPlaneAndOffset(xy, " + ".join(previous_lengths))
                plane.Name = f"ShaftStart{index}"
                plane.Visible = False
            sketch = cd.Sketches.Add(plane)
            sketch.Name = f"CADMCP_ShaftProfile{index}"
            radius = diameter * MM / 2
            center = _axis_center(sketch, tg)
            circle = sketch.SketchCircles.AddByCenterRadius(center, radius)
            sketch.DimensionConstraints.AddDiameter(circle, tg.CreatePoint2d(2 * radius, radius)).Parameter.Expression = d_name
            operation = c.kJoinOperation if previous_lengths else c.kNewBodyOperation
            definition = extrudes.CreateExtrudeDefinition(sketch.Profiles.AddForSolid(), operation)
            definition.SetDistanceExtent(l_name, c.kPositiveExtentDirection)
            extrudes.Add(definition).Name = _step_name(index)
            sketch.Visible = False
            previous_lengths.append(l_name)
        if part.shaft_bores:
            user.AddByValue(BORE, part.shaft_bores[0]["d"] * MM, "mm")
            sketch = cd.Sketches.Add(xy)
            sketch.Name = "CADMCP_BoreCenter"
            points = adapter.app.TransientObjects.CreateObjectCollection()
            points.Add(_axis_center(sketch, tg, hole=True))
            cd.Features.HoleFeatures.AddDrilledByThroughAllExtent(points, BORE, c.kPositiveExtentDirection).Name = "BORE1"
            sketch.Visible = False
        add_part_coordinate_systems(adapter, cd, part.references)
        adapter._update(doc)
        measured = adapter._read_solid(doc, part=True)
        if not math.isclose(measured["volume_mm3"], part.volume_mm3, rel_tol=1e-6, abs_tol=0.02):
            raise CadError(NATIVE_ERROR, "Inventor shaft solid differs from the resolved volume")
        adapter._save_as(doc, path)
        return BuildResult(path, _regen(), {"source": "cad", **measured})
    except CadError:
        raise
    except Exception as exc:
        raise CadError(NATIVE_ERROR, f"Inventor shaft build failed for {path.name}: {exc}") from exc
    finally:
        doc.Close(True)


def _merge_surfaces(surfaces):
    merged = []
    for start, end, diameter in sorted(surfaces, key=lambda span: (round(span[2], 7), span[0])):
        if merged and _near(merged[-1][2], diameter) and start <= merged[-1][1] + TOLERANCE_MM:
            low, high, previous_diameter = merged[-1]
            merged[-1] = (low, max(high, end), previous_diameter)
        else:
            merged.append((start, end, diameter))
    return sorted(merged)


def _native_cylinders(cd, constants):
    bodies = cd.SurfaceBodies
    if bodies.Count != 1 or not bodies.Item(1).IsSolid:
        raise CadError(NATIVE_ERROR, "Inventor shaft must regenerate as one solid body")
    cylinders = []
    for face in _items(bodies.Item(1).Faces):
        surface_type = face.SurfaceType
        if surface_type != constants.kCylinderSurface:
            if surface_type != constants.kPlaneSurface:
                raise CadError(NATIVE_ERROR, "Inventor shaft contains an unexpected surface type")
            continue
        cylinder = face.Geometry
        axis, origin = cylinder.AxisVector, cylinder.BasePoint
        axis_vector = (axis.X, axis.Y, abs(axis.Z))
        offset = math.hypot(origin.X, origin.Y)
        diameter = 2 * cylinder.Radius / MM
        if (not all(math.isfinite(value) for value in (*axis_vector, offset, diameter)) or diameter <= 0
                or math.dist(axis_vector, (0, 0, 1)) > 1e-7 or offset > TOLERANCE_MM * MM):
            raise CadError(NATIVE_ERROR, "Inventor shaft contains an off-axis cylindrical face")
        z = [edge.Geometry.Center.Z / MM for edge in _items(face.Edges)
             if edge.GeometryType in {constants.kCircleCurve, constants.kCircularArcCurve}]
        if len(z) < 2 or not all(map(math.isfinite, z)) or _near(min(z), max(z)):
            raise CadError(NATIVE_ERROR, "Inventor shaft cylinder has no measurable axial span")
        cylinders.append((min(z), max(z), diameter))
    return _merge_surfaces(cylinders)


def _verify_steps(cd, steps, constants):
    expected_surfaces = []
    z = 0.0
    extrudes = cd.Features.ExtrudeFeatures
    if extrudes.Count != len(steps):
        raise CadError(NATIVE_ERROR, "Inventor shaft lost a native step extrusion")
    for index, (length, diameter) in enumerate(steps, 1):
        feature = extrudes.Item(index)
        definition = feature.Definition
        operation = constants.kNewBodyOperation if index == 1 else constants.kJoinOperation
        sketch = definition.Profile.Parent
        circle = sketch.SketchCircles.Item(1)
        center = sketch.SketchToModelSpace(circle.CenterSketchPoint.Geometry)
        if (feature.Suppressed or feature.Name != _step_name(index) or definition.Operation != operation
                or definition.Extent.Distance.Expression.strip().casefold() != f"{LENGTH}{index}".casefold()
                or not _near(definition.Extent.Distance.Value / MM, length)
                or sketch.SketchCircles.Count != 1 or sketch.DimensionConstraints.Count != 1
                or sketch.DimensionConstraints.Item(1).Parameter.Expression.strip().casefold() != f"{DIAMETER}{index}".casefold()
                or not _near(2 * circle.Radius / MM, diameter)
                or not all(_near(actual / MM, target) for actual, target in zip((center.X, center.Y, center.Z), (0, 0, z)))):
            raise CadError(NATIVE_ERROR, f"Inventor shaft step {index} lost a linked length, diameter or axis position")
        expected_surfaces.append((z, z + length, diameter))
        z += length
    return expected_surfaces, z


def read_shaft(adapter, doc):
    cd = doc.ComponentDefinition
    controls = _shaft_controls(cd)
    if controls is None:
        return None
    steps, bore = controls
    expected, length = _verify_steps(cd, steps, adapter.c)
    holes = cd.Features.HoleFeatures
    bore_readback = []
    if holes.Count != int(bore is not None):
        raise CadError(NATIVE_ERROR, "Inventor shaft lost its original native bore feature count")
    if bore is not None:
        hole = holes.Item(1)
        if (hole.Suppressed or hole.Name != "BORE1" or hole.HoleCenterPoints.Count != 1
                or hole.HoleDiameter.Expression.strip().casefold() != BORE.casefold()
                or not _near(hole.HoleDiameter.Value / MM, bore)):
            raise CadError(NATIVE_ERROR, "Inventor shaft lost its editable native bore")
        expected.append((0, length, bore))
    actual = _native_cylinders(cd, adapter.c)
    expected = _merge_surfaces(expected)
    if len(actual) != len(expected) or any(math.dist(a, b) > TOLERANCE_MM for a, b in zip(actual, expected)):
        raise CadError(NATIVE_ERROR, f"Inventor shaft B-rep cylinders differ from the controlled steps or through bore: {actual}")
    if bore is not None:
        start, end, diameter = next(span for span in actual if _near(span[2], bore))
        bore_readback.append({"name": "BORE1", "count": 1, "diameter_mm": diameter, "center_mm": [0., 0.],
                              "depth_bounds_mm": [start, end]})
    report = adapter._solid(doc, part=True, bounds=getattr(cd, "PreciseRangeBox", None))
    radius = max(diameter for _, diameter in steps) / 2
    volume = sum(math.pi * (diameter ** 2 - (bore or 0) ** 2) * length / 4 for length, diameter in steps)
    if (math.dist(report["bbox_bounds_mm"], (-radius, radius, -radius, radius, 0, length)) > TOLERANCE_MM
            or not math.isclose(report["volume_mm3"], volume, rel_tol=1e-6, abs_tol=0.02)):
        raise CadError(NATIVE_ERROR, "Inventor shaft solid bounds or volume differ from the coaxial shape")
    return {**report, "base_type": "shaft", "shaft_steps": [list(step) for step in steps], "shaft_bore_mm": bore,
            "shaft_surfaces": [{"axial_bounds_mm": [low, high], "diameter_mm": diameter} for low, high, diameter in actual],
            "holes": bore_readback}
