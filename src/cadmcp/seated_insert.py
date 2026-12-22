"""Measure a flat-bottom bore and a round-ended cylindrical insert in assembly mm.

The signed gap uses the actual contact disks. Projection is positive outside
the specified entry plane. This checks nominal geometry at one pose only.
"""
import math

from .ir.assembly import InsertSite
from .stepped_joint import _dot, _full_wall, _numbers, _unit, _walls


def _positive(x):
    _numbers([x], 1)
    if x <= 0:
        raise ValueError("expected a positive face dimension")
    return x


def _read(part, kind):
    """Reuse rigid transform and rim checks for both inside and outside faces."""
    matrix = part["transform_mm"]
    faces = part.get(kind, [])
    disks = part.get("disks", [])
    if not isinstance(faces, list) or not isinstance(disks, list):
        raise ValueError("expected face arrays")
    for face in faces:
        _positive(face["area_mm2"])
        _positive(face["radius_mm"])
        _unit(face["axis"])
        if not isinstance(face["circular_rims"], list):
            raise ValueError("expected circular rims")
        for rim in face["circular_rims"]:
            _positive(rim["radius_mm"])
            _unit(rim["axis"])
            _numbers(rim["center_mm"], 3)
    walls = list(_walls(dict(transform_mm=matrix, cylinders=faces)))

    def transform(v, weight):
        return _numbers([_dot(row, [*v, weight]) for row in matrix[:3]], 3)

    planes = []
    for i, disk in enumerate(disks):
        center = transform(_numbers(disk["center_mm"], 3), 1)
        normal = transform(_unit(disk["normal"]), 0)
        planes.append((i, center, normal, _positive(disk["diameter_mm"]), _positive(disk["area_mm2"])))
    return walls, planes


def _offset(point, site):
    delta = _numbers([x - y for x, y in zip(point, site.entry_mm)], 3)
    distance = _dot(delta, site.inward)
    radius = math.dist(delta, [distance * x for x in site.inward])
    return _numbers((distance, radius), 2)


def _wall(walls, site, label, tol, row):
    bore = label == "bore"
    dia = site.bore_diameter_mm if bore else site.insert_diameter_mm
    length = site.depth_mm - site.entry_chamfer_mm if bore else site.length_mm - 2 * site.end_round_mm
    aligned, exact = [], []
    for i, axes, diameters, ends, area in walls:
        _numbers(diameters, len(diameters))
        if any(min(math.dist(axis, site.inward), math.dist(axis, [-u for u in site.inward])) > 1e-7
               for axis in axes):
            continue
        offsets = [_offset(p, site) for p in ends]
        if any(radius > tol for _, radius in offsets):
            continue
        depths = [distance for distance, _ in offsets]
        lo, hi = min(depths), max(depths)
        issues = []
        if not _full_wall(diameters[0], ends, area):
            issues.append(label + "_incomplete")
        if any(abs(d - diameters[0]) > tol for d in diameters[1:]):
            issues.append(label + "_rim")
        if any(abs(d - dia) > tol for d in diameters):
            issues.append(label + "_diameter")
        if abs(hi - lo - length) > tol:
            issues.append(label + "_span")
        if bore and abs(lo - site.entry_chamfer_mm) > tol:
            issues.append("entry_chamfer")
        if bore and abs(hi - site.depth_mm) > tol:
            issues.append("bore_depth")
        candidate = (i, lo, hi, diameters[0], issues)
        aligned.append(candidate)
        if not issues:
            exact.append(candidate)
    # A uniquely identifiable but dimensionally incorrect wall is still
    # useful for diagnosing measured contact. Never pick a nearest candidate.
    choices = exact or aligned
    row["matches"][label] = [c[0] for c in choices]
    if len(choices) != 1:
        reason = "ambiguous" if choices else ("axis" if walls else "missing")
        row["issues"].append(f"{label}_{reason}")
        return None
    _, lo, hi, diameter, issues = choices[0]
    row["issues"].extend(issues)
    row[label + "_span_mm"] = [lo, hi]
    row[label + "_diameter_mm"] = diameter
    if label + "_incomplete" not in issues and label + "_rim" not in issues:
        return lo, hi, diameter
    return None


def _disk(disks, site, label, where, diameter, sign, tol, row):
    expected = [sign * x for x in site.inward]
    hits = []
    failures = set()
    for i, center, normal, d, area in disks:
        offset, radius = _offset(center, site)
        if abs(offset - where) > tol:
            continue
        if radius > tol:
            # Other pockets may share a depth. Prefer the on-axis diagnostics.
            failures.add("axis")
        elif math.dist(normal, expected) > 1e-7:
            failures.add("normal")
        elif abs(d - diameter) > tol:
            failures.add("diameter")
        elif not math.isclose(area, math.pi * (d / 2)**2, rel_tol=1e-6):
            failures.add("area")
        else:
            hits.append((i, offset, center, d))
    row["matches"][label] = [hit[0] for hit in hits]
    if len(hits) == 1:
        nominal = site.bore_diameter_mm if label == "bottom" else site.insert_diameter_mm - 2 * site.end_round_mm
        if abs(hits[0][3] - nominal) > tol:
            row["issues"].append(label + "_diameter")
        return hits[0][1:3]
    if len(failures) > 1:
        failures.discard("axis")
    reasons = ["ambiguous"] if hits else sorted(failures or {"missing"})
    row["issues"].extend(f"{label}_{reason}" for reason in reasons)
    return None


def _measure(site, seat, insert, tol):
    row = dict(seat=site.seat, insert=site.insert, entry_mm=list(site.entry_mm), inward=list(site.inward),
               gap_mm=None, projection_mm=None, matches={}, issues=[])
    bore = _wall(seat[0], site, "bore", tol, row)
    body = _wall(insert[0], site, "body", tol, row)
    bottom = contact = None
    if bore:
        bottom = _disk(seat[1], site, "bottom", bore[1], bore[2], -1, tol, row)
    if body:
        r = site.end_round_mm
        diameter = body[2] - 2 * r
        contact = _disk(insert[1], site, "contact", body[1] + r, diameter, 1, tol, row)
        outer = _disk(insert[1], site, "outer", body[0] - r, diameter, -1, tol, row)
        if outer is not None:
            row["projection_mm"] = -outer[0]
            if contact is not None and abs(contact[0] - outer[0] - site.length_mm) > tol:
                row["issues"].append("insert_length")
    if bottom is not None and contact is not None:
        gap = bottom[0] - contact[0]
        delta = [a - b for a, b in zip(bottom[1], contact[1])]
        # Two axes inside the nominal corridor may lie on opposite sides of it.
        eccentricity = math.dist(delta, [gap * x for x in site.inward])
        _numbers([gap, eccentricity], 2)
        row["eccentricity_mm"] = eccentricity
        if eccentricity > tol:
            row["issues"].append("joint_axis")
        else:
            row["gap_mm"] = gap
            if abs(gap) > tol:
                row["issues"].append("gap" if gap > 0 else "penetration")
    return row


def _status(issues):
    if not issues:
        return "matched"
    for suffix in ("ambiguous", "reused", "axis", "missing"):
        if any(i.endswith("_" + suffix) for i in issues):
            return "axis_mismatch" if suffix == "axis" else suffix
    return issues[0] if issues[0] in ("gap", "penetration") else "geometry_mismatch"


def check(data):
    """Match each site uniquely. Face indices refer to the original per-part arrays."""
    if not isinstance(data, dict) or not isinstance(data.get("parts"), dict):
        raise ValueError("expected measured parts")
    if not isinstance(data.get("sites"), list) or not data["sites"]:
        raise ValueError("expected at least one insert site")
    rows, cache, used = [], {}, {}

    def read(key, kind):
        if (key, kind) not in cache:
            cache[key, kind] = _read(data["parts"][key], kind)
        return cache[key, kind]

    try:
        tol = _positive(data.get("tolerance_mm", 1e-5))
        if tol > 1e-5:
            raise ValueError("insert comparison tolerance exceeds 1e-5 mm")
        for raw in data["sites"]:
            site = InsertSite.model_validate(raw)
            if 2 * tol >= min(site.depth_mm - site.entry_chamfer_mm, site.length_mm - 2 * site.end_round_mm,
                              site.insert_diameter_mm - 2 * site.end_round_mm):
                raise ValueError("tolerance exceeds usable dimensions")
            row = _measure(site, read(site.seat, "cylinders"), read(site.insert, "outer_cylinders"), tol)
            rows.append(row)
            for label, indices in row["matches"].items():
                if len(indices) != 1 or any(issue.startswith(label + "_") for issue in row["issues"]):
                    continue
                key = site.seat if label in ("bore", "bottom") else site.insert
                kind = label if label in ("bore", "body") else "disk"
                used.setdefault((key, kind, indices[0]), []).append((row, label))
    except (KeyError, TypeError, OverflowError, AttributeError) as exc:
        raise ValueError("invalid insert site or face evidence") from exc
    for refs in used.values():
        if len(refs) > 1:
            for row, label in refs:
                row["issues"].append(label + "_reused")
    for row in rows:
        row["status"] = _status(row["issues"])
    return dict(tolerance_mm=tol, matched=sum(r["status"] == "matched" for r in rows),
                total=len(rows), sites=rows)
