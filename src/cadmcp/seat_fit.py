"""Nominal and limit 2D fit of a cylinder shoulder and pilot in an open, rounded seat."""

import math


_REQUIRED = {
    "channel_width_mm", "root_radius_mm", "end_distance_mm", "shoulder_diameter_mm",
    "across_flats_mm", "bore_diameter_mm", "pilot_diameter_mm",
}
GUIDE_LIMITS = {"bore_min_mm", "pilot_max_mm"}
PROFILE_LIMITS = {
    "channel_width_min_mm": ("channel_width_mm", min),
    "end_distance_min_mm": ("end_distance_mm", min),
    "root_radius_max_mm": ("root_radius_mm", max),
    "shoulder_diameter_max_mm": ("shoulder_diameter_mm", max),
    "across_flats_max_mm": ("across_flats_mm", max),
}
_NONNEGATIVE = {"axial_offset_bound_mm", "root_radius_max_mm", "root_radius_mm", "offset_bound_mm", "rotation_bound_deg"}


_AXIAL_LENGTHS = {"channel_depth_mm", "flat_length_mm", "bore_length_mm", "pilot_length_mm"}
AXIAL_INPUTS = _AXIAL_LENGTHS | {"nut_span_mm", "axial_offset_bound_mm"}


def _axial_fit(p, shift):
    """The bore mouth is zero, positive toward the channel. The nut moves with the part."""
    if missing := _AXIAL_LENGTHS - p.keys():
        raise ValueError(f"missing axial dimensions: {', '.join(sorted(missing))}")
    depth, flat = p["channel_depth_mm"], p["flat_length_mm"]
    bore, pilot = p["bore_length_mm"], p["pilot_length_mm"]
    travel = p.get("axial_offset_bound_mm", 0.)
    lo, hi = shift - travel, shift + travel
    # The overlap of two intervals is the shorter length clipped by both
    # cross-end differences. Each difference is smallest at one travel limit.
    values = dict(
        shoulder_gap_min_mm=lo, shoulder_gap_max_mm=hi,
        flat_reach_margin_mm=lo + flat - depth,
        flat_overlap_min_mm=max(0., min(flat, depth, lo + flat, depth - hi)),
        pilot_overlap_min_mm=max(0., min(pilot, bore, lo + bore, pilot - hi)),
    )
    if "nut_span_mm" in p:
        slack = p["nut_span_mm"] - bore
        values.update(clamp_slack_mm=slack, nut_gap_min_mm=slack-hi, nut_gap_max_mm=slack-lo)
    if not all(map(math.isfinite, values.values())):
        raise ValueError("axial result outside numeric range")
    return values


def _dimension(name: str, value: object) -> float:
    if type(value) not in (int, float):
        raise ValueError(f"{name} must be a number")
    try:
        value = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} is outside the numeric range") from exc
    if not math.isfinite(value) or value < 0 or (value == 0 and name not in _NONNEGATIVE):
        constraint = "nonnegative" if name in _NONNEGATIVE else "positive"
        raise ValueError(f"{name} must be finite and {constraint}")
    if value and value / 2 == 0:
        raise ValueError(f"{name} is too small to resolve")
    return value


def _seat_pose(pose):
    """Compare the pilot shoulder and bore mouth in their common assembly frame."""
    from .stepped_joint import _dot, _numbers, _rigid_matrix, _unit

    required = {"seat_transform_mm", "bore_mouth_mm", "bore_axis", "wall_normal",
                "part_transform_mm", "pilot_shoulder_mm", "pilot_axis", "flat_normal"}
    if not isinstance(pose, dict) or pose.keys() != required:
        raise ValueError("pose requires " + ", ".join(sorted(required)))

    def frame(transform, point, axis, normal):
        matrix = pose[transform]
        if not isinstance(matrix, (list, tuple)):
            raise ValueError("pose requires rigid matrices")
        rows = _rigid_matrix(matrix)[:3]
        origin = _numbers(pose[point], 3)
        direction, side = _unit(pose[axis]), _unit(pose[normal])
        if abs(_dot(direction, side)) > 1e-8:
            raise ValueError("normal must be perpendicular to axis")

        def rotate(v):
            return [_dot(row[:3], v) for row in rows]

        return [x + row[3] for x, row in zip(rotate(origin), rows)], rotate(direction), rotate(side)

    try:
        mouth, axis, wall = frame("seat_transform_mm", "bore_mouth_mm", "bore_axis", "wall_normal")
        shoulder, pilot, flat = frame("part_transform_mm", "pilot_shoulder_mm", "pilot_axis", "flat_normal")
        if min(math.dist(axis, pilot), math.dist(axis, [-x for x in pilot])) > 1e-8:
            raise ValueError("tilted pilot requires a 3D fit check")
        delta = [a-b for a, b in zip(shoulder, mouth)]
        axial = _dot(axis, delta)
        offset = math.hypot(*(d-axial*n for d, n in zip(delta, axis)))
        cross = [wall[i-2]*flat[i-1] - wall[i-1]*flat[i-2] for i in range(3)]
        angle = math.degrees(math.atan2(math.hypot(*cross), abs(_dot(wall, flat))))
    except OverflowError as exc:
        raise ValueError("pose outside numeric range") from exc
    if not all(map(math.isfinite, (axial, offset, angle))):
        raise ValueError("pose outside numeric range")
    return dict(pose_offset_mm=offset, pose_angle_deg=angle, pose_axial_mm=axial)


def seat_fit(params: dict) -> dict:
    """Return signed gaps in mm for a centred shoulder with flats parallel to a +X slot.

    The shoulder is a disk clipped at ±across_flats_mm/2. The end wall is at
    -end_distance_mm relative to the bore and both roots are quarter circles.
    The pilot runs concentrically in a separate circular bore section.
    Negative nominal gaps indicate overrun. Subtracting the bound on the norm
    of a relative translation gives a conservative remaining gap. A negative
    bound alone cannot establish interference in the actual pose. Optional
    in-plane rotation is about the pilot axis. Optional axial spans use the bore mouth as zero.
    Tilt, undeclared deviations and preload require separate checks.
    """
    if not isinstance(params, dict):
        raise ValueError("seat_fit requires a dictionary of dimensions")
    if missing := _REQUIRED - params.keys():
        raise ValueError(f"missing dimensions: {', '.join(sorted(missing))}")
    if GUIDE_LIMITS & params.keys() and not GUIDE_LIMITS <= params.keys():
        raise ValueError("bore_min_mm and pilot_max_mm must be supplied together")
    profile_limits = PROFILE_LIMITS.keys() & params.keys()
    if profile_limits and (missing := PROFILE_LIMITS.keys() - profile_limits):
        raise ValueError(f"incomplete shoulder profile limits: {', '.join(sorted(missing))}")
    if params.keys() - _REQUIRED - AXIAL_INPUTS - GUIDE_LIMITS - profile_limits - {
            "offset_bound_mm", "rotation_bound_deg", "pose", "required_gap_mm"}:
        raise ValueError("unexpected seat_fit parameter")
    p = {key: _dimension(key, value) for key, value in params.items() if key != "pose"}
    extra = {}
    if "pose" in params:
        extra = _seat_pose(params["pose"])
        if p.get("rotation_bound_deg", 0.) > 90:
            raise ValueError("rotation_bound_deg must be between 0 and 90")
        p["rotation_bound_deg"] = min(90., extra["pose_angle_deg"] + p.get("rotation_bound_deg", 0.))
        p["offset_bound_mm"] = extra["pose_offset_mm"] + p.get("offset_bound_mm", 0.)
        extra.update(total_angle_deg=p["rotation_bound_deg"], total_offset_mm=p["offset_bound_mm"])
    if AXIAL_INPUTS & p.keys():
        extra.update(_axial_fit(p, extra.get("pose_axial_mm", 0.)))
    nominal = _section_fit(p)
    if profile_limits:
        # A smaller opening and a larger clipped disk bound all intermediate
        # profiles. Increasing the internal fillet removes usable corner area.
        if p["across_flats_max_mm"] > p["shoulder_diameter_max_mm"]:
            raise ValueError("across_flats_max_mm exceeds shoulder_diameter_max_mm")
        envelope = {key: bound(p[key], p[limit]) for limit, (key, bound) in PROFILE_LIMITS.items()}
        checked = _section_fit(p | envelope, roundoff=4 * max(map(math.ulp, envelope.values())))
        extra.update(checked_profile_dimensions=envelope,
                     checked_profile_gap_mm=checked.get("swept_profile_gap_mm", checked["profile_gap_mm"]),
                     checked_limiting=checked.get("checked_limiting", checked.get("swept_limiting", checked["limiting"])),
                     remaining_mm=checked["remaining_mm"])
        for key in ("contact_angle_deg", "max_total_angle_deg"):
            if key in checked:
                extra[key] = checked[key]
    result = nominal | extra
    if "required_gap_mm" in p:
        result["width_check"] = _channel_width(p | result.get("checked_profile_dimensions", {}), result)
    return result


def _rotated_reach(radius, flat, angle):
    x = math.sqrt(radius - flat) * math.sqrt(radius + flat)
    if angle >= math.degrees(math.atan2(x, flat)):
        return radius
    t = math.radians(angle)
    return min(radius, flat*math.cos(t) + x*math.sin(t))


def _meets_gap(gap, target):
    return gap > 0 and (gap >= target or math.isclose(gap, target, rel_tol=1e-13))


def _angle_limit(passes):
    """Nested swept profiles grow monotonically. Return the passing side of the bracket."""
    if not passes(0.):
        return None
    if passes(90.):
        return 90.
    lo, hi = 0., 90.
    for _ in range(64):
        mid = (lo + hi) / 2
        if mid == lo or mid == hi:
            break
        if passes(mid):
            lo = mid
        else:
            hi = mid
    return lo


def _channel_width(p, result):
    """Invert the rounded-slot profile. The width is a finished lower bound only."""
    target = p["required_gap_mm"]
    offset = p.get("offset_bound_mm", 0.)
    need = target + offset
    radius = p["shoulder_diameter_mm"] / 2
    end, root = p["end_distance_mm"], p["root_radius_mm"]
    radial = result.get("checked_radial_gap_mm", result["radial_gap_mm"])
    if not math.isfinite(need):
        raise ValueError("required clearance is outside the numeric range")
    # Numerical equality at a positive target is allowed, never at zero clearance.
    def meets(gap):
        return _meets_gap(gap, target)

    blockers = [key for key, gap in (("radial", radial-offset), ("end", end-radius-offset))
                if not meets(gap)]
    check = dict(required_gap_mm=target, met=meets(result["remaining_mm"]),
                 blockers=blockers, min_finished_width_mm=None)
    if blockers:
        return check

    y = _rotated_reach(radius, p["across_flats_mm"]/2, p.get("rotation_bound_deg", 0.))
    half = max(root, y + need)
    x = math.sqrt(radius - y) * math.sqrt(radius + y)
    # At the flat endpoint the root-centre distance must be <= root - need.
    # Solve for the required vertical coordinate of the root centre.
    dx = x - (end-root)
    if dx > 0 and root > need:
        effective = root - need
        dy = math.sqrt(max(0., effective-dx)) * math.sqrt(effective+dx)
        half = max(half, root + y - dy)
    width = 2 * half
    if not math.isfinite(width):
        raise ValueError("required slot width is outside the numeric range")
    # Cancellation near tangency can round a valid analytic bound down.
    # Recheck the actual forward model, including the separate pilot constraint.
    forward = {key: value for key, value in p.items() if key != "required_gap_mm"}

    def passes(candidate):
        return meets(_section_fit(dict(forward, channel_width_mm=candidate))["remaining_mm"])

    if not passes(width):
        lo = width
        width = math.nextafter(width, math.inf)
        if not math.isfinite(width) or not passes(width):
            # Beyond this upper bracket the root is clear of the entire shoulder.
            width = 2 * (root + radius + need)
            if not math.isfinite(width) or not passes(width):
                raise ValueError("cannot resolve the requested clearance numerically")
            for _ in range(64):
                mid = lo + (width-lo)/2
                if mid == lo or mid == width:
                    break
                if passes(mid):
                    width = mid
                else:
                    lo = mid
    check.update(min_finished_width_mm=width,
                 width_shortfall_mm=max(0., width - p["channel_width_mm"]))
    return check


def _section_fit(p, *, roundoff=0.):
    extra = {}
    half_width = p["channel_width_mm"] / 2
    end = p["end_distance_mm"]
    r = p["root_radius_mm"]
    radius = p["shoulder_diameter_mm"] / 2
    flat = p["across_flats_mm"] / 2
    if flat > radius:
        raise ValueError("across_flats_mm exceeds shoulder_diameter_mm")
    if r > min(half_width, end):
        raise ValueError("root_radius_mm exceeds half the channel width or the end distance")

    def centred(flat):
        gaps = {"side": half_width - flat, "end": end - radius}
        # Reflect the rear half so the root centre is (d,b) and consider y >= 0.
        # For x=sqrt(R²-y²) >= d and y >= b, squared distance from the centre
        # is R²+d²+b²-2(dx+by), convex in y. At y=b or x=d the gap is already
        # bounded below by the end or side gap. Only the end of the flat can
        # tighten that bound, and only if it lies in the root quadrant. For
        # d=0 the end gap already bounds the full circle. A sharp corner (r=0)
        # can still limit the signed gap if the flat overruns both walls.
        d, b = end - r, half_width - r
        if flat > b and 0 < d < radius:
            # Factoring avoids squaring large dimensions and cancellation near tangency.
            x = math.sqrt(radius - flat) * math.sqrt(radius + flat)
            if x > d:
                gaps["root"] = r - math.hypot(x - d, flat - b)
        profile = min(gaps.values())
        gaps["radial"] = (p["bore_diameter_mm"] - p["pilot_diameter_mm"]) / 2
        limiting = min(gaps, key=gaps.get)
        minimum = gaps[limiting]
        return gaps, profile, limiting, minimum

    gaps, profile, limiting, minimum = centred(flat)
    offset = p.get("offset_bound_mm", 0.)
    radial = gaps["radial"]
    if "bore_min_mm" in p:
        finished = (p["bore_min_mm"] - p["pilot_max_mm"]) / 2
        # A favourable finished size must not hide a nominal clash.
        radial = min(radial, finished)
        extra.update(finished_radial_gap_mm=finished, checked_radial_gap_mm=radial)
        # At contact decimal diameters can leave a positive rounding residue.
        active = GUIDE_LIMITS if finished <= gaps["radial"] else {"bore_diameter_mm", "pilot_diameter_mm"}
        if abs(radial - offset) <= 4 * max(math.ulp(p[k]) for k in active):
            radial = offset
    def envelope(deg):
        # The convex hull of the sweep is the disk clipped by the rotated
        # flat endpoint. The receiving slot is convex.
        return centred(_rotated_reach(radius, flat, deg))

    if "required_gap_mm" in p:
        def passes(deg):
            gap = min(envelope(deg)[1], radial) - offset
            return gap > roundoff and _meets_gap(gap, p["required_gap_mm"])

        extra["max_total_angle_deg"] = _angle_limit(passes)

    if "rotation_bound_deg" in p:
        angle = p["rotation_bound_deg"]
        if angle > 90:
            raise ValueError("rotation_bound_deg must be between 0 and 90")
        x = math.sqrt(radius - flat) * math.sqrt(radius + flat)
        saturation = math.degrees(math.atan2(x, flat))

        rotated, swept, constraint, worst = envelope(angle)
        contact = None
        if min(minimum, radial) <= offset + roundoff:
            contact = 0.
        elif envelope(90.)[3] <= offset + roundoff:
            lo, hi = 0., saturation
            for _ in range(60):
                mid = (lo + hi) / 2
                if envelope(mid)[3] > offset + roundoff:
                    lo = mid
                else:
                    hi = mid
            contact = hi
        extra.update(swept_side_gap_mm=rotated["side"], swept_profile_gap_mm=swept,
                     swept_min_gap_mm=worst, swept_limiting=constraint, contact_angle_deg=contact)
    profile_bound = extra.get("swept_profile_gap_mm", profile)
    remaining = min(profile_bound, radial) - offset
    if 0 < remaining <= roundoff:
        remaining = 0.
    if "bore_min_mm" in p:
        extra["checked_limiting"] = "radial" if radial <= profile_bound else extra.get("swept_limiting", limiting)
    if not math.isfinite(remaining):
        raise ValueError("remaining gap is outside the numeric range")
    return dict(side_gap_mm=gaps["side"], end_gap_mm=gaps["end"], profile_gap_mm=profile,
                radial_gap_mm=gaps["radial"], min_gap_mm=minimum, remaining_mm=remaining,
                limiting=limiting, **extra)
