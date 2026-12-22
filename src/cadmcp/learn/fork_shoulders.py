"""Projected shoulder lands, axial take-up and straight removal of a detached gauge."""
import math

from .pad_support import _area, _boolean
from .row_contact import _faces
from .step_pair import _bounds, _cross, _mounted
from .step_scene import EPS
from .translation import _box_gap, _distance

_ZERO = (0., 0., 0.)


def _patches(shape, q, position, sign, band, forward, lateral):
    """Clip the real fork end faces to the straight portions of the two arms."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common, BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    from .step_access import _cylinder

    loss = q.shoulders.edge_loss_mm
    outer, inner = band.land_diameter_mm/2-loss, q.neck_diameter_mm/2+loss
    areas = {"negative": 0., "positive": 0.}
    x = max(-outer, -forward)
    if outer <= max(inner, x)+EPS:
        return areas
    frame = (q.opening, _cross(q.axis, q.opening), q.axis)
    local = _mounted(shape, [[*v, -math.sumprod(v, q.origin_mm)-(position if i == 2 else 0.)]
                             for i, v in enumerate(frame)])
    faces = list(_faces(local, sign))
    if len(faces) > 128:
        raise ValueError("too many fork bearing faces")
    ring = _boolean(BRepAlgoAPI_Cut(_cylinder(_ZERO, (0, 0, 1), outer, -1, 1),
                                    _cylinder(_ZERO, (0, 0, 1), inner, -1, 1)))
    flank = q.slot_width_mm/2+loss
    for name, a, b in (("negative", -outer, min(outer, -lateral-flank)),
                       ("positive", max(-outer, -lateral+flank), outer)):
        if b-a <= EPS:
            continue
        region = BRepPrimAPI_MakeBox(gp_Pnt(x, a, -2), outer-x, b-a, 4).Shape()
        mask = _boolean(BRepAlgoAPI_Common(ring, region))
        areas[name] = math.fsum(_area(_boolean(BRepAlgoAPI_Common(face, mask))) for face in faces)
    return areas


def _contacts(probe, objects, bounds, *, seating=False):
    box = _bounds(probe)
    hits = []
    for key, other in objects.items():
        if _box_gap(box, bounds[key], _ZERO, _ZERO) > EPS:
            continue
        gap, overlap = _distance(probe, other, _ZERO)
        # Nominal contact with the fork at axial take-up is intentional.
        if overlap or (gap <= EPS and not (seating and key == "Fork")):
            hits.append(key)
    return hits


def check_shoulders(shape, q, span, forward, lateral, neighbors):
    from .step_access import _cylinder
    from .step_side_exit import _projection, _swept_band

    s = q.shoulders
    lo, hi = q.window_mm
    bands = {"lower": (s.lower.diameter_mm/2, lo-s.lower.thickness_mm, lo),
             "neck": (q.neck_diameter_mm/2, lo, hi),
             "upper": (s.upper.diameter_mm/2, hi, hi+s.upper.thickness_mm)}
    objects = {**neighbors, "Fork": shape}
    bounds = {k: _bounds(v) for k, v in objects.items()}
    move = [s.travel_mm*u for u in q.opening]
    radius = max(b[0] for b in bands.values())+q.radial_loss_mm
    terminal = _projection({"Fork": bounds["Fork"]}, q.origin_mm, move, radius)
    failures = [] if terminal["beyond_all"] else ["fork_exit_short"]
    patches, seating, sweep = {}, {}, {}
    for i, (name, band, sign) in enumerate((("lower", s.lower, -1), ("upper", s.upper, 1))):
        areas = _patches(shape, q, span[i], sign, band, forward, lateral)
        patches[name] = areas
        if min(areas.values()) < s.min_patch_per_prong_mm2:
            failures.append("fork_"+name+"_patch")
        shift = span[i]-q.window_mm[i]
        hits = {}
        for label, (r, a, b) in bands.items():
            probe = _cylinder(q.origin_mm, q.axis, r, a+min(0., shift), b+max(0., shift))
            hits[label] = _contacts(probe, objects, bounds, seating=True)
        seating[name] = dict(shift_mm=shift, hits=hits)
        if any(hits.values()):
            failures.append("fork_"+name+"_seating")
    for name, (r, a, b) in bands.items():
        probes = _swept_band(q.origin_mm, q.axis, move, r+q.radial_loss_mm,
                             a-q.axial_loss_mm, b+q.axial_loss_mm)
        start, prism, end = (_contacts(probe, objects, bounds) for probe in probes)
        sweep[name] = dict(start=start, intermediate_only=sorted(set(prism)-set(start)-set(end)), end=end)
        if start or prism or end:
            failures.append("fork_"+name+"_withdrawal")
    return dict(scope="nominal_seating_and_detached_straight_exit", registered=list(objects),
                patch_mm2=patches, min_patch_per_prong_mm2=s.min_patch_per_prong_mm2,
                nominal_seating=seating, expanded_exit=sweep, terminal_fork_projection=terminal,
                failures=failures, load_verified=False, disconnection_verified=False)
