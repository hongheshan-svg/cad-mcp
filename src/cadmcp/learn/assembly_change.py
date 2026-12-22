"""Track installed occurrences across revisions, without inferring identity from tree order."""
from collections import Counter
import hashlib
import math

from ..ir.assembly_resolve import invert_rigid, translate
from .body_motion import _match
from .step_change import _difference, _replay, _replayed_difference
from .step_leaf import _measure
from .step_pair import _mounted, _volume, _volume_center


def _bind(scene, data):
    if hashlib.sha256(data).hexdigest() != scene.scene.sha256:
        raise ValueError("assembly STEP digest changed")
    solids = []
    _measure(len(scene.members), data, _capture=solids, max_count=48)
    indices = _match(solids, [a+b for a, b in (m.bounds_mm for m in scene.members.values())])
    return {(m.path, m.body): (label, m, solids[index])
            for (label, m), index in zip(scene.members.items(), indices, strict=True)}


def _hand(matrix):
    x, y, z = (r[:3] for r in matrix)
    return math.fsum(z[i]*(x[i-2]*y[i-1]-x[i-1]*y[i-2]) for i in range(3)) > 0


def _motion(before, after):
    delta = [b[3]-a[3] for a, b in zip(before, after)]
    flags = []
    if math.hypot(*delta) > 1e-6:
        flags.append("translated")
    if _hand(before) != _hand(after):
        flags.append("mirrored")
    elif any(math.dist(a[:3], b[:3]) > 1e-9 for a, b in zip(before, after)):
        flags.append("rotated")
    return flags, delta


def _translation(expected, actual):
    # A displaced body inside a multi-body part cannot be explained by moving the instance.
    v, a = _volume_center(expected)
    u, b = _volume_center(actual)
    if not math.isclose(v, u, rel_tol=1e-8, abs_tol=1e-5) or math.dist(a, b) < 1e-6:
        return None
    shift = [y-x for x, y in zip(a, b)]
    if _difference(_mounted(expected, translate(*shift)[:3]), actual)["same_solid"]:
        return shift
    return None


def _compare(old, new, target, pose):
    label, a, left = old
    other, b, right = new
    issues = [field+"_changed" for field in ("configuration", "source") if getattr(a, field) != getattr(b, field)]
    motion, delta = _motion(a.pose, b.pose)
    changes = [*issues, *motion]
    if _motion(pose, b.pose)[0]:
        issues.append("unexpected_pose")
    record = dict(before=label, after=other, changes=changes, issues=issues, origin_delta_mm=delta)
    try:
        return _geometry(record, left, right, a.pose, b.pose, target)
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        issues.append("comparison_failed")
        return dict(record, reason=str(exc))


def _geometry(record, left, right, old_pose, new_pose, target):
    left = _mounted(left, invert_rigid(old_pose)[:3])
    right = _mounted(right, invert_rigid(new_pose)[:3])
    changes, issues = record["changes"], record["issues"]
    blank, resizes = _replay(left, [], target.resizes if target else [])
    record.update(change_reference="resized_blank" if resizes else "original", replay=resizes)
    expected, edits = _replay(blank, target.edits) if target and target.edits else (blank, [])
    if edits:
        record["replay"] = [*resizes, *edits]
    # As in single-part comparison, a curved cut can require a common
    # integration datum. Only a verified removal replay enables that check.
    diff = _replayed_difference(blank, right, edits)
    if resizes:
        delta = math.fsum(step["volume_delta_mm3"] for step in resizes)
        if not math.isclose(_volume(left)+delta+diff["volume_delta_mm3"], _volume(right),
                            rel_tol=1e-8, abs_tol=1e-5):
            raise ValueError("inconsistent STEP resize and material balance")
        record.update(resize_delta_mm3=delta, total_volume_delta_mm3=_volume(right)-_volume(left))
    if resizes or not diff["same_solid"]:
        changes.append("local_geometry")
    residual = _difference(expected, right) if edits else diff
    shift = None
    if not residual["same_solid"]:
        issues.append("unexpected_geometry")
        shift = _translation(expected, right)
        if shift:
            issues.append("local_body_translation")
    return dict(record, local_shift_mm=shift,
                geometry=diff if "local_geometry" in changes else None,
                residual=residual if target and target.edits and not residual["same_solid"] else None)


def compare(request, before, after):
    original, revised = _bind(request.before, before), _bind(request.after, after)
    poses = {request.before.members[k].path: t.pose for k, t in request.targets.items() if t.pose}
    rows, changes, issues = [], Counter(), Counter()
    unchanged = 0
    for path, body in sorted(original.keys() | revised.keys()):
        old, new = original.get((path, body)), revised.get((path, body))
        if old is None or new is None:
            state = "added" if old is None else "missing"
            row = dict(before=old[0] if old else None, after=new[0] if new else None,
                       changes=[state], issues=[state])
        else:
            row = _compare(old, new, request.targets.get(old[0]), poses.get(path, old[1].pose))
            if request.diagnose_bores and "unexpected_geometry" in row["issues"]:
                from .assembly_bores import diagnose

                row["bore_diagnosis"] = diagnose(old, new, revised, request.targets.get(old[0]))
        changes.update(row["changes"])
        issues.update(row["issues"])
        if not row["changes"] and not row["issues"]:
            unchanged += 1
            if not request.include_unchanged:
                continue
        rows.append(dict(path=path, body=body, **row))
    return dict(basis=request.basis, before_sha256=request.before.scene.sha256,
                after_sha256=request.after.scene.sha256, matched=not issues,
                compared=len(original.keys() & revised.keys())-issues["comparison_failed"], unchanged=unchanged,
                changes=dict(changes), issues=dict(issues), members=rows,
                geometry_frame="part_local", pose_source="declared", native_verified=False,
                mates_verified=False, production_release=False)
