"""CATIA Part Design holes in the two broad faces of a rectangular plate."""
from __future__ import annotations

import math
from itertools import islice

from ...errors import NATIVE_ERROR, CadError

HOLE_PREFIX = "CADMCP_Hole_"
PLANE = 7  # catMeasurablePlane from the SpaceAnalysis type library
LINE = 10  # catMeasurableLine
SIMPLE = 0  # catSimpleHole
FLAT = 0  # catFlatHoleBottom
SMOOTH = 1  # catSmoothHoleThreading
THROUGH_NEXT = 5  # catUpThruNextLimit
POSE_TOLERANCE = 1e-5
POSITION_CONTROLS = {"x": "CADMCP_HoleOffsetX", "y": "CADMCP_HoleOffsetY"}
DISTANCE_CONSTRAINTS = {1, 5}  # catCstTypeDistance, catCstTypeLength


def _near(a, b):
    return math.isclose(a, b, rel_tol=0, abs_tol=POSE_TOLERANCE)


def _pad_faces(read_array, doc, pad, thickness):
    selection = doc.Selection
    spa = doc.GetWorkbench("SPAWorkbench")
    faces = {}
    selection.Clear()
    try:
        selection.Add(pad)
        selection.Search("Topology.CGMFace,sel")
        for index in range(1, selection.Count2 + 1):
            reference = selection.Item2(index).Reference
            measurable = spa.GetMeasurable(reference)
            if int(measurable.GeometryName) != PLANE:
                continue
            plane = read_array("Plane", measurable)
            if len(plane) != 9 or not (_near(plane[5], 0) and _near(plane[8], 0)):
                continue
            if abs(plane[3] * plane[7] - plane[4] * plane[6]) < POSE_TOLERANCE:
                continue
            face = _face(plane[2], thickness)
            if not face or face in faces:
                raise CadError(NATIVE_ERROR, "CATIA plate has ambiguous drilling faces")
            faces[face] = reference
    finally:
        selection.Clear()
    if faces.keys() != {"bottom", "top"}:
        raise CadError(NATIVE_ERROR, "CATIA plate did not provide both drilling faces")
    return faces


def _pad_edges(read_array, doc, pad, bounds):
    xmin, xmax, ymin, ymax, _, thickness = bounds
    selection = doc.Selection
    spa = doc.GetWorkbench("SPAWorkbench")
    found = {}
    selection.Clear()
    try:
        selection.Add(pad)
        selection.Search("Topology.CGMEdge,sel")
        for index in range(1, selection.Count2 + 1):
            reference = selection.Item2(index).Reference
            measurable = spa.GetMeasurable(reference)
            if int(measurable.GeometryName) != LINE:
                continue
            points = read_array("CurvePoints", measurable)
            if len(points) != 9 or not _near(points[2], points[8]):
                continue
            face = _face(points[2], thickness)
            if face is None:
                continue
            (x0, y0), (x1, y1) = sorted((points[:2], points[6:8]))
            if _near(x0, xmin) and _near(x1, xmin) and _near(y0, ymin) and _near(y1, ymax):
                axis = "x"
            elif _near(y0, ymin) and _near(y1, ymin) and _near(x0, xmin) and _near(x1, xmax):
                axis = "y"
            else:
                continue
            if (face, axis) in found:
                raise CadError(NATIVE_ERROR, "CATIA plate has ambiguous hole datum edges")
            found[face, axis] = reference
    finally:
        selection.Clear()
    if found.keys() != {(face, axis) for face in ("top", "bottom") for axis in "xy"}:
        raise CadError(NATIVE_ERROR, "CATIA plate did not provide both datum edges on each drilling face")
    return found


def _face(z, thickness):
    if _near(z, 0):
        return "bottom"
    if _near(z, thickness):
        return "top"
    return None


def _offsets(center, bounds):
    return dict(zip("xy", (center[0] - bounds[0], center[1] - bounds[2]), strict=True))


def _constraints(hole):
    collection = hole.Sketch.Constraints
    return [collection.Item(i) for i in range(1, collection.Count + 1)]


def _active_dimensional(constraint):
    return int(constraint.Type) in DISTANCE_CONSTRAINTS and int(constraint.Status) == 0 and not constraint.IsInactive()


def _label_constraints(hole, center, initial, bounds):
    candidates = [control for control in _constraints(hole) if _active_dimensional(control)]
    wanted = _offsets(center, bounds)
    found = {}
    for axis, value in _offsets(initial, bounds).items():
        matches = [control for control in candidates if _near(float(control.Dimension.Value), value)]
        if len(matches) != 1:
            raise CadError(NATIVE_ERROR, f"CATIA feature {hole.Name} did not expose a unique {axis.upper()} edge offset")
        found[axis] = matches[0]
    for axis, control in found.items():
        control.Name = POSITION_CONTROLS[axis]
        if not _near(float(control.Dimension.Value), wanted[axis]):
            control.Dimension.Value = wanted[axis]


def _initial_center(center, diameter, bounds, preceding):
    x_offset, y_offset = _offsets(center, bounds).values()
    if not _near(x_offset, y_offset):
        return center
    x, y = center
    radius = diameter / 2
    clearance = min(x - bounds[0] - radius, bounds[1] - x - radius)
    for _, other, size, _ in preceding:
        clearance = min(clearance, math.dist(center, other) - radius - size / 2)
    step = min(clearance / 2, .01)
    # Bind equal-valued constraints while the offsets differ. Restore the exact origin before saving.
    if step <= 3 * POSE_TOLERANCE:
        return None
    return (x + step, y)


def author_holes(read_array, doc, pad, holes, bounds):
    if not holes:
        return
    thickness = bounds[5]
    faces = _pad_faces(read_array, doc, pad, thickness)
    edges = _pad_edges(read_array, doc, pad, bounds)
    part = doc.Part
    predecessor = pad
    for index, (_, center, diameter, face) in enumerate(holes):
        part.InWorkObject = predecessor
        z = thickness if face == "top" else 0.
        initial = _initial_center(center, diameter, bounds, islice(holes, index))
        if initial is None:
            hole = part.ShapeFactory.AddNewHoleFromPoint(*center, z, faces[face], thickness)
        else:
            hole = part.ShapeFactory.AddNewHoleWith2Constraints(*initial, z, edges[face, "x"], edges[face, "y"],
                                                               faces[face], thickness)
        hole.Name = f"{HOLE_PREFIX}{index + 1:04d}"
        hole.Type = SIMPLE
        hole.BottomType = FLAT
        hole.ThreadingMode = SMOOTH
        hole.Diameter.Value = diameter
        hole.BottomLimit.LimitMode = THROUGH_NEXT
        part.Update()
        if initial is not None:
            _label_constraints(hole, center, initial, bounds)
            part.Update()
        read_hole(read_array, part, hole, bounds)
        predecessor = hole
    part.InWorkObject = predecessor


def _position_controls(hole):
    tagged = [item for item in _constraints(hole) if str(item.Name) in POSITION_CONTROLS.values()]
    found = {str(item.Name): item for item in tagged}
    if tagged and (len(tagged) != 2 or found.keys() != set(POSITION_CONTROLS.values())
                   or not all(_active_dimensional(item) for item in tagged)):
        raise CadError(NATIVE_ERROR, f"CATIA feature {hole.Name} lost an active hole datum constraint")
    return {axis: found[name].Dimension for axis, name in POSITION_CONTROLS.items() if name in found}


def move_hole(hole, x, y, z, bounds):
    if controls := _position_controls(hole):
        for axis, value in _offsets((x, y), bounds).items():
            parameter = controls[axis]
            if not _near(float(parameter.Value), value):
                parameter.Value = value
    else:
        hole.SetOrigin(x, y, z)


def read_hole(read_array, part, hole, bounds):
    origin = read_array("HoleOrigin", hole)
    direction = read_array("HoleDirection", hole)
    diameter = float(hole.Diameter.Value)
    face = _face(origin[2], bounds[5]) if len(origin) == 3 else None
    if (not part.IsUpToDate(hole) or part.IsInactive(hole) or not face or len(direction) != 3
            or abs(direction[2]) <= 0 or math.hypot(*direction[:2]) > abs(direction[2]) * POSE_TOLERANCE
            or int(hole.Type) != SIMPLE or int(hole.ThreadingMode) != SMOOTH
            or int(hole.BottomLimit.LimitMode) != THROUGH_NEXT or not math.isfinite(diameter) or diameter <= 0):
        raise CadError(NATIVE_ERROR, f"CATIA feature {hole.Name} is not an up-to-date round through hole in a plate face")
    result = {"center_mm": list(origin[:2]), "diameter_mm": diameter, "face": face}
    if controls := _position_controls(hole):
        offsets = {axis: float(parameter.Value) for axis, parameter in controls.items()}
        if any(not _near(offsets[axis], value) for axis, value in _offsets(origin, bounds).items()):
            raise CadError(NATIVE_ERROR, f"CATIA feature {hole.Name} no longer measures from the plate datum edges")
        result["offsets_mm"] = offsets
        result["driven_axes"] = [axis for axis, parameter in controls.items()
                                 if parameter.ReadOnly or parameter.OptionalRelation is not None]
    return result
