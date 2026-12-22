"""Whole-turn trial of a threaded, side-ported pusher on a fixed rod."""
import math

from ..traverse_trial import _walls
from .landing_pusher import _NEAR, _approach, _delta, _pairs
from .step_pair import _bounds, _common, _mounted, _volume


def _receiver(t, shape, axis):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    i = next(j for j, x in enumerate(axis) if x)
    sign = axis[i]
    lo, hi = _bounds(shape)
    face = lo[i] if sign > 0 else hi[i]
    tip = t.rod_tip_mm[i]
    insertion = sign*(tip-face)
    gap = sign*(face-t.nut_face_mm)
    if insertion <= 0 or gap < -_NEAR:
        raise ValueError("expected initial rod insertion and no nut penetration")
    center = [x for j, x in enumerate(t.rod_tip_mm) if j != i]
    bores = []
    for *xy, diameter, start, end in _walls(shape, i):
        if math.dist(xy, center) <= _NEAR and abs((start if sign > 0 else end)-face) < _NEAR:
            bores.append((diameter, end-start))
    if len(bores) != 1:
        raise ValueError("require one concentric entry wall at the rear seat")
    diameter, depth = bores[0]
    if diameter >= t.major_mm or depth+_NEAR < t.tap_depth_mm:
        raise ValueError("bore incompatible with declared thread")
    # A ray along the drill axis can miss a conical vertex entirely. Require
    # a material disc behind the straight wall and an open core in front.
    point = list(t.rod_tip_mm)

    def disc(at, length):
        point[i] = face+sign*at
        frame = gp_Ax2(gp_Pnt(*point), gp_Dir(*axis))
        return BRepPrimAPI_MakeCylinder(frame, diameter*.49, length).Shape()

    if _common(disc(0., depth), shape):
        raise ValueError("obstruction inside straight bore")
    thickness = diameter/100
    for j in range(1, 17):
        at = depth+j*diameter/16
        proof = disc(at, thickness)
        if math.isclose(_common(proof, shape), _volume(proof), rel_tol=1.e-7):
            break
    else:
        raise ValueError("no solid disc behind receiver bore")
    return dict(face_mm=face, entry_diameter_mm=diameter, straight_depth_mm=depth,
                solid_disc_mm=[at, at+thickness], disc_diameter_mm=.98*diameter,
                drawing_depth_mm=t.tap_depth_mm, original_insertion_mm=insertion, original_nut_gap_mm=gap)


def _rank(t, geometry, required, available, retreat):
    rows = []
    for turns in range(t.max_turns+1):
        back = turns*t.lead_mm
        insert = geometry["original_insertion_mm"]+back
        margins = dict(tap=t.tap_depth_mm-insert, rod=t.external_mm-insert-t.nut_height_mm,
                       tip=insert-t.tip_loss_mm, reach=available-back)
        if retreat is not None:
            margins["retreat"] = retreat-back
        if required is not None:
            margins["overtravel"] = back-required
        issues = [k for k, gap in margins.items() if gap <= _NEAR]
        rows.append(dict(turns=turns, setback_mm=back, insertion_mm=insert,
                         nut_setback_mm=back-geometry["original_nut_gap_mm"], margins_mm=margins,
                         issues=issues, minimum_margin_mm=min(margins.values())))
    trial = max((r for r in rows if not r["issues"]),
                key=lambda r: (r["minimum_margin_mm"], -r["turns"]), default=None)
    return rows, trial


def _screen_turns(t, reverse, rows, trial, check, report):
    """A witness on the rigid trajectory excludes every longer adjustment."""
    from ..screw_motion import ScrewMotion

    report["turn_path_verified"] = False
    if not t.turn_path or not trial or not trial["turns"]:
        return trial
    if check is None:
        raise ValueError("registered screw motion requires an authorised point check")
    probes = report["turn_checks"] = []
    while trial and trial["turns"]:
        request = ScrewMotion(**t.turn_path.model_dump(), axis_origin_mm=t.rod_tip_mm, axis=reverse,
                              lead_mm=t.lead_mm, turns=trial["turns"])
        probe = check(request)
        probes.append(dict(turns=trial["turns"], **probe))
        if probe["status"] in ("points_only", "clear"):
            return trial
        if probe["status"] != "blocked":
            report["issues"].append(dict(reason="turn_path_unresolved"))
            return None
        checks = list(probe["points"].values())
        if probe.get("solid"):
            checks.append(probe["solid"])
        first = min(r["hit"]["turns"] for r in checks if r["hit"])
        for row in rows:
            if row["turns"] >= first and "turn_obstruction" not in row["issues"]:
                row["issues"].append("turn_obstruction")
        trial = max((r for r in rows if not r["issues"]),
                    key=lambda r: (r["minimum_margin_mm"], -r["turns"]), default=None)
    if trial is None:
        report["issues"].append(dict(reason="turn_obstruction"))
    return trial


def plan_thread(q, options, products, moving, finish, stationary, *, turn_check=None):
    from .indexed_landing import _move, _stop_delta, _unit

    spec = q.pusher
    t = spec.thread
    axis = _unit(q.slide.toward)
    reverse = _delta(axis, -1.)
    geometry = _receiver(t, moving[t.joint], axis)
    limit = spec.stroke_mm
    error = t.travel_error_mm
    # A positive setback extends the path backwards. Bound that extension
    # independently, since an obstacle behind the original pose can govern.
    back_limit = min(t.lead_mm*t.max_turns, t.tap_depth_mm, t.external_mm)
    pad_stops, contacts, reverse_hits, issues = [], [], [], []
    for option, frames, _ in options:
        work = {name: _mounted(products[name], pose[:3]) for name, pose in frames.items()}
        follow = math.dist(_stop_delta(q.slide, work, finish), (0., 0., 0.))
        for key, shape, group, name, solid in _pairs(moving, work, stationary):
            pair = dict(start=option["start"], member=key, group=group, obstacle=name)
            rev = _approach(shape, solid, reverse, back_limit, q.curve_budget)
            if rev["status"] == "near":
                reverse_hits.append(dict(pair, travel_mm=rev["travel_mm"]))
            if rev["status"] == "unresolved":
                issues.append(dict(pair, reason="retreat_unresolved"))
            check = _approach(shape, solid, axis, limit+error, q.curve_budget)
            if group == "product" and key == spec.pad and name == spec.component:
                if check["status"] != "near" or check["travel_mm"] <= _NEAR or check["overlap_mm3"]:
                    issues.append(dict(pair, reason="missing_pad_approach"))
                else:
                    pad_stops.append(dict(pair, travel_mm=check["travel_mm"], follow_mm=follow,
                                          total_mm=check["travel_mm"]+follow))
            elif check["status"] == "near":
                # Fixed product consumes the greatest relative stroke.
                contacts.append(dict(pair, travel_mm=check["travel_mm"]))
            elif check["status"] == "unresolved":
                issues.append(dict(pair, reason="forward_unresolved"))
    report = dict(basis=t.basis, receiver=geometry, pad_stops=pad_stops, contacts=contacts,
                  reverse_hits=reverse_hits, issues=issues, trial=None, status="hold",
                  scope="nominal_whole_turn_geometry_only", thread_engagement_verified=False,
                  nut_contact_verified=False, motion_authorized=False, production_release=False)
    if issues:
        return report, moving
    required = limit+error-min(c["travel_mm"] for c in contacts) if contacts else None
    available = limit-error-max(c["total_mm"] for c in pad_stops)
    retreat = min((c["travel_mm"] for c in reverse_hits), default=None)
    rows, trial = _rank(t, geometry, required, available, retreat)
    report.update(setback_lower_exclusive_mm=required, reach_upper_exclusive_mm=available,
                  retreat_upper_exclusive_mm=retreat, comparisons=rows)
    if not trial:
        issues.append(dict(reason="no_shared_whole_turn"))
        return report, moving
    trial = _screen_turns(t, reverse, rows, trial, turn_check, report)
    if not trial:
        return report, moving
    offset = _delta(reverse, trial["setback_mm"])
    report["trial"] = dict(trial, offset_mm=offset, nut_offset_mm=_delta(reverse, trial["nut_setback_mm"]))
    return report, {name: _move(v, offset) for name, v in moving.items()}
