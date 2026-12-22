"""Keep each drive and gauge exchange in-process. Audit placed solids after STEP transfer."""
import base64
from hashlib import sha256
from itertools import combinations
import math

from ..drive_project import POSES, PRIMARY
from ..traverse_trial import _walls
from .drive_overlap import inspect_drive_overlap
from .face_drive import review_face_drive
from .register_drive import check_register_drive
from .scene_extension import _bind, _register, verify_scene_extension
from .step_pair import _common, _mounted


def _extract(record):
    raw = base64.b64decode(record.pop("step_base64"), validate=True)
    if sha256(raw).hexdigest() != record["sha256"]:
        raise ValueError("changed in-memory STEP transfer")
    return raw


def _joint(seat, axis, models):
    pin, plate = models["pin"], models[seat.member]
    def bands(shape, inside, diameter):
        return [w for w in _walls(shape, 2, inner=inside) if math.dist(w[:2], axis) < 1e-5
                and abs(w[2]-diameter) < 1e-5 and w[4] > seat.span_mm[0] and w[3] < seat.span_mm[1]]
    if len(bands(pin, False, seat.major_mm)) != 1 or len(bands(plate, True, seat.pilot_mm)) != 1:
        raise ValueError("unconfirmed pivoting pilot or pin diameter")
    # Map world Z,X,Y to local X,Y,Z without changing handedness.
    def local(obj):
        return _mounted(obj, [[0., 0., 1., 0.], [1., 0., 0., 0.], [0., 1., 0., 0.]], copy=False)
    return inspect_drive_overlap(local(pin), local(plate), axis_mm=axis, outer_mm=seat.major_mm,
                                 pilot_mm=seat.pilot_mm, span_mm=seat.span_mm)


def _audit_scene(q, axis, raw, bounds):
    solids = _bind(raw, _register(bounds))
    seat = q.pin_seat
    proof = _joint(seat, axis, solids) if seat else None
    hits = []
    for a, b in combinations(solids, 2):
        # Original contacts were checked by the drive solver before the additive proof.
        if {a, b} <= PRIMARY or seat and {a, b} == {seat.member, "pin"}:
            continue
        if any(hi < other_lo or other_hi < lo for lo, hi, other_lo, other_hi
               in zip(*bounds[a], *bounds[b], strict=True)):
            continue
        volume = _common(solids[a], solids[b])
        if volume:
            hits.append(dict(pair=[a, b], volume_mm3=volume))
    return dict(pin_seat=proof, hits=hits)


def _pose(q, drive, key, load):
    shot = drive["states"][key]
    raw = _extract(shot)
    access = q.access(key, shot, drive["measurements"]["axis_mm"])

    def receive(ref):
        if ref is access.source:
            return raw
        return load(ref)

    tool = review_face_drive(access, receive)
    if tool["issues"]:
        return tool, {}, {}
    gauge = _extract(tool["gauge"])
    installed = tool["installed"]
    after = _extract(installed)
    delta = verify_scene_extension(raw, after, shot["bounds_mm"], installed["bounds_mm"],
                                   set(q.surrounding) | {"gauge"})
    if (not delta["passed"] or delta["before_sha256"] != shot["sha256"]
            or delta["after_sha256"] != installed["sha256"]):
        raise ValueError("scene transfer proof changed")
    angle_key = "zero" if key == "opposite_stop" else key
    axis = drive["register"]["states"][angle_key]["axis_mm"]
    proof = _audit_scene(q, axis, after, installed["bounds_mm"])
    if proof["hits"]:
        tool["issues"].append("surrounding_interference")
    if proof["pin_seat"] and not proof["pin_seat"]["within_zone"]:
        tool["issues"].append("pin_seat_envelope")
    return tool, dict(delta=delta, **proof), {"drive": raw, "installed": after, "gauge": gauge}


def analyse(q, load, emit):
    drive = check_register_drive(q.drive.model_copy(update={"include_step": True}), load)
    result = dict(drive=drive, states={}, issues=list(drive["issues"]))
    if drive["issues"]:
        return result
    emit("shim.step", _extract(drive["shim"]))
    for key in POSES:
        tool, proof, files = _pose(q, drive, key, load)
        result["states"][key] = dict(access=tool, **proof)
        if tool["issues"]:
            result["issues"] = [key+"/"+reason for reason in tool["issues"]]
            for state in drive["states"].values():
                state.pop("step_base64", None)
            return result
        for label, data in files.items():
            emit(key+"-"+label+".step", data)
        if key != "zero":
            base = result["states"]["zero"]["access"]["job"]
            if any(base[k] != tool["job"][k] for k in ("part", "drawing", "checks")):
                raise ValueError("gauge definition changed between states")
    return result
