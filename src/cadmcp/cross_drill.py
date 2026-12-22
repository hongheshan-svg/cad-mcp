"""Nominal separation of a finite Z cylinder and a perpendicular blind drill.

The axes are (a,b,z) and (x,0,0) respectively. Depth excludes the conical tip.
Each convex piece is checked independently against the specified Z interval.
The major thread diameter describes an envelope, not the actual helical cut.
"""
from __future__ import annotations

import math


def _section(dx, b, h, radius, seat):
    """Vector from a point on the X section disk to its closest point on the seat."""
    # Reflect Y and Z so the nearest target is in the first quadrant. On the
    # disk, y=min(b,r*cos(t)), z=min(h,r*sin(t)) spans the Pareto boundary.
    # Both residuals are nonnegative convex functions of t on [0, pi/2].
    lo, hi = 0., math.pi / 2
    for _ in range(54):
        t = (lo + hi) / 2
        c, s = math.cos(t), math.sin(t)
        dy, dz = max(0., b - radius * c), max(0., h - radius * s)
        rho = math.hypot(dx, dy)
        factor = (rho - seat) / rho if rho > seat else 0.
        ny = dy * factor
        if ny * s < dz * c:  # derivative of squared distance, up to a positive factor
            lo = t
        else:
            hi = t
    return dx * factor, ny, dz


def _piece(a, b, h, seat, x0, x1, r0, r1, guard):
    """Bracket the true distance using feasible points and separating planes."""
    # Radius is constant or decreases linearly. The distance between a section
    # disk and the seat is convex in x (partial minimisation over convex solids).
    lo, hi = x0, x1
    lower, upper = 0., math.inf
    for _ in range(56):
        x = (lo + hi) / 2 if r1 != r0 else min(max(a, x0), x1)
        radius = r1 + (r0 - r1) * ((x1 - x) / (x1 - x0))
        dx = a - x
        # Strict overlap of the two Y chords proves an interior intersection
        # by continuity, even if the chosen section lies at a cylinder end.
        if radius > h + guard and seat > abs(dx) + guard:
            side_chord = math.sqrt((radius - guard)**2 - h**2)
            top_chord = math.sqrt((seat - guard)**2 - dx**2)
            if side_chord + top_chord > b + guard:
                return dict(status="intersecting", gap_mm=0., upper_mm=0.)
        nx, ny, nz = _section(dx, b, h, radius, seat)
        distance = math.hypot(nx, ny, nz)
        upper = min(upper, distance + guard)
        if distance <= guard:
            break
        nx, ny, nz = nx / distance, ny / distance, nz / distance
        # Any unit direction gives a valid lower bound, even if the search
        # stops early. The extremum on a tapered solid is at one of its ends.
        radial = math.hypot(ny, nz)
        at_start, at_end = x0 * nx + r0 * radial, x1 * nx + r1 * radial
        plane = a * nx + b * ny + h * nz - seat * math.hypot(nx, ny)
        lower = max(lower, plane - max(at_start, at_end) - guard)
        if r0 == r1 or upper - lower <= 3 * guard:
            break
        if at_end > at_start:
            lo = x
        else:
            hi = x
    return dict(status="separated" if lower > 0 else "unresolved", gap_mm=lower, upper_mm=upper)


def check_cross_drill(*, a_mm, b_mm, floor_mm, top_mm, top_diameter_mm, drill_diameter_mm,
                      drill_depth_mm, point_angle_deg, thread_diameter_mm=None, thread_depth_mm=None) -> dict:
    """Return unsigned wall lower and upper bounds in mm. Tangency stays unresolved.

    Supply a single cylindrical interval, e.g. the counterbore or its pilot.
    Coordinates are relative to the side entry. No manufacturing tolerance,
    tap lead, chamfer, thread strength or neighbouring cuts are inferred.
    """
    threaded = thread_diameter_mm is not None or thread_depth_mm is not None
    values = [a_mm, b_mm, floor_mm, top_mm, top_diameter_mm, drill_diameter_mm,
              drill_depth_mm, point_angle_deg]
    if threaded:
        values.extend((thread_diameter_mm, thread_depth_mm))
    if not all(type(v) in (float, int) and abs(v) < 1e150 for v in values):
        raise ValueError("expected finite coordinates and dimensions")
    if (top_mm <= floor_mm or min(top_diameter_mm, drill_diameter_mm, drill_depth_mm) <= 0
            or not 0 < point_angle_deg < 180):
        raise ValueError("invalid top interval, drill size, depth or included point angle")
    if threaded and (thread_diameter_mm < drill_diameter_mm or not 0 < thread_depth_mm <= drill_depth_mm):
        raise ValueError("invalid nominal thread envelope or thread depth")
    radius = drill_diameter_mm / 2
    slope = math.tan(math.radians(point_angle_deg) / 2)
    tip = radius / slope if slope else math.inf
    end = drill_depth_mm + tip
    if not drill_depth_mm < end < 1e150:
        raise ValueError("drill tip outside numeric range")
    guard = 256 * math.ulp(max(1., end, *(abs(v) for v in values)))
    common = (a_mm, abs(b_mm), max(0., floor_mm, -top_mm), top_diameter_mm / 2)
    checks = dict(drill=_piece(*common, 0., drill_depth_mm, radius, radius, guard),
                  tip=_piece(*common, drill_depth_mm, end, radius, 0., guard))
    if threaded:
        r = thread_diameter_mm / 2
        checks["thread"] = _piece(*common, 0., thread_depth_mm, r, r, guard)
    limiting = min(checks, key=lambda k: (checks[k]["gap_mm"], checks[k]["upper_mm"]))
    return dict(status=checks[limiting]["status"], method="support_plane_lower_bound",
                gap_mm=checks[limiting]["gap_mm"], upper_mm=min(c["upper_mm"] for c in checks.values()),
                limiting=limiting, tip_length_mm=tip, checks=checks)
