"""Check measured, unrotated four-post stands in the lower plate datum frame.

The inputs are readback records, not paths to open. Hashes identify the supplied
measurements. Actual file identity and active configurations must be captured by
the caller. This is a nominal geometry check, not a fit or load assessment.
"""
from __future__ import annotations

from itertools import combinations, product
import math
from pathlib import PureWindowsPath
import re

from .learn.annular import recognize_annular_solid

_TOL = 1e-4  # mm


def _require(ok, reason):
    if not ok:
        raise ValueError(reason)


def _num(v):
    _require(type(v) in (float, int) and math.isfinite(v), "missing or invalid numeric evidence")
    return float(v)


def _vec(v, count):
    _require(isinstance(v, (list, tuple)) and len(v) == count, "invalid vector")
    return tuple(map(_num, v))


def _close(a, b):
    return abs(a - b) <= _TOL


def _measure(raw, goal, label):
    _require(_num(raw) > 0 and math.isclose(raw, goal, rel_tol=1e-6), label)


def _path(raw):
    _require(isinstance(raw, str) and raw.strip() == raw and raw, "missing component path")
    path = PureWindowsPath(raw)
    _require(path.root and ".." not in path.parts and path.suffix.lower() == ".sldprt", "invalid part path")
    return str(path).casefold()


def _position(value, candidates, label):
    hits = [key for key in candidates if math.dist(value, key) <= _TOL]
    _require(len(hits) == 1, label)
    return hits[0]


def _axis(values, index):
    _require(all(abs(abs(v) - int(j == index)) <= 1e-9 for j, v in enumerate(values)), "unexpected axis")


def _circle(raw):
    x, y, z, i, j, k, radius = _vec(raw, 7)
    _axis((i, j, k), 2)
    _require(radius > 0, "invalid radius")
    return x * 1000, y * 1000, z * 1000, radius * 1000


def _match_rims(face, expected):
    edges = face["edges"]
    _require(isinstance(edges, list) and len(edges) == len(expected), "missing or extra circular edges")
    remaining = list(expected)
    for edge in edges:
        remaining.remove(_position(_circle(edge), remaining, "circular edge mismatch"))


def _confirm_cylinders(rows, faces):
    """Optional second survey, already expressed in mm, must agree with the faces."""
    walls = [f for f in faces if "cylinder" in f]
    _require(isinstance(rows, list) and len(rows) == len(walls), "cylinder count mismatch")
    for row in rows:
        _axis(_vec(row["axis"], 3), 2)
        x, y, _ = _vec(row["origin_mm"], 3)
        radius = _num(row["radius_mm"])
        rims = row["circular_rims"]
        _require(isinstance(rims, list) and len(rims) == 2, "cylinder rim count mismatch")
        for wall in walls:
            u, v, _, r = _circle(wall["cylinder"])
            if math.dist((x, y), (u, v)) <= _TOL and _close(radius * 2, r * 2):
                break
        else:
            raise ValueError("cylinder survey mismatch")
        walls.remove(wall)
        expected = [_circle(edge) for edge in wall["edges"]]
        for rim in rims:
            _axis(_vec(rim["axis"], 3), 2)
            values = (*_vec(rim["center_mm"], 3), _num(rim["radius_mm"]))
            expected.remove(_position(values, expected, "cylinder rim survey mismatch"))


def _geometry(body, box, volume, area):
    measured = _vec(body["bounds_mm"], 6)
    _require(all(_close(x, y) for x, y in zip(measured, box)), "bounds mismatch")
    for i in range(3):
        _require(_close(measured[i + 3] - measured[i], box[i + 3] - box[i]), "size mismatch")
    _measure(body["volume_mm3"], volume, "volume mismatch")
    _measure(body["area_mm2"], area, "surface area mismatch")
    if "center_mm" in body:
        _require(math.dist(_vec(body["center_mm"], 3), (0, 0, box[5] / 2)) <= _TOL, "centroid mismatch")
    faces = body["faces"]
    _require(isinstance(faces, list) and faces, "missing faces")
    for face in faces:
        _require(isinstance(face, dict) and ("plane" in face) != ("cylinder" in face)
                 and "cone" not in face, "unsupported face")
        _require(isinstance(face.get("edges"), list), "missing edge evidence")
    if "cylinders" in body:
        _confirm_cylinders(body["cylinders"], faces)
    return faces


def _plate(body, width, depth, thickness, diameter, sites):
    r = diameter / 2
    flat = width * depth - 4 * math.pi * r * r
    box = (-width / 2, -depth / 2, 0, width / 2, depth / 2, thickness)
    areas = (depth * thickness, width * thickness, flat)
    wall = math.pi * diameter * thickness
    faces = _geometry(body, box, flat * thickness, 2 * sum(areas) + 4 * wall)
    _require(len(faces) == 10, "expected six flats and four through walls")
    planes = {}
    holes = {}
    for f in faces:
        if "plane" in f:
            p = _vec(f["plane"], 6)
            i = max(range(3), key=lambda j: abs(p[j]))
            _axis(p[:3], i)
            location = p[3 + i] * 1000
            side = i if _close(location, box[i]) else i + 3
            _require(_close(location, box[side]) and side not in planes, "missing or duplicate plate plane")
            planes[side] = location
            _measure(f["area"], areas[i], "plate face area mismatch")
            _match_rims(f, [(*xy, location, r) for xy in sites] if i == 2 else [])
        else:
            x, y, _, radius = _circle(f["cylinder"])
            xy = (x, y)
            key = _position(xy, sites, "hole location mismatch")
            _require(key not in holes and _close(2 * radius, diameter), "duplicate hole or wrong diameter")
            holes[key] = xy
            _measure(f["area"], wall, "through wall area mismatch")
            _match_rims(f, [(x, y, 0, radius), (x, y, thickness, radius)])
    _require(len(planes) == 6 and len(holes) == 4, "incomplete plate")
    for i, size in enumerate((width, depth, thickness)):
        _require(_close(planes[i + 3] - planes[i], size), "plate plane spacing")
    return planes[2], planes[5], holes


def _sleeve(body, length, outer, bore):
    r = outer / 2
    flat = math.pi * (outer - bore) * (outer + bore) / 4
    faces = _geometry(body, (-r, -r, 0, r, r, length), flat * length,
                      2 * flat + math.pi * (outer + bore) * length)
    measured = recognize_annular_solid({
        "volume_mm3": body["volume_mm3"], "area_mm2": body["area_mm2"],
        "faces": [dict(f, area_mm2=f["area"], circles=f["edges"]) for f in faces],
    })
    _require(measured["ok"], "spacer: " + ", ".join(measured["reasons"]))
    _require(all(_close(measured[k], value) for k, value in
                 (("outer_mm", outer), ("bore_mm", bore), ("length_mm", length))), "spacer size mismatch")
    ends = []
    center = None
    for f in faces:
        if "plane" in f:
            plane = _vec(f["plane"], 6)
            _axis(plane[:3], 2)
            ends.append(1000 * plane[5])
        else:
            x, y, _, radius = _circle(f["cylinder"])
            _require(math.hypot(x, y) <= _TOL, "spacer axis offset")
            if _close(2 * radius, bore):
                center = x, y
    _require(center is not None and _close(min(ends), 0) and _close(max(ends), length), "spacer datum")
    return min(ends), max(ends), center


def _placements(rows, paths, sites, bottom, top_z):
    _require(isinstance(rows, list) and len(rows) == 6, "expected six instances")
    names, positions, posts, configs = set(), {}, {}, {}
    for row in rows:
        name = row["instance"]
        _require(isinstance(name, str) and name.strip() and name.casefold() not in names, "instance name")
        names.add(name.casefold())
        _require(row["suppressed"] is False and row["suppression"] == 2, "inactive instance")
        path = _path(row["loaded"])
        _require(path in paths, "unmeasured component")
        role = paths[path]
        config = row["configuration"]
        _require(isinstance(config, str) and config.strip() and
                 configs.setdefault(role, config) == config, "missing or mixed configuration")
        m = row["arm_from_part_mm"]
        _require(isinstance(m, list) and len(m) == 4, "invalid matrix")
        m = [_vec(line, 4) for line in m]
        _require(all(abs(m[i][j] - int(i == j)) <= 1e-9 for i, j in product(range(4), repeat=2)
                     if j != 3 or i == 3), "rotation or non-rigid placement")
        point = tuple(m[i][3] for i in range(3))
        if role == "spacer":
            key = _position(point[:2], sites, "spacer site mismatch")
            _require(key not in posts and _close(point[2], bottom), "duplicate or misplaced spacer")
            posts[key] = (name, point)
        else:
            z = top_z if role == "top" else 0
            _require(role not in positions and math.dist(point, (0, 0, z)) <= _TOL, "plate placement")
            positions[role] = point
    _require(len(positions) == 2 and len(posts) == 4, "wrong component counts")
    return positions["bottom"], positions["top"], posts


def check_support_measurements(*, width_mm: float, depth_mm: float, bottom_mm: float, top_mm: float,
                               height_mm: float, pitch_x_mm: float, pitch_y_mm: float,
                               bottom_hole_mm: float, top_hole_mm: float,
                               outer_mm: float, bore_mm: float, bottom: dict, top: dict, spacer: dict,
                               occurrences: list[dict]) -> dict:
    """Compare independent nominal dimensions to local solids and world transforms."""
    result = dict(passed=False, production_release=False, issues=[], sites=[])
    try:
        _require(all(_num(v) > 2 * _TOL for v in (width_mm, depth_mm, bottom_mm, top_mm, height_mm,
                     pitch_x_mm, pitch_y_mm, bottom_hole_mm, top_hole_mm, outer_mm, bore_mm)),
                 "invalid design dimensions")
        length = height_mm - bottom_mm - top_mm
        _require(length > _TOL and outer_mm > max(bore_mm, bottom_hole_mm, top_hole_mm), "no positive seat or length")
        _require(min(pitch_x_mm, pitch_y_mm) >= outer_mm and
                 min(width_mm - pitch_x_mm, depth_mm - pitch_y_mm) >= outer_mm, "spacer overlap or overhang")
        paths = {}
        hashes = {}
        for role, body in (("bottom", bottom), ("top", top), ("spacer", spacer)):
            path = _path(body["file"])
            _require(path not in paths and isinstance(body["hash"], str)
                     and re.fullmatch(r"[0-9a-fA-F]{64}", body["hash"]), "ambiguous path or missing hash")
            paths[path] = role
            hashes[role] = body["hash"]
        sites = list(product((-pitch_x_mm / 2, pitch_x_mm / 2), (-pitch_y_mm / 2, pitch_y_mm / 2)))
        low, high, posts = _placements(occurrences, paths, sites, bottom_mm, height_mm - top_mm)
        a0, a1, holes_a = _plate(bottom, width_mm, depth_mm, bottom_mm, bottom_hole_mm, sites)
        b0, b1, holes_b = _plate(top, width_mm, depth_mm, top_mm, top_hole_mm, sites)
        start, end, bore_center = _sleeve(spacer, length, outer_mm, bore_mm)
        height = high[2] + b1 - low[2] - a0
        _require(_close(height, height_mm), "assembled height mismatch")
        axes = {}
        for site in sites:
            name, p = posts[site]
            axes[site] = [(xy[0] + offset[0], xy[1] + offset[1])
                          for xy, offset in ((holes_a[site], low), (holes_b[site], high), (bore_center, p))]
            error = max(math.dist(x, y) for x, y in combinations(axes[site], 2))
            gaps = [p[2] + start - low[2] - a1, high[2] + b0 - p[2] - end]
            _require(all(math.dist(site, xy) <= _TOL for xy in axes[site]), f"{name}: absolute site mismatch")
            _require(error <= _TOL, f"{name}: axes do not coincide")
            _require(max(map(abs, gaps)) <= _TOL, f"{name}: support face gap or penetration")
            result["sites"].append(dict(instance=name, center_mm=axes[site][-1], axis_error_mm=error,
                                        bottom_gap_mm=gaps[0], top_gap_mm=gaps[1]))
        spacings = []
        for s, t in combinations(sites, 2):
            distances = [math.dist(x, y) for x, y in zip(axes[s], axes[t])]
            spacings.append(dict(instances=[posts[s][0], posts[t][0]], bottom_mm=distances[0],
                                 top_mm=distances[1], spacer_mm=distances[2]))
            _require(all(_close(v, math.dist(s, t)) for v in distances), "measured spacing mismatch")
        result.update(passed=True, height_mm=height, hashes=hashes, spacings=spacings)
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        result["issues"].append(str(exc))
    return result
