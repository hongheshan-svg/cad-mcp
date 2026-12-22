"""Identify a single straight circular sleeve from imported analytical faces.

Requires two complete annular end faces and full or half cylindrical walls.
Optionally verify four equal 45° chamfers. The input lacks arc angles and edge adjacency, so this
checks consistency of measured geometry, not topology or manufacturing fit.
"""
from __future__ import annotations

import math

_MM = 1e-5
_ANGLE = 1e-7


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def _number(value) -> float:
    _require(type(value) in (int, float) and math.isfinite(value), "non_finite_or_missing_number")
    return float(value)


def _parameters_mm(values, *, plane=False):
    """Convert surface/edge points and radii from metres; directions are unitless."""
    _require(isinstance(values, (list, tuple)) and len(values) == (6 if plane else 7), "invalid_parameters")
    items = tuple(_number(v) for v in values)
    normal, origin = (items[:3], items[3:6]) if plane else (items[3:6], items[:3])
    norm = math.hypot(*normal)
    _require(abs(norm - 1) <= _ANGLE, "invalid_axis")
    point = tuple(v * 1000 for v in origin)
    radius = None if plane else items[6] * 1000
    _require(all(math.isfinite(v) for v in point), "invalid_origin")
    _require(plane or (math.isfinite(radius) and radius > _MM), "invalid_radius")
    return point, tuple(v / norm for v in normal), radius


def _check_measurement(value, expected, reason):
    measured = _number(value)
    _require(measured > 0 and math.isclose(measured, expected, rel_tol=1e-6), reason)


def _recognize(body, allow_equal_chamfers):
    _require(isinstance(body, dict), "invalid_body")
    faces = body.get("faces")
    _require(isinstance(faces, list), "missing_faces")
    _require(4 <= len(faces) <= 14, "unsupported_face_count")
    ends, walls, cones = [], [], []
    for face in faces:
        _require(isinstance(face, dict) and len({"plane", "cylinder", "cone"} & face.keys()) == 1,
                 "unsupported_surface")
        edges = face.get("circles")
        _require(isinstance(edges, list) and 2 <= len(edges) <= 4, "missing_or_extra_rims")
        if "plane" in face:
            ends.append(face)
        elif "cone" in face:
            _require(allow_equal_chamfers, "conical_surface")
            cones.append(face)
        else:
            walls.append(face)
    _require(len(ends) == 2, "expected_two_end_planes")
    _require(2 <= len(walls) <= 4, "expected_two_walls")
    origin, axis, _ = _parameters_mm(walls[0]["cylinder"])
    opposite = tuple(-v for v in axis)

    def axial(point, normal, *, on_axis=True):
        _require(min(math.dist(normal, axis), math.dist(normal, opposite)) <= _ANGLE, "misaligned_axis")
        delta = [v - u for v, u in zip(point, origin)]
        z = math.sumprod(delta, axis)
        if on_axis:
            _require(math.dist(delta, [z * v for v in axis]) <= _MM, "not_coaxial")
        return z

    planes = []
    for face in ends:
        point, normal, _ = _parameters_mm(face["plane"], plane=True)
        # A point defining the supporting plane need not be its centre.
        planes.append(axial(point, normal, on_axis=False))
    length = abs(planes[1] - planes[0])
    _require(math.isfinite(length) and length > 2 * _MM, "degenerate_length")
    cylinders = [_parameters_mm(face["cylinder"]) for face in walls]
    radii = sorted(c[2] for c in cylinders)
    inner, outer = radii[0], radii[-1]
    _require(outer - inner > 2 * _MM, "degenerate_wall")

    bevel = 0.0
    if cones:
        end_radii = [_parameters_mm(c)[2] for c in ends[0]["circles"]]
        bevel = min(end_radii) - inner
        _require(_MM < bevel and 2 * (bevel + _MM) < min(length, outer - inner), "invalid_chamfer")
    sign = 1 if planes[1] > planes[0] else -1
    wall_ends = [planes[0] + sign * bevel, planes[1] - sign * bevel]
    straight = length - 2 * bevel

    def ring(radius, inset=0.0):
        if abs(radius - (inner + inset)) <= _MM:
            return 0
        _require(abs(radius - (outer - inset)) <= _MM, "unexpected_radius")
        return 1

    def rim(values, *, flat=False):
        point, normal, radius = _parameters_mm(values)
        z = axial(point, normal)
        stations = planes if flat else wall_ends
        end = 0 if abs(z - stations[0]) <= _MM else 1
        _require(abs(z - stations[end]) <= _MM, "rim_off_end_plane")
        return end, ring(radius, bevel if flat else 0.0)

    section = math.pi * (outer - inner) * (outer + inner)
    counts = [0, 0]
    for _, _, radius in cylinders:
        counts[ring(radius)] += 1
    _require(max(counts) <= 2, "unsupported_wall_split")
    for face, (point, normal, radius) in zip(walls, cylinders):
        offset = axial(point, normal)
        # Even a tiny tilt can move the far rim off-axis on a long sleeve.
        direction = normal if math.sumprod(axis, normal) > 0 else tuple(-v for v in normal)
        for z in planes:
            center = [v + (z - offset) * n for v, n in zip(point, direction)]
            _require(abs(axial(center, direction) - z) <= _MM, "cylinder_off_end_plane")
        side = ring(radius)
        rims = [rim(edge) for edge in face["circles"]]
        _require(sorted(rims) == [(0, side), (1, side)], "wall_rims_mismatch")
        expected = 2 * math.pi * radius * straight / counts[side]
        _check_measurement(face.get("area_mm2"), expected, "cylinder_area_mismatch")
    flat_area = math.pi * (outer - inner - 2 * bevel) * (outer + inner)
    rim_counts = []
    for end, face in enumerate(ends):
        rims = [rim(edge, flat=True) for edge in face["circles"]]
        _require(all(e == end for e, _ in rims), "plane_rims_mismatch")
        rim_counts.append([rims.count((end, side)) for side in (0, 1)])
        _check_measurement(face.get("area_mm2"), flat_area, "plane_area_mismatch")
    # Accept either consistently merged circular rims or individual arcs
    # corresponding to all wall faces. A missing arc must not look like a rim.
    _require(rim_counts[0] == rim_counts[1] and rim_counts[0] in ([1, 1], counts), "plane_rims_mismatch")
    if cones:
        # Cone reference circle and axis use the measured SI convention.
        grouped = [[0, 0], [0, 0]]
        for face in cones:
            c = face["cone"]
            _require(isinstance(c, (list, tuple)) and len(c) == 8 and
                     abs(_number(c[7]) - math.pi / 4) <= _ANGLE, "not_45_degrees")
            center, normal, ref = _parameters_mm(c[:7])
            axial(center, normal)
            _require(len(face["circles"]) == 2, "cone_rims_mismatch")
            e1, e2 = sorted(face["circles"], key=lambda e: _parameters_mm(e)[2])
            if abs(_parameters_mm(e1)[2] - inner) > _MM:
                e1, e2 = e2, e1
            end, side = rim(e1)
            _require(rim(e2, flat=True) == (end, side), "cone_rims_mismatch")
            for edge in (e1, e2):
                point, _, radius = _parameters_mm(edge)
                dz = math.sumprod([x - y for x, y in zip(point, center)], normal)
                _require(abs(radius - (ref - dz * math.tan(c[7]))) <= _MM, "cone_radius_mismatch")
            grouped[end][side] += 1
            diameter = 2 * outer - bevel if side else 2 * inner + bevel
            expected = math.pi * diameter * math.sqrt(2) * bevel / counts[side]
            _check_measurement(face.get("area_mm2"), expected, "cone_area_mismatch")
        _require(grouped == [counts, counts], "incomplete_chamfers")
    area = 2 * flat_area + 2 * math.pi * (outer + inner) * (straight + 2 * math.sqrt(2) * bevel)
    # Each end has a linearly varying annular area for equal inner and outer chamfers.
    volume = section * straight + (section + flat_area) * bevel
    _check_measurement(body.get("area_mm2"), area, "body_area_mismatch")
    _check_measurement(body.get("volume_mm3"), volume, "body_volume_mismatch")
    return dict(ok=True, reasons=[], outer_mm=2 * outer, bore_mm=2 * inner,
                length_mm=length, volume_mm3=volume, chamfer_mm=bevel)


def recognize_annular_solid(body: dict, *, allow_equal_chamfers: bool = False) -> dict:
    """Check a plain ring or, by explicit opt-in, one with four equal chamfers."""
    try:
        return _recognize(body, allow_equal_chamfers is True)
    except ValueError as exc:
        return {"ok": False, "reasons": [str(exc)]}
    except OverflowError:
        return {"ok": False, "reasons": ["out_of_range"]}
