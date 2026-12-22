"""Check cylindrical spans at counterbored or plain mounting sites (mm).

Use measured bore faces in part coordinates and rigid part-to-assembly poses.
Entry and inward direction are in assembly coordinates. This compares geometry
only. It does not infer threads, fastener suitability or joint strength.
"""
import math


def _numbers(values, size):
    if (not isinstance(values, (list, tuple)) or len(values) != size
            or any(type(x) not in (float, int) or not math.isfinite(x) for x in values)):
        raise ValueError(f"expected {size} finite numbers")
    return values


def _unit(v):
    if abs(math.hypot(*_numbers(v, 3)) - 1) > 1e-8:
        raise ValueError("expected a unit axis")
    return v


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def _rigid_matrix(m):
    if len(m) != 4 or list(_numbers(m[3], 4)) != [0, 0, 0, 1]:
        raise ValueError("expected a homogeneous transform")
    a, b, c = [_unit(_numbers(row, 4)[:3]) for row in m[:3]]
    cross = [a[i-2] * b[i-1] - a[i-1] * b[i-2] for i in range(3)]
    if abs(_dot(a, b)) > 1e-8 or math.dist(cross, c) > 1e-8:
        raise ValueError("expected a proper rigid transform")
    return m


def _walls(part):
    m = _rigid_matrix(part["transform_mm"])

    def transform(v, w):
        return [_dot(row, [*_numbers(v, 3), w]) for row in m[:3]]

    for i, face in enumerate(part["cylinders"]):
        rims = face["circular_rims"]
        if len(rims) < 2:
            continue
        axes = [transform(_unit(item["axis"]), 0) for item in (face, *rims)]
        diameters = [2 * r for r in _numbers([item["radius_mm"] for item in (face, *rims)], len(rims) + 1)]
        if min(diameters) <= 0:
            raise ValueError("expected positive radii")
        ends = [transform(rim["center_mm"], 1) for rim in rims]
        area, = _numbers([face["area_mm2"]], 1)
        if area > 0:
            yield i, axes, diameters, ends, area


def _full_wall(diameter, ends, area):
    # Two circular arcs can also bound a partial cylinder. Require a full wall.
    return len(ends) == 2 and math.isclose(area, math.pi * diameter * math.dist(*ends), rel_tol=1e-6)


def _faces(part):
    for i, axes, diameters, ends, area in _walls(part):
        if _full_wall(diameters[0], ends, area):
            yield i, axes, diameters, ends


def _diagnose(index, diameter, ends, area, entry, direction, start, end, tol):
    """Report coaxial rejected faces only. Distances are signed from the joint plane."""
    offsets = []
    for p in ends:
        delta = [a - b for a, b in zip(p, entry)]
        offset = _dot(delta, direction)
        if math.dist(delta, [offset * u for u in direction]) > tol:
            return None
        offsets.append(offset)
    offsets.sort()
    lo, hi = offsets[0], offsets[-1]
    if min(hi, end) - max(lo, start) <= tol:
        return None
    envelope = math.pi * diameter * (hi - lo)
    reasons = []
    if len(ends) != 2:
        reasons.append("extra_rims")
    if not math.isclose(area, envelope, rel_tol=1e-6):
        reasons.append("wall_area")
    if abs(start - lo) > tol or abs(end - hi) > tol:
        reasons.append("axial_span")
    return dict(face=index, reasons=reasons or ["endpoint_offset"], expected_offsets_mm=[start, end],
                rim_offsets_mm=offsets, diameter_mm=diameter, area_mm2=area, envelope_area_mm2=envelope)


class _WallIndex:
    """Limit repeated axis-aligned queries to nearby bores without filtering on depth."""

    def __init__(self, part, tol):
        self.walls = list(_walls(part))
        self.cell = max(1., 2 * tol)
        self.grids = {}

    def nearby(self, entry, direction):
        if len(self.walls) < 32 or direction.count(0) != 2:
            return self.walls
        # Both a match and a diagnostic require every rim centre to lie
        # within tolerance of the line. Index just the first rim, in the
        # transverse plane, so recessed and interrupted mouths remain visible.
        a, b = (k for k, v in enumerate(direction) if v == 0)
        if (a, b) not in self.grids:
            grid = {}
            for wall in self.walls:
                p = wall[3][0]
                key = math.floor(p[a] / self.cell), math.floor(p[b] / self.cell)
                grid.setdefault(key, []).append(wall)
            self.grids[a, b] = grid
        grid = self.grids[a, b]
        x, y = math.floor(entry[a] / self.cell), math.floor(entry[b] / self.cell)
        return sorted((wall for i in (x-1, x, x+1) for j in (y-1, y, y+1)
                       for wall in grid.get((i, j), ())), key=lambda wall: wall[0])


def _groove_inputs(part, site):
    # _walls already verified this is a proper rigid transform.
    m = part["transform_mm"]

    def local(v):
        return [sum(m[i][j] * v[i] for i in range(3)) for j in range(3)]

    groove = site.clearance_groove
    return dict(center=local([x - m[i][3] for i, x in enumerate(site.entry_mm)]),
                inward=local(site.inward), offset=local(groove.offset_mm),
                radius=groove.radius_mm, bore_radius=site.clearance_diameter_mm / 2, web=site.web_mm)


def check(data):
    """Require one unique face per span. Indices refer to the supplied face arrays."""
    tol, = _numbers([data.get("tolerance_mm", 0.01)], 1)
    if tol <= 0 or not data["sites"]:
        raise ValueError("expected a positive comparison tolerance and at least one site")
    parts = {key: _WallIndex(part, tol) for key, part in data["parts"].items()}
    rows = []
    used = {}
    for site in data["sites"]:
        tap, plate = site["tap"], site["plate"]
        entry = _numbers(site["entry_mm"], 3)
        direction = _unit(site["inward"])
        dims = _numbers([site[key + "_mm"] for key in (
            "drill_diameter", "drill_depth", "clearance_diameter", "web")], 4)
        drill, depth, clearance, web = dims
        if tap == plate or min(dims) <= 2 * tol or drill >= clearance:
            raise ValueError("invalid parts, dimensions or tolerance")
        profile = None
        wall_start = 0.
        if site.get("drill_profile") is not None:
            from .drill_profile import check_drill_profile
            from .ir.assembly import MountingSite

            declared = MountingSite.model_validate(site)
            profile = check_drill_profile(data["parts"][tap], site, tol)
            wall_start = declared.drill_profile.entrance_depth_mm
        spans = [("drill", tap, drill, wall_start, depth), ("clearance", plate, clearance, -web, 0)]
        kind = site.get("hole_type", "counterbore")
        if kind == "plain":
            if site.get("seat_diameter_mm") is not None or site.get("seat_depth_mm") is not None:
                raise ValueError("plain mounting site must not specify a counterbore")
        elif kind == "counterbore":
            seat, recess = _numbers([site.get("seat_diameter_mm"), site.get("seat_depth_mm")], 2)
            if seat <= clearance or recess <= 2 * tol:
                raise ValueError("invalid counterbore dimensions or tolerance")
            spans.append(("seat", plate, seat, -web - recess, -web))
        else:
            raise ValueError("unknown mounting hole type")

        def point(distance):
            return [x + distance * u for x, u in zip(entry, direction)]

        row = dict(entry_mm=entry, tap=tap, plate=plate, matches={}, issues=[])
        groove = None
        if site.get("clearance_groove") is not None:
            from .counterbore import _annuli, matching_shoulders
            from .grooved_wall import verify_grooved_wall
            from .ir.assembly import MountingSite

            declared = MountingSite.model_validate(site)
            part = data["parts"][plate]
            groove = _groove_inputs(part, declared)
            _, rings = matching_shoulders(declared, _annuli(part) if "annuli" in part else (), tol)
            row["clearance_groove"] = dict(basis=declared.clearance_groove.basis,
                                            shoulders=[r["face"] for r in rings], rejected=[])
            if len(rings) != 1:
                row["issues"].append("ambiguous_annulus" if rings else "annulus_not_verified")
            for ring in rings:
                used.setdefault((plate, "annulus", ring["face"]), []).append((row, "annulus"))
        if profile is not None:
            row["drill_profile"] = profile
            row["issues"].extend(profile["issues"])
            for name, indices in profile["matches"].items():
                kind = "disk" if name == "bottom_disk" else "cone"
                for index in indices:
                    used.setdefault((tap, kind, index), []).append((row, name))
        for label, key, diameter, start, end in spans:
            hits = []
            candidates = []
            profiled = label == "drill" and profile is not None
            eps = profile["tolerance_mm"] if profiled else tol
            for index, axes, diameters, ends, area in parts[key].nearby(entry, direction):
                if any(abs(d - diameter) > eps for d in diameters):
                    continue
                if any(abs(abs(_dot(axis, direction)) - 1) > 1e-8 for axis in axes):
                    continue
                if profiled and any(min(math.dist(axis, direction), math.dist(axis, [-x for x in direction])) > 1e-7
                                    for axis in axes):
                    continue
                aligned = len(ends) == 2 and any(
                    math.dist(p, point(start)) <= eps and math.dist(q, point(end)) <= eps
                    for p, q in (ends, ends[::-1]))
                if aligned and label == "clearance" and groove is not None:
                    reason = verify_grooved_wall(part["cylinders"][index], **groove)
                    if reason is None:
                        hits.append(index)
                    else:
                        row["clearance_groove"]["rejected"].append(dict(face=index, reason=reason))
                        candidates.append((index, diameters[0], ends, area))
                elif aligned and _full_wall(diameters[0], ends, area):
                    hits.append(index)
                elif not hits:
                    candidates.append((index, diameters[0], ends, area))
            row["matches"][label] = hits
            if label == "clearance" and groove is not None and hits and row["clearance_groove"]["rejected"]:
                row["issues"].append("clearance_conflict")
            if len(hits) != 1:
                row["issues"].append(label + ("_ambiguous" if hits else "_missing"))
            if not hits:
                rejected = [_diagnose(*wall, entry, direction, start, end, eps) for wall in candidates]
                if details := [r for r in rejected if r is not None]:
                    row.setdefault("rejected_walls", {})[label] = details
            for index in hits:
                used.setdefault((key, index), []).append((row, label))
        rows.append(row)

    for refs in used.values():
        if len(refs) > 1:
            for row, label in refs:
                row["issues"].append(label + "_reused")
    matched = sum(not row["issues"] for row in rows)
    return dict(tolerance_mm=tol, matched=matched, total=len(rows), sites=rows)
