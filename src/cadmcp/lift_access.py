"""Continuous clearance during opening and subsequent orthogonal extraction."""
import math

_EPS = 1e-8


def _interval(box, axis):
    return box[2*axis:2*axis+2]


def _leg(box, axis, distance):
    end, sweep = box.copy(), box.copy()
    for j in (2*axis, 2*axis+1):
        end[j] += distance
    if distance > 0:
        sweep[2*axis+1] += distance
    else:
        sweep[2*axis] += distance
    return end, sweep


def _gap(a, b):
    return math.hypot(*(max(0., a[i]-b[i+1], b[i]-a[i+1]) for i in (0, 2, 4)))


def _support(box, base, axis, direction):
    # Require a positive bearing patch. A side stop or corner is not a support.
    k = 2*axis+int(direction < 0)
    if abs(box[k]-base[k ^ 1]) > _EPS:
        raise ValueError("support must meet the departing payload face")
    overlaps = [min(box[i+1], base[i+1])-max(box[i], base[i])
                for i in (0, 2, 4) if i != 2*axis]
    if min(overlaps) <= _EPS:
        raise ValueError("support needs positive projected bearing area")
    return math.prod(overlaps)


def _free(forbidden, end, error, sign):
    # Along directed travel, keep single-angle contacts as closed cuts and
    # erode each surviving interval on BOTH sides by the parking error.
    free = []
    cursor = 0.
    for low, high in sorted([*forbidden, (end, end)]):
        if low-cursor > 2*error+_EPS:
            free.append([sign*(cursor+error), sign*(low-error)])
        cursor = max(cursor, high)
        if cursor >= end:
            break
    return free


def review_access(req, pairs, sweep):
    q = req.access
    lift = "XYZ".index(req.axis)
    pull = "XYZ".index(q.pull_axis)
    if lift == pull or abs(q.lift_mm) < 1e-6:
        raise ValueError("lift must be nonzero and perpendicular to pull")
    if q.payload not in req.stationary:
        raise ValueError("unknown payload")
    fixed = {k: v for k, v in req.stationary.items() if k != q.payload}
    if not set(q.supports) <= fixed.keys() or len(set(q.supports)) != len(q.supports):
        raise ValueError("unknown or duplicate support")
    seats = set()
    for k, names in q.closed_seats.items():
        if (k not in req.moving or not names or len(set(names)) != len(names)
                or not set(names) <= fixed.keys()):
            raise ValueError("unknown or duplicate closed seat")
        seats.update((k, name) for name in names)

    box = req.stationary[q.payload]
    a, b = _interval(box, pull)
    if q.exit_plane_mm > b:
        stroke = q.exit_plane_mm-a+q.overrun_mm
    elif q.exit_plane_mm < a:
        stroke = q.exit_plane_mm-b-q.overrun_mm
    else:
        raise ValueError("exit plane must lie outside the installed payload")
    raised, up = _leg(box, lift, q.lift_mm)
    transverse = 3-lift-pull
    aligned, across = _leg(raised, transverse, q.side_step_mm)
    removed, out = _leg(aligned, pull, stroke)
    bearing = {k: _support(box, fixed[k], lift, q.lift_mm) for k in q.supports}
    obstacles = []
    parked = []
    cuts = []
    sign = 1 if req.end_deg > 0 else -1
    end = abs(req.end_deg)
    legs = [("lift", up)]
    if q.side_step_mm:
        legs.append(("side_step", across))
    legs.append(("pull", out))
    for stage, slab in legs:
        for key, obj in fixed.items():
            if stage == "lift" and key in bearing:
                continue
            gap = _gap(slab, obj)
            if gap <= req.clearance_mm+_EPS:
                obstacles.append(dict(stage=stage, obstacle=key, gap_mm=gap))
        for k, obj in req.moving.items():
            check = sweep(req, obj, slab)
            parked.append(dict(stage=stage, moving=k, **check))
            cuts.extend((sign*x, sign*y) for x, y in check["clearance_review_deg"])

    first = end
    constraints, exceptions = [], []
    for pair in pairs:
        key = (pair["moving"], pair["stationary"])
        if key in seats:
            if (pair["overlap"] or len(pair["contact_deg"]) != 1
                    or any(abs(t) > _EPS for t in pair["contact_deg"][0])):
                raise ValueError("closed seat must touch only at zero without penetration")
            exceptions.append(dict(moving=key[0], stationary=key[1], requires_review=True))
        for x, y in pair["clearance_review_deg"]:
            if key in seats and abs(x) <= _EPS:
                # Do not allow parking while still inside the contact band.
                cuts.append((0., sign*y))
                continue
            first = min(first, sign*x)
            constraints.append(dict(moving=key[0], stationary=key[1], at_deg=x))
            break

    angle_only = _free(cuts, end, q.stop_error_deg, sign)
    windows = [] if obstacles else _free(cuts, first, q.stop_error_deg, sign)
    return dict(payload=q.payload, support_patch_mm2=bearing, raised_mm=raised, removed_mm=removed,
                side_axis="XYZ"[transverse], aligned_mm=aligned,
                side_sweep_mm=across if q.side_step_mm else None,
                pull_mm=stroke, lift_sweep_mm=up, pull_sweep_mm=out, static_conflicts=obstacles,
                parked_pairs=parked, opening_conflicts=constraints, conditional_seats=exceptions,
                parking_only_deg=angle_only, command_windows_deg=windows, endpoints_excluded=True,
                trial_deg=sum(max(windows, key=lambda w: abs(w[1]-w[0])))/2 if windows else None,
                requires_native_recheck=True, motion_authorized=False, production_release=False)
