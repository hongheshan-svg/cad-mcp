"""SolidWorks driving shaft sketches and analytic model readback."""
from __future__ import annotations

import math
import re

from ...ir.resolve import MIN_SHAFT_BORE_WALL_MM, shaft_bore_wall
from .executor import MM, OpFailed

MARKER = "CADMCP_ShaftControls"
PROFILE = "SK_Shaft"
BORE_SKETCH = "SK_BORE1"
BORE_DIM = f"Hole1Diameter@{BORE_SKETCH}"
SKETCH_EPS = 1e-8    # meters
SOLID_EPS = 1e-4     # millimeters


def controlled_shaft(part):
    """Select simple straight profiles with a visible edge at each step."""
    return (
        part.base_type == "shaft"
        and not part.shaft_end_tapers
        and not any((part.shaft_chamfer, part.shoulder_fillets, part.shaft_features, part.flange_holes,
                     part.cross_holes, part.end_holes, part.center_holes, part.holes, part.pockets, part.bosses,
                     part.finishes, part.gear, part.casting))
        and len(part.shaft_bores) <= 1
        and all(b["through"] and not b["kw"] for b in part.shaft_bores)
        and all(abs(a[1] - b[1]) > 2 * SOLID_EPS for a, b in zip(part.shaft_steps, part.shaft_steps[1:]))
    )


def marker_value(part):
    return f"1:{len(part.shaft_steps)}:{int(bool(part.shaft_bores))}"


def _near(a, b, eps=SOLID_EPS):
    return math.isclose(a, b, rel_tol=0, abs_tol=eps)


def verify_end_tapers(ex, steps, tapers):
    part = ex._qi(ex.model, "PartDoc")
    solids = part.GetBodies2(ex._k("swSolidBody", 0), False) or ()
    if len(solids) != 1:
        raise OpFailed("SolidWorks shaft taper measurement requires one native solid")
    body = ex._qi(solids[0], "Body2")
    cones = []
    for raw_face in body.GetFaces() or ():
        face = ex._qi(raw_face, "Face2")
        surface = ex._qi(face.GetSurface(), "Surface")
        if surface is None or not surface.IsCone():
            continue
        rings = set()
        for raw_edge in face.GetEdges() or ():
            edge = ex._qi(raw_edge, "Edge")
            curve = ex._qi(edge.GetCurve(), "Curve")
            if curve is None or not curve.IsCircle():
                continue
            x, y, z, _, _, axis_z, radius = curve.CircleParams
            if math.hypot(x, y) <= SOLID_EPS * MM and _near(abs(axis_z), 1.0):
                rings.add((round(z / MM, 8), round(2 * radius / MM, 8)))
        if len(rings) >= 2 and max(rings)[0] - min(rings)[0] > SOLID_EPS:
            cones.append((min(rings), max(rings)))

    length = sum(step_length for step_length, _ in steps)
    measured = {}
    for side, (axial_length, end_diameter) in tapers.items():
        if side == "start":
            start, end, d0, d1 = 0., axial_length, end_diameter, steps[0][1]
        else:
            start, end, d0, d1 = length - axial_length, length, steps[-1][1], end_diameter
        for (z0, native0), (z1, native1) in cones:
            if z0 < start - SOLID_EPS or z1 > end + SOLID_EPS:
                continue
            slope = (native1 - native0) / (z1 - z0)
            extrapolated = [native0 + (z - z0) * slope for z in (start, end)]
            if all(_near(actual, expected, 0.002) for actual, expected in zip(extrapolated, (d0, d1), strict=True)):
                measured[side] = {"length_mm": axial_length,
                                  "end_diameter_mm": round(extrapolated[0 if side == "start" else 1], 5),
                                  "observed_axial_interval_mm": [z0, z1]}
                break
        else:
            raise OpFailed(f"SolidWorks shaft {side} taper does not match the planned axial interval and diameters")
    return measured


def make_profile(ex, steps):
    sm = ex.model.SketchManager
    sketch = sm.ActiveSketch
    if sketch is None:
        raise OpFailed("SolidWorks shaft driving profile has no active sketch")
    # Each meridian vertex is specified in model space. The Right Plane's
    # sketch frame may reverse or swap its two in-plane axes.
    model_points = [(0., 0., 0.)]
    z = 0.
    for length, diameter in steps:
        model_points.extend(((0., diameter / 2, z), (0., diameter / 2, z + length)))
        z += length
    model_points.append((0., 0., z))
    points = [ex._to_sketch(p) for p in model_points]
    pivot = points[0]
    radial = ex._to_sketch((0., 1., 0.))
    axial = ex._to_sketch((0., 0., 1.))
    axial_index = max(range(2), key=lambda i: abs(axial[i] - pivot[i]))
    radial_index = 1 - axial_index
    if (not _near(abs(axial[axial_index] - pivot[axial_index]), MM, SKETCH_EPS)
            or not _near(abs(radial[radial_index] - pivot[radial_index]), MM, SKETCH_EPS)
            or not _near(axial[radial_index], pivot[radial_index], SKETCH_EPS)
            or not _near(radial[axial_index], pivot[axial_index], SKETCH_EPS)):
        raise OpFailed("SolidWorks shaft sketch is not aligned with the origin meridian")

    def select(*items):
        ex.model.ClearSelection2(True)
        if not all(item.Select4(index > 0, None) for index, item in enumerate(items)):
            raise OpFailed("SolidWorks could not select a shaft sketch entity")

    def constrain(relation, *items):
        select(*items)
        ex.model.SketchAddConstraints(relation)

    next_points = points[1:] + points[:1]
    prefer = ex._const(["swInputDimValOnCreate"])
    previous_prompt = ex.sw.GetUserPreferenceToggle(prefer) if prefer is not None else None
    previous_db = sm.AddToDB
    try:
        sm.AddToDB = True
        segments = [sm.CreateLine(*a, 0, *b, 0) for a, b in zip(points, next_points)]
        a, b = (ex._to_sketch((0., 0., axis_z)) for axis_z in (-5., -1.))
        axis = sm.CreateCenterLine(*a, 0, *b, 0)
        if axis is None or any(seg is None for seg in segments):
            raise OpFailed("SolidWorks did not create the closed shaft meridian and its axis")
        sm.AddToDB = False
        if prefer is not None:
            ex.sw.SetUserPreferenceToggle(prefer, False)
        ends = []
        for segment in segments:
            line = ex._qi(segment, "SketchLine")
            ends.append(tuple(ex._qi(item, "SketchPoint") for item in (line.GetStartPoint2(), line.GetEndPoint2())))
        for (_, end), (start, _) in zip(ends, ends[1:] + ends[:1]):
            constrain("sgCOINCIDENT", end, start)
        constrain("sgFIXED", ends[0][0])
        constrain("sgFIXED", axis)
        for seg, a, b in zip(segments, points, next_points):
            constrain("sgHORIZONTAL2D" if _near(a[1], b[1], SKETCH_EPS) else "sgVERTICAL2D", seg)

        methods = (ex.model.AddHorizontalDimension2, ex.model.AddVerticalDimension2)

        def dimension(name, axis_index, location, expected, first, second):
            select(first, second)
            shown = methods[axis_index](*(v * MM for v in location))
            native = shown.GetDimension2(0) if shown is not None else None
            if (native is None or native.DrivenState != ex._k("swDimensionDriving", 2)
                    or not _near(abs(native.SystemValue), expected * MM, SKETCH_EPS)):
                raise OpFailed(f"SolidWorks shaft dimension {name} is missing or not driving")
            native.Name = name
            if native.Name != name:
                raise OpFailed(f"SolidWorks could not retain the shaft dimension name {name}")

        z = 0.
        for index, (length, diameter) in enumerate(steps, 1):
            outside = ends[2 * index - 1]
            dimension(f"ShaftL{index}", axial_index, (0., diameter / 2 + 8., z + length / 2),
                      length, *outside)
            dimension(f"ShaftR{index}", radial_index, (0., diameter / 4, z - 7.),
                      diameter / 2, ends[0][0], outside[0])
            z += length
        if sketch.GetConstrainedStatus() != ex._k("swFullyConstrained", 3):
            raise OpFailed("SolidWorks shaft sketch is not fully defined")
        for (start, end), a, b in zip(ends, points, next_points):
            if math.dist((start.X, start.Y), a) > SKETCH_EPS or math.dist((end.X, end.Y), b) > SKETCH_EPS:
                raise OpFailed("Fully defining the SolidWorks shaft moved its meridian")
    finally:
        sm.AddToDB = previous_db
        ex.model.ClearSelection2(True)
        if prefer is not None:
            ex.sw.SetUserPreferenceToggle(prefer, bool(previous_prompt))
    return {"length_controls": len(steps), "radius_controls": len(steps)}


def _shaft_kind(doc):
    props = doc.Extension.CustomPropertyManager("")
    if MARKER not in (props.GetNames() or ()):
        return None
    native = props.Get6(MARKER, False)
    value = native[2] if isinstance(native, tuple) and len(native) > 2 else native
    valid = re.fullmatch(r"1:([1-9][0-9]*):([01])", str(value))
    if not valid:
        raise OpFailed("SolidWorks shaft has invalid native control metadata")
    return int(valid[1]), valid[2] == "1"


def _read_controls(ex, model, count, bored):
    names = {}

    def dimension(short):
        control = model.Parameter(short)
        if control is None or control.DrivenState != ex._k("swDimensionDriving", 2):
            raise OpFailed(f"SolidWorks shaft lost its driving dimension {short}")
        value = abs(float(control.SystemValue)) / MM
        if not math.isfinite(value) or value <= 0:
            raise OpFailed(f"SolidWorks shaft requires a positive dimension {short}")
        names[short] = str(control.FullName)
        return value

    steps = [(dimension(f"ShaftL{i}@{PROFILE}"), 2 * dimension(f"ShaftR{i}@{PROFILE}")) for i in range(1, count + 1)]
    bore = dimension(BORE_DIM) if bored else None
    total = sum(length for length, _ in steps)
    if bore is not None and shaft_bore_wall(steps, 0, total, bore) < MIN_SHAFT_BORE_WALL_MM - 1e-8:
        raise OpFailed(f"SolidWorks shaft bore leaves less than {MIN_SHAFT_BORE_WALL_MM:g} mm radial wall")
    return steps, bore, total, names


def _merge(rows):
    merged = []
    for low, high, diameter in sorted(rows, key=lambda row: (round(row[2], 7), row[0])):
        if merged and _near(merged[-1][2], diameter) and low <= merged[-1][1] + SOLID_EPS:
            start, end, dia = merged[-1]
            merged[-1] = start, max(end, high), dia
        else:
            merged.append((low, high, diameter))
    return sorted(merged)


def _cylinders(ex, model):
    bodies = ex._qi(model, "PartDoc").GetBodies2(ex._k("swSolidBody", 0), False) or ()
    if len(bodies) != 1:
        raise OpFailed("SolidWorks shaft must have exactly one solid body")
    actual = []
    body = ex._qi(bodies[0], "Body2")
    for raw_face in body.GetFaces() or ():
        face = ex._qi(raw_face, "Face2")
        surface = ex._qi(face.GetSurface(), "Surface")
        if surface.IsPlane():
            continue
        if not surface.IsCylinder():
            raise OpFailed("SolidWorks shaft contains a non-cylindrical outer or bore face")
        x, y, _, dx, dy, dz, radius = surface.CylinderParams
        if (not all(map(math.isfinite, (x, y, dx, dy, dz, radius))) or radius <= 0
                or math.hypot(x, y) > SOLID_EPS * MM or math.dist((dx, dy, abs(dz)), (0, 0, 1)) > 1e-7):
            raise OpFailed("SolidWorks shaft contains an off-axis cylinder")
        z = []
        for raw_edge in face.GetEdges() or ():
            edge = ex._qi(raw_edge, "Edge")
            curve = ex._qi(edge.GetCurve(), "Curve")
            if curve is not None and curve.IsCircle():
                z.append(curve.CircleParams[2] / MM)
        if len(z) < 2 or not all(map(math.isfinite, z)) or _near(min(z), max(z)):
            raise OpFailed("SolidWorks has no measurable axial span for a shaft cylinder")
        actual.append((min(z), max(z), 2 * radius / MM))
    return _merge(actual)


def _end_datum(ex, model, end):
    datum = ex._qi(model, "PartDoc").FeatureByName("MP_End1")
    if datum is None or datum.GetTypeName2() != "RefPlane":
        raise OpFailed("SolidWorks shaft lost its terminal assembly datum MP_End1")
    frame = datum.GetSpecificFeature2().Transform.ArrayData
    if (len(frame) < 12 or not _near(frame[11] / MM, end)
            or not all(_near(value, target, 1e-7) for value, target in zip((frame[6], frame[7], abs(frame[8])), (0, 0, 1)))):
        raise OpFailed("SolidWorks MP_End1 no longer coincides with the actual shaft end")
    return frame[11] / MM


def read(ex, expected=None, *, model=None):
    """Read the controlled native profile and verify it against actual B-rep geometry."""
    model = ex.model if model is None else model
    kind = _shaft_kind(model)
    if kind is None:
        if expected is not None:
            raise OpFailed("SolidWorks omitted the shaft's control metadata")
        return None
    steps, bore, total, names = _read_controls(ex, model, *kind)
    if expected is not None:
        original_steps, original_bore = expected
        if (len(steps) != len(original_steps) or any(math.dist(a, b) > SOLID_EPS for a, b in zip(steps, original_steps))
                or ((bore is None) != (original_bore is None))
                or (bore is not None and not _near(bore, original_bore))):
            raise OpFailed("SolidWorks shaft control values differ from the resolved design")
    targets = []
    z = 0.
    for length, diameter in steps:
        targets.append((z, z + length, diameter))
        z += length
    if bore is not None:
        targets.append((0., total, bore))
    targets, measured = _merge(targets), _cylinders(ex, model)
    if len(targets) != len(measured) or any(math.dist(a, b) > SOLID_EPS for a, b in zip(targets, measured)):
        raise OpFailed(f"SolidWorks actual shaft steps or through bore differ from the driving dimensions: {measured}")
    volume = float(model.Extension.CreateMassProperty().Volume) / MM ** 3
    theoretical = sum(math.pi / 4 * (diameter ** 2 - (bore or 0) ** 2) * length for length, diameter in steps)
    if not math.isclose(volume, theoretical, rel_tol=1e-6, abs_tol=0.02):
        raise OpFailed("SolidWorks shaft solid volume differs from its coaxial profile")
    outer = max(row[2] for row in measured)
    end = max(row[1] for row in measured)
    holes = []
    if bore is not None:
        lo, hi, dia = next(span for span in measured if _near(span[2], bore))
        holes.append({"name": "BORE1", "diameter_mm": dia, "center_mm": [0., 0.], "depth_bounds_mm": [lo, hi]})
    return {"base_type": "shaft", "shaft_steps": [list(row) for row in steps], "shaft_bore_mm": bore,
            "shaft_surfaces": [{"axial_bounds_mm": [lo, hi], "diameter_mm": dia} for lo, hi, dia in measured],
            "shaft_controls": names, "holes": holes, "bbox_mm": [outer, outer, end],
            "bbox_bounds_mm": [-outer / 2, outer / 2, -outer / 2, outer / 2, 0., end],
            "end_datum_mm": _end_datum(ex, model, end),
            "volume_mm3": volume, "references": [], "unresolved_references": []}
