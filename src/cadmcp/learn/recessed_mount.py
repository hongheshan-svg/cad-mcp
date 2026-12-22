"""Compare two slot layers against a measured screw and an optional threaded plate."""
import math

from ..drawing_scope import spec_digest
from ..recessed_mount import layered_motion
from ..selection_order import screening_only
from ..standards import tapped_size
from ..traverse_trial import _walls
from .pivot_seat import _patch
from .recessed_slots import recessed_slots
from .socket_cap import measure_socket_cap
from .step_pair import _bounds, _mounted, _read

_EPS = 1e-5


def _receiver(ref, body, pairs, face, sign, drill):
    lo, hi = [p[2] for p in _bounds(ref)]
    if abs((lo if sign > 0 else hi)-face) > _EPS:
        raise ValueError("receiver must face the narrow slot opening")
    area = _patch(ref, body, 2, sign, face)
    if not area or area <= 0:
        raise ValueError("receiver has no planar seating patch at datum")
    walls = _walls(ref, 2)
    for site, _ in pairs:
        expected = (*site.screw_axis_mm, drill, lo, hi)
        hits = [wall for wall in walls if math.dist(expected, wall) <= _EPS]
        if len(hits) != 1:
            raise ValueError("missing or ambiguous registered through pilot")
        walls.remove(hits[0])
    return dict(pilot_mm=drill, thickness_mm=hi-lo, nominal_contact_mm2=area,
                pilot_count=len(pairs), thread_verified=False)


@screening_only
def inspect_recess_mount(q, load):
    body = _mounted(_read(load(q.plate.part)), q.plate.pose[:3])
    screw = measure_socket_cap(_read(load(q.screw)))
    nominal, pilot, _ = tapped_size(q.thread)
    if (abs(nominal-screw["shank_mm"]) > _EPS or q.rod_max_mm < screw["shank_mm"]
            or q.head_max_mm < screw["head_diameter_mm"] or q.head_height_max_mm < screw["head_height_mm"]):
        raise ValueError("thread size or hardware limits disagree with measured screw")
    slots = recessed_slots(body)
    pairs = []
    for site in q.sites:
        hits = [slot for slot in slots if math.dist(site.slot_mm, slot["center_mm"]) <= _EPS]
        if len(hits) != 1:
            raise ValueError("missing or ambiguous recessed slot")
        slots.remove(hits[0])
        pairs.append((site, hits[0]))
    if slots:
        raise ValueError("unregistered recessed slot")
    zlo, zhi = [v[2] for v in _bounds(body)]
    issues, placements = [], []
    first = pairs[0][1]
    sign = 1 if first["head_z_mm"][0] < first["slot_z_mm"][0] else -1
    face = zhi if sign == 1 else zlo
    for site, slot in pairs:
        a, b = slot["head_z_mm"]
        c, d = slot["slot_z_mm"]
        if max(abs(x-y) for x, y in zip((a, b, d) if sign == 1 else (c, d, b),
                                        (zlo, c if sign == 1 else a, zhi), strict=True)) > _EPS:
            raise ValueError("expected a common screw direction and a full plate span")
        seat = b if sign == 1 else a
        margin = b-a-q.depth_loss_mm-q.head_height_max_mm-q.face_reserve_mm
        grip = d-c
        reach = screw["length_mm"]-grip
        if margin < -1e-9:
            issues.append("insufficient_head_depth")
        if reach <= screw["tip_chamfer_mm"]:
            issues.append("no_full_shank_reach")
        if any(math.dist(site.screw_axis_mm, r["axis_mm"]) <= q.head_max_mm+2*math.hypot(*q.position_error_mm)
               for r in placements):
            issues.append("overlapping_head_envelopes")
        placements.append(dict(axis_mm=site.screw_axis_mm, seat_z_mm=seat, grip_mm=grip,
                               nominal_reach_mm=reach, head_reserve_mm=margin,
                               straight_reach_mm=max(0., reach-screw["tip_chamfer_mm"]), slot=slot))
    mate = None
    if q.receiver:
        ref = _mounted(_read(load(q.receiver.part)), q.receiver.pose[:3])
        mate = _receiver(ref, body, pairs, face, sign, pilot)
        for row in placements:
            row["nominal_tip_to_back_mm"] = mate["thickness_mm"]-row["nominal_reach_mm"]
            if row["nominal_tip_to_back_mm"] < -_EPS:
                issues.append("protruding_tip")
    else:
        issues.append("unverified_receiver")
    conflicts = {name: value for name, value in q.plate_depth_notes_mm.items() if value > zhi-zlo+_EPS}
    if conflicts:
        issues.append("drawing_depth_exceeds_stock")
    travel = layered_motion(q, pairs)
    if not travel["covers_target"]:
        issues.append("insufficient_travel")
    return dict(status="hold", basis=q.basis, input_sha256=spec_digest(q.model_dump(mode="json")),
                issues=sorted(set(issues)), plate_thickness_mm=zhi-zlo, depth_conflicts_mm=conflicts,
                screw=screw, screw_direction_z=sign, placements=placements, receiver=mate,
                travel=travel, required_mm=q.target_mm, native_verified=False, effective_thread_verified=False,
                strength_verified=False, tool_access_verified=False, motion_authorized=False)
