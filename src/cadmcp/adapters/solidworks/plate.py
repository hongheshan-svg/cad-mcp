"""Verify editable rectangular plate holes against SolidWorks cut faces."""
from __future__ import annotations

import json
import math
from itertools import repeat

from ...rules import rectangular_through_hole_conflict
from .executor import MM, OpFailed

MARKER = "CADMCP_PlateHoleControls"
TOL = 0.002  # mm


def control_datum(part, holes_via):
    if (holes_via != "cut" or part.base_type != "extrude" or not part.profile or part.profile.shape != "rect"
            or part.profile.data["corner_radius"] or any((part.bosses, part.pockets, part.finishes, part.gear, part.casting))
            or not part.holes or any(not h.plain_through_hole or h.type != "simple" or h.at is not None
                                     or h.face not in {"top", "bottom"} for h in part.holes)):
        return None
    # A fixed datum outside the stock keeps both native distances positive for every valid center.
    return part.bbox.xmin - 5, part.bbox.ymin - 5


def control_metadata(part, datum, links=None):
    data = [datum, {h.name: len(h.instances) for h in part.holes}]
    if links:
        data.append(links)
    return json.dumps(data, separators=(",", ":"))


def _metadata(model):
    props = model.Extension.CustomPropertyManager("")
    if MARKER not in (props.GetNames() or ()):
        return None
    native = props.Get6(MARKER, False)
    metadata = json.loads(str(native[2] if isinstance(native, tuple) and len(native) > 2 else native))
    if (isinstance(metadata, list) and len(metadata) in (2, 3)
            and (len(metadata) == 2 or isinstance(metadata[2], dict) and metadata[2]
                 and all(k and isinstance(v, str) and v for k, v in metadata[2].items()))
            and isinstance(metadata[0], list) and len(metadata[0]) == 2
            and all(type(v) in (int, float) and math.isfinite(v) for v in metadata[0])
            and isinstance(metadata[1], dict) and metadata[1]
            and all(group and type(count) is int and count > 0 for group, count in metadata[1].items())):
        return tuple(metadata)
    if (not isinstance(metadata, dict) or not metadata or any(not group or not isinstance(sides, list) or not sides
            or any(not isinstance(pair, list) or len(pair) != 2 or any(type(v) is not int or v not in (-1, 0, 1) for v in pair)
                   for pair in sides) for group, sides in metadata.items())):
        raise OpFailed("SolidWorks plate has invalid hole control metadata")
    return None, metadata


def position_variables(ex):
    metadata = _metadata(ex.model)
    if metadata is None or metadata[0] is None:
        return []
    links = metadata[2] if len(metadata) == 3 else {}
    return [{"name": hole["coordinate_controls"][axis], "value": hole["center_mm"][i], "unit": "mm",
             "kind": "signed", "driven": "@".join(hole["position_dimensions"][axis].split("@")[:2]) in links,
             "dimension": hole["position_dimensions"][axis], "datum_mm": metadata[0][i]}
            for hole in read(ex, metadata=metadata)["holes"]
            for i, axis in enumerate("xy")]


def _dimension(ex, short, overrides):
    dim = ex.model.Parameter(short)
    if dim is None or dim.DrivenState != ex._k("swDimensionDriving", 2):
        raise OpFailed(f"SolidWorks plate lost its driving dimension {short}")
    value = abs(float(dim.SystemValue)) / MM
    if not math.isfinite(value) or value <= 0:
        raise OpFailed(f"SolidWorks requires a positive hole dimension {short}")
    if short in overrides and not math.isclose(value, overrides[short], rel_tol=0, abs_tol=TOL):
        raise OpFailed(f"SolidWorks did not apply the requested hole dimension {short}")
    return value, str(dim.FullName)


def _extreme_point(ex, body, direction):
    argument_error = getattr(ex.pythoncom, "com_error", TypeError)
    try:
        result = body.GetExtremePoint(*direction, 0., 0., 0.)
    except (TypeError, argument_error):
        result = None
    if not isinstance(result, tuple):
        slots = [ex.win32.VARIANT(ex.pythoncom.VT_BYREF | ex.pythoncom.VT_R8, 0.) for _ in range(3)]
        returned = body.GetExtremePoint(*direction, *slots)
        result = returned if isinstance(returned, tuple) else (returned, *(slot.value for slot in slots))
    if len(result) != 4 or not result[0]:
        raise OpFailed("SolidWorks could not measure a plate body extreme")
    return result[1:]


def _exact_box(ex, body):
    body = ex._qi(body, "Body2")
    values = []
    for sign in (-1, 1):
        for axis in range(3):
            direction = [sign if i == axis else 0 for i in range(3)]
            values.append(float(_extreme_point(ex, body, direction)[axis]))
    return values


def _cylindrical_faces(ex, feature, group):
    for raw_face in feature.GetFaces() or ():
        face = ex._qi(raw_face, "Face2")
        surface = ex._qi(face.GetSurface(), "Surface")
        if surface is None or not surface.IsCylinder() or ex._qi(face.GetFeature(), "Feature").Name != group:
            continue
        x, y, _, dx, dy, dz, radius = map(float, surface.CylinderParams)
        if (not all(math.isfinite(v) for v in (x, y, dx, dy, dz, radius)) or radius <= 0
                or math.dist((dx, dy, abs(dz)), (0, 0, 1)) > 1e-7):
            raise OpFailed(f"SolidWorks plate cut {group} contains an invalid cylinder")
        rims = []
        for raw_edge in face.GetEdges() or ():
            edge = ex._qi(raw_edge, "Edge")
            curve = ex._qi(edge.GetCurve(), "Curve")
            if curve is None or not curve.IsCircle():
                continue
            cx, cy, z, _, _, _, r = map(float, curve.CircleParams)
            if math.dist((cx, cy, r), (x, y, radius)) <= TOL * MM and math.isfinite(z):
                rims.append(z / MM)
        if len(rims) < 2 or max(rims) - min(rims) <= TOL:
            raise OpFailed(f"SolidWorks plate cylinder {group} has no measurable pair of rims")
        area = float(face.GetArea()) / MM**2
        if not math.isfinite(area) or area <= 0:
            raise OpFailed(f"SolidWorks plate cylinder {group} has invalid area")
        yield [x / MM, y / MM], [min(rims), max(rims)], 2 * radius / MM, area


def read(ex, overrides=None, *, box=None, volume=None, metadata=None, expected_links=None):
    metadata = _metadata(ex.model) if metadata is None else metadata
    links = metadata[2] if metadata and len(metadata) == 3 else {}
    if expected_links and links != expected_links:
        raise OpFailed("SolidWorks plate lost its linked dimension metadata")
    if metadata is None:
        return None
    datum, groups = metadata[:2]
    overrides = {"@".join(name.split("@")[:2]): value for name, value in (overrides or {}).items()}
    if links.keys() & overrides.keys():
        raise OpFailed("Cannot directly change an equation-controlled plate dimension")
    part = ex._qi(ex.model, "PartDoc")
    bodies = part.GetBodies2(ex._k("swSolidBody", 0), False) or ()
    if len(bodies) != 1:
        raise OpFailed("SolidWorks drilled plate must have exactly one solid body")
    if datum is not None:
        box = _exact_box(ex, bodies[0])
    elif box is None:
        box = part.GetPartBox(True)
    if not box or len(box) != 6 or not all(math.isfinite(v) for v in box):
        raise OpFailed("SolidWorks drilled plate has no valid native bounding box")
    bounds = [box[i] / MM for i in (0, 3, 1, 4, 2, 5)]
    if links:
        from .plate_links import verify

        verify(ex.model, links, bounds, TOL)
    thickness = bounds[5] - bounds[4]
    if min(bounds[1] - bounds[0], bounds[3] - bounds[2], thickness) <= 0:
        raise OpFailed("SolidWorks drilled plate has invalid extents")
    holes = []
    for group, layout in groups.items():
        feature = part.FeatureByName(group)
        if feature is None:
            raise OpFailed(f"SolidWorks lost the plate cut {group}")
        if feature.IsSuppressed():
            continue
        diameter, diameter_dim = _dimension(ex, f"Hole1Diameter@SK_{group}", overrides)
        cylinders = list(_cylindrical_faces(ex, feature, group))
        if datum is not None and layout > len(cylinders):
            raise OpFailed(f"SolidWorks plate cut {group} has fewer hole walls than its locating controls")
        directions = layout if datum is None else repeat((1, 1), layout)
        for index, signs in enumerate(directions, 1):
            center, dims = list(datum or (0., 0.)), {}
            for axis, (sign, suffix) in enumerate(zip(signs, "UV")):
                if sign:
                    distance, name = _dimension(ex, f"Hole{index}{suffix}@SK_{group}", overrides)
                    center[axis] += sign * distance
                    dims["xy"[axis]] = name
            matches = [row for row in cylinders if math.dist(row[0], center) <= TOL
                       and math.dist(row[1], bounds[4:]) <= TOL and abs(row[2] - diameter) <= TOL]
            if not matches or not math.isclose(sum(row[3] for row in matches), math.pi * diameter * thickness,
                                               rel_tol=1e-4, abs_tol=0.02):
                raise OpFailed(f"SolidWorks plate cut {group} has no full cylindrical wall at {center} for diameter {diameter:g} mm")
            for row in matches:
                cylinders.remove(row)
            xyz, span, dia, _ = matches[0]
            hole = {"name": group, "center_mm": xyz, "depth_bounds_mm": span, "diameter_mm": dia,
                    "position_dimensions": dims, "diameter_dimension": diameter_dim}
            if datum is not None:
                hole.update(position_index=index, coordinate_controls={axis: f"CADMCP_Hole{axis.upper()}_{group}_{index}"
                                                                        for axis in "xy"})
            holes.append(hole)
        if cylinders:
            raise OpFailed(f"SolidWorks plate cut {group} has unexpected cylindrical walls")
    if conflict := rectangular_through_hole_conflict(bounds, [(h["name"], h["center_mm"], h["diameter_mm"]) for h in holes]):
        raise OpFailed(conflict)
    stock_area = (bounds[1] - bounds[0]) * (bounds[3] - bounds[2])
    removed_area = math.pi / 4 * sum(h["diameter_mm"] ** 2 for h in holes)
    if volume is None:
        volume = float(ex.model.Extension.CreateMassProperty().Volume) / MM**3
    if not math.isclose(volume, (stock_area - removed_area) * thickness, abs_tol=0.1, rel_tol=1e-6):
        raise OpFailed("SolidWorks plate volume differs from its measured stock and through holes")
    report = {"holes": holes, "bbox_bounds_mm": bounds}
    if datum is not None:
        report.update(hole_location_datum_mm=datum, bbox_mm=[hi - lo for lo, hi in zip(bounds[::2], bounds[1::2])])
    return report
