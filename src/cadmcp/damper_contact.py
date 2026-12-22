"""Recheck a local seating hypothesis on registered STEP bodies, without editing the assembly."""
import math

from .installed_tools import _check_bounds, _faces, _placed_parts
from .ir.assembly_resolve import matmul, translate
from .jaw_contact import _patch
from .learn.step_pair import ConflictingZero, _bounds, _common, _mounted
from .stepped_joint import _rigid_matrix


def _intersection(a, b):
    try:
        volume = _common(a, b)
    except ConflictingZero as exc:
        return dict(boolean_mm3=0., volume_mm3=None, overlap_detected=True,
                    status="conflicting_zero", witness=exc.witness)
    return dict(boolean_mm3=volume, overlap_detected=volume > 0, volume_mm3=volume or None,
                status="positive_volume" if volume else "inconclusive")


def _contact(a, b, x):
    result = _intersection(a, b)
    result["area_mm2"] = _patch(_faces(a, x), _faces(b, x))["area_mm2"]
    return result


def measure_setting(q, snapshot, load, shift, adjustment, touch, *, allow_access=True, records=None):
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape

    e = q.evidence
    if not snapshot or not callable(load) or q.drive.axis != "X":
        raise ValueError("require a registered local +X assembly snapshot and part exports")
    frame = _rigid_matrix(e.reference_frame_mm)
    exports = {member.path: member.source for member in (e.damper, e.seat, e.collar, e.stop)}
    if len(exports) != 4:
        raise ValueError("require four distinct occurrences")
    if q.access:
        if set(exports) & set(q.access.neighbors):
            raise ValueError("neighbors cannot replace a registered damper occurrence")
        exports.update(q.access.neighbors)
    parts, boxes = _placed_parts(e, snapshot, exports)

    def mounted(member, count):
        bodies = load(member.source, count)
        matrix = parts[member.path][2]
        _check_bounds(bodies, matrix, boxes[member.path])
        transform = matmul(frame, matrix)
        return [_mounted(s, transform[:3]) for s in bodies]

    def span(shape):
        return tuple(p[0] for p in _bounds(shape))

    def move(shape, distance):
        return _mounted(shape, translate(distance, 0., 0.)[:3])

    # Match entire nut intervals rather than relying on STEP enumeration.
    bodies = mounted(e.damper, 3)
    def take(interval):
        matches = [i for i, body in enumerate(bodies) if math.dist(span(body), interval) < 1e-5]
        if len(matches) != 1:
            raise ValueError("missing or ambiguous damper nut")
        return bodies.pop(matches[0])

    rear, front = take(q.rear_nut_mm), take(q.front_nut_mm)
    barrel, = bodies
    collar, = mounted(e.collar, 1)
    seat, = mounted(e.seat, 1)
    stop, = mounted(e.stop, 1)
    if (math.dist(span(seat), q.seat_mm) > 1e-5 or math.dist(span(collar), q.collar_mm) > 1e-5
            or abs(span(barrel)[1]-q.free_tip_mm) > 1e-5 or abs(span(stop)[0]-q.stop_face_mm) > 1e-5):
        raise ValueError("STEP projections differ from declared seat, collar, tip or stop")
    saved = dict(rear_seat=_intersection(rear, seat), front_seat=_intersection(front, seat),
                 tip_stop=_intersection(barrel, stop))
    rear = move(rear, shift+adjustment)
    front, collar, barrel = (move(s, shift) for s in (front, collar, barrel))
    patches = dict(rear_seat=_contact(rear, seat, q.seat_mm[0]),
                   front_seat=_contact(front, seat, q.seat_mm[1]),
                   front_collar=_contact(front, collar, q.collar_mm[0]+shift),
                   first_touch=_contact(move(barrel, touch), stop, q.stop_face_mm))
    issues = [name+"_contact_unproven" for name, p in patches.items()
              if p["overlap_detected"] or p["area_mm2"] <= 1e-6]
    gaps = {}
    for name, solid in (("tip", barrel), ("collar", collar)):
        check = BRepExtrema_DistShapeShape(solid, stop)
        if not check.IsDone() or not check.NbSolution() or not math.isfinite(check.Value()):
            raise ValueError("cannot measure distance to stop")
        gaps[name] = check.Value()
        if abs(check.Value()-(q.stop_face_mm-span(solid)[1])) > 1e-5:
            issues.append(name+"_axial_gap_unconfirmed")
    interfaces = {name: _intersection(solid, barrel)
                  for name, solid in (("seat", seat), ("collar", collar), ("rear", rear), ("front", front))}
    access = None
    if q.access and allow_access and not issues:
        from .damper_access import check_access

        obstacles = dict(barrel=barrel, collar=collar, seat=seat, stop=stop)
        access = check_access(q.access, e, rear, front, obstacles, parts, boxes, load, records)
    return dict(assembly_sha256=e.assembly_sha256, saved=saved, trial_contacts=patches, access=access,
                trial_gaps_mm=gaps, unresolved_barrel_interfaces=interfaces, issues=issues,
                saved_zero_conflicts=[k for k, v in saved.items() if v["status"] == "conflicting_zero"],
                full_motion_checked=False, thread_verified=False, production_release=False)
