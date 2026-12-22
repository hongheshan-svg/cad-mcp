"""Compare one measured interference with coaxial, piecewise conical geometry."""

import math
from fractions import Fraction

from pydantic import BaseModel, ConfigDict, Field


class AxialJoint(BaseModel):
    """Independent world placement and nominal profiles for two native occurrences."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, revalidate_instances="always")

    outer: str = Field(min_length=1)
    bore: str = Field(min_length=1)
    basis: str = Field(pattern=r"\S")
    origin_mm: list[float] = Field(min_length=3, max_length=3)
    axis: list[float] = Field(min_length=3, max_length=3)
    outer_profile_mm: list[list[float]] = Field(min_length=2)
    bore_profile_mm: list[list[float]] = Field(min_length=2)


def compare_axial_overlaps(report, joints):
    """Compare supplied evidence without dropping unexpected or split collisions."""
    if (not isinstance(report, dict) or report.get("ok") is not True or report.get("method") != "exact"
            or report.get("placeholder_instances") or report.get("partial_occurrence_paths")
            or report.get("unconfirmed_interferences") != []
            or not isinstance(report.get("interferences"), list) or type(report.get("count")) is not int
            or report["count"] != len(report["interferences"])):
        raise ValueError("a complete exact report with no unconfirmed interferences is required")
    if not isinstance(joints, list) or not joints:
        raise ValueError("at least one independent joint is required")

    def pair(names):
        if (not isinstance(names, list) or len(names) != 2
                or any(not isinstance(s, str) or not s or s != s.strip() for s in names)
                or names[0].casefold() == names[1].casefold()):
            raise ValueError("use two distinct complete occurrence names")
        return tuple(sorted(names))

    grouped = {}
    for index, hit in enumerate(report["interferences"]):
        if not isinstance(hit, dict) or "component_paths" in hit:
            raise ValueError("numeric component paths are not supported by name matching")
        grouped.setdefault(pair(hit.get("components")), []).append(index)
    seen, rows, accounted = set(), [], set()
    for raw in joints:
        joint = AxialJoint.model_validate(raw)
        key = pair([joint.outer, joint.bore])
        if key in seen:
            raise ValueError("duplicate joint for one occurrence pair")
        seen.add(key)
        indices = grouped.get(key, [])
        hit = report["interferences"][indices[0]] if len(indices) == 1 else None
        result = check_axial_overlap(measured=hit, **joint.model_dump(exclude={"basis", "outer", "bore"}))
        if result["matched"]:
            accounted.update(indices)
        reason = ("missing" if not indices else "multiple" if len(indices) > 1 else
                  "consistent" if result["matched"] else "mismatch")
        rows.append(dict(joint=joint.model_dump(), indices=indices, reason=reason, **result))
    return dict(status="hold", production_release=False, comparisons=rows, consistent=len(accounted),
                total=len(rows), unmatched_indices=sorted(set(range(report["count"])) - accounted),
                interference_count=report["count"])


def _number(value, name):
    if type(value) not in (int, float):
        raise ValueError(f"{name} requires real numbers")
    try:
        n = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} is outside the numeric range") from exc
    if not math.isfinite(n):
        raise ValueError(f"{name} must be finite")
    return n


def _vector(values, size, name):
    if not isinstance(values, (list, tuple)) or len(values) != size:
        raise ValueError(f"{name} needs {size} numbers")
    return [_number(v, name) for v in values]


def _profile(points, name):
    if not isinstance(points, (list, tuple)) or len(points) < 2:
        raise ValueError(f"{name} requires at least two stations")
    rows = [_vector(p, 2, name) for p in points]
    for i, (u, radius) in enumerate(rows):
        if radius < 0 or (i and u < rows[i-1][0]):
            raise ValueError(f"{name} requires increasing stations and nonnegative radii")
        if i and u == rows[i-1][0]:
            if i == 1 or i == len(rows)-1 or rows[i-2][0] == u or radius == rows[i-1][1]:
                raise ValueError(f"{name} permits only a single jump at an interior station")
    # Split on the supplied decimal stations exactly. Otherwise adding a
    # redundant knot to a coincident taper can create a spurious thin annulus.
    knots = [(Fraction(str(u)), Fraction(str(r))) for u, r in rows]
    return [(a, b) for a, b in zip(knots, knots[1:]) if a[0] < b[0]]


def _measurement(row):
    if not isinstance(row, dict) or row.keys() - {"components", "component_paths", "location", "volume_mm3"}:
        raise ValueError("expected a single measured interference")
    names = row.get("components")
    if (not isinstance(names, list) or len(names) != 2
            or any(not isinstance(n, str) or not n.strip() for n in names)):
        raise ValueError("two component names required")
    if "component_paths" in row:
        paths = row["component_paths"]
        if (not isinstance(paths, list) or len(paths) != 2 or paths[0] == paths[1]
                or any(not isinstance(p, list) or not p or any(type(n) is not int or n < 0 for n in p)
                       for p in paths)):
            raise ValueError("two distinct occurrence paths required")
    elif names[0].strip() == names[1].strip():
        raise ValueError("indistinguishable component names")
    loc = row.get("location")
    if not isinstance(loc, dict) or loc.keys() != {"centroid_mm", "body_box_mm"}:
        raise ValueError("measured location requires centroid_mm and body_box_mm")
    v = _number(row.get("volume_mm3"), "volume_mm3")
    center = _vector(loc["centroid_mm"], 3, "centroid_mm")
    box = _vector(loc["body_box_mm"], 6, "body_box_mm")
    if v <= 0 or any(lo >= hi or not lo <= c <= hi for lo, c, hi in zip(box[:3], center, box[3:])):
        raise ValueError("invalid measured volume, centroid or bounds")
    return v, center, box


def _radius(span, u):
    (a, r), (b, s) = span
    if u == a or u == b:
        return r if u == a else s
    t = (u-a) / (b-a)
    return (1-t)*r + t*s


def _pieces(outer, bore):
    """Sweep the common domain and clip each interval at any radius crossing."""
    i = j = 0
    while i < len(outer) and j < len(bore):
        pin, hole = outer[i], bore[j]
        start = max(pin[0][0], hole[0][0])
        end = min(pin[1][0], hole[1][0])
        i += pin[1][0] <= hole[1][0]
        j += hole[1][0] <= pin[1][0]
        if start >= end:
            continue
        r, s = _radius(pin, start), _radius(pin, end)
        p, q = _radius(hole, start), _radius(hole, end)
        left, right = r-p, s-q
        if max(left, right) <= 0:
            continue
        if min(left, right) < 0:
            t = left / (left-right)
            cross = (1-t)*start + t*end
            radius = (1-t)*r + t*s
            if left < 0:
                start, r, p = cross, radius, radius
            else:
                end, s, q = cross, radius, radius

        start, end, r, s, p, q = map(float, (start, end, r, s, p, q))
        # Integrate pi*(R-r)*(R+r) and its first axial moment exactly.
        # Factoring the difference of squares preserves thin annuli.
        a = (r-p)*(r+p)
        b = (r-p)*(s+q) + (s-q)*(r+p)
        c = (s-q)*(s+q)
        weight = 2*a + b + 2*c
        volume = _number(math.pi*(end-start)*weight/6, "segment volume")
        if volume <= 0:
            raise ValueError("segment volume below numeric resolution")
        fraction = ((a+b+3*c) / weight) / 2
        center = (1-fraction)*start + fraction*end
        if not start < center < end:
            raise ValueError("segment centroid below numeric resolution")
        yield dict(u_mm=[start, end], outer_radii_mm=[r, s], bore_radii_mm=[p, q],
                   volume_mm3=volume, centroid_u_mm=center)


def _expected(origin, axis, pieces):
    if not pieces:
        return dict(volume_mm3=0., centroid_mm=None, body_box_mm=None)
    try:
        volume = math.fsum(p["volume_mm3"] for p in pieces)
        u = math.fsum(p["centroid_u_mm"]*(p["volume_mm3"]/volume) for p in pieces)
    except OverflowError as exc:
        raise ValueError("overlap outside numeric range") from exc
    center, low, high = [], [], []
    for k, (base, direction) in enumerate(zip(origin, axis)):
        # A projected circular rim has half-width r*sqrt(1-direction**2).
        # Both extrema are affine over a span, including an oblique cone.
        factor = math.hypot(axis[k-1], axis[k-2])
        ends = [(base+direction*x, factor*r) for p in pieces
                for x, r in zip(p["u_mm"], p["outer_radii_mm"])]
        center.append(_number(base + direction*u, "centroid"))
        low.append(_number(min(x-r for x, r in ends), "lower bound"))
        high.append(_number(max(x+r for x, r in ends), "upper bound"))
        if not low[-1] < center[-1] < high[-1]:
            raise ValueError("overlap bounds below numeric resolution")
    return dict(volume_mm3=volume, centroid_mm=center, body_box_mm=low+high)


def check_axial_overlap(*, origin_mm, axis, outer_profile_mm, bore_profile_mm,
                        measured=None, tolerance_mm=1e-5, tolerance_mm3=1e-5) -> dict:
    """Predict nominal overlap and optionally compare one exact interference row.

    Each [u, radius] point is in mm, measured from origin_mm along the normalized
    axis. Two distinct radii at one interior u describe a step. Only the common
    axial interval is modeled. Material fills the pin and surrounds the bore
    throughout that interval. No eccentricity, interrupted walls or threads.

    Absolute differences use the supplied tolerances per coordinate and volume.
    The caller must establish the component pair, configuration, axis and source
    of the measurement independently. A match never approves an interference.
    """
    origin = _vector(origin_mm, 3, "origin_mm")
    direction = _vector(axis, 3, "axis")
    scale = max(map(abs, direction))
    if not scale:
        raise ValueError("axis cannot be zero")
    direction = [v/scale for v in direction]
    length = math.hypot(*direction)
    direction = [v/length for v in direction]
    linear = _number(tolerance_mm, "tolerance_mm")
    cubic = _number(tolerance_mm3, "tolerance_mm3")
    if min(linear, cubic) < 0:
        raise ValueError("comparison tolerances cannot be negative")
    outer = _profile(outer_profile_mm, "outer_profile_mm")
    bore = _profile(bore_profile_mm, "bore_profile_mm")
    pieces = list(_pieces(outer, bore))
    prediction = _expected(origin, direction, pieces)
    # A zero-width neck or disjoint annuli cannot be checked as one solid.
    regions = int(bool(pieces))
    for a, b in zip(pieces, pieces[1:]):
        if (a["u_mm"][1] != b["u_mm"][0]
                or max(a["bore_radii_mm"][1], b["bore_radii_mm"][0])
                >= min(a["outer_radii_mm"][1], b["outer_radii_mm"][0])):
            regions += 1
    result = dict(matched=False, production_release=False, expected=prediction,
                  segments=pieces, regions=regions, differences=None,
                  tolerance_mm=linear, tolerance_mm3=cubic)
    if measured is None:
        return result
    volume, center, box = _measurement(measured)
    if regions != 1:
        return result
    dv = abs(prediction["volume_mm3"]-volume)
    dc = [_number(abs(x-y), "centroid difference") for x, y in zip(prediction["centroid_mm"], center)]
    db = [_number(abs(x-y), "bounds difference") for x, y in zip(prediction["body_box_mm"], box)]
    result["differences"] = dict(volume_mm3=dv, centroid_mm=dc, body_box_mm=db)
    result["matched"] = dv <= cubic and max(*dc, *db) <= linear
    return result


class LocalProfile(BaseModel):
    model_config = AxialJoint.model_config

    instance: str = Field(pattern=r"\S")
    origin_mm: list[float] = Field(min_length=3, max_length=3)
    axis: list[float] = Field(min_length=3, max_length=3)
    profile_mm: list[list[float]] = Field(min_length=2)


class LocalJoint(BaseModel):
    model_config = AxialJoint.model_config

    basis: str = Field(pattern=r"\S")
    outer: LocalProfile
    bore: LocalProfile


class LocalAxialStudy(BaseModel):
    model_config = AxialJoint.model_config

    poses_mm: dict[str, list[list[float]]]
    joints: list[LocalJoint] = Field(min_length=1)


def compare_local_axial_overlaps(report, study: LocalAxialStudy):
    """Resolve both profiles from their own occurrence, independent of the measured overlap."""
    from .ir.assembly_resolve import apply
    from .stepped_joint import _dot, _rigid_matrix, _unit

    study = LocalAxialStudy.model_validate(study)
    matrices = {name: _rigid_matrix(pose) for name, pose in study.poses_mm.items()}

    def frame(profile):
        if profile.instance not in matrices:
            raise ValueError(f"missing occurrence transform for {profile.instance}")
        matrix = matrices[profile.instance]
        _profile(profile.profile_mm, profile.instance)
        origin = apply(matrix, tuple(profile.origin_mm))
        local_axis = _unit(profile.axis)
        axis = [_dot(row[:3], local_axis) for row in matrix[:3]]
        return origin, [v / math.hypot(*axis) for v in axis]

    resolved, alignments = [], []
    for joint in study.joints:
        origin, axis = frame(joint.outer)
        point, direction = frame(joint.bore)
        sign = 1 if _dot(axis, direction) >= 0 else -1
        residual = math.dist(axis, [sign * v for v in direction])
        delta = [b-a for a, b in zip(origin, point, strict=True)]
        shift = _number(_dot(delta, axis), "origin offset")
        transverse = _number(math.dist(delta, [shift*v for v in axis]), "axis offset")
        extent = max(abs(u) for u, _ in joint.bore.profile_mm)
        if residual > 1e-8 or transverse + extent * residual > 1e-7:
            raise ValueError(f"{joint.outer.instance} and {joint.bore.instance} are not coaxial")
        # Reversing the stations must also reverse both sides of an internal step.
        rows = joint.bore.profile_mm[::sign]
        bore = [[float(Fraction(str(shift)) + sign * Fraction(str(u))), r] for u, r in rows]
        resolved.append(AxialJoint(outer=joint.outer.instance, bore=joint.bore.instance, basis=joint.basis,
                                   origin_mm=list(origin), axis=axis,
                                   outer_profile_mm=joint.outer.profile_mm, bore_profile_mm=bore))
        alignments.append(dict(bore_direction=sign, axial_shift_mm=shift, axis_offset_mm=transverse,
                               direction_residual=residual))
    result = compare_axial_overlaps(report, resolved)
    for row, alignment in zip(result["comparisons"], alignments, strict=True):
        row["alignment"] = alignment
    return result
