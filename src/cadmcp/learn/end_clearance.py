"""Fit end clearances and reread a STEP trial, including moved end hardware."""
import base64
import hashlib
import math

from ..end_clearance import solve
from .bench_export import _match, _measure, _roundtrip
from .paired_span import _audit, _EPS
from .span_resize import _clip, _move, resize
from .step_change import _difference
from .step_pair import _bounds


def fit(request, data):
    if hashlib.sha256(data).hexdigest() != request.scene.sha256:
        raise ValueError("scene digest changed")
    solids = []
    _measure(len(request.bounds_mm), data, _capture=solids, max_count=48)
    indices = _match(solids, [a+b for a, b in request.bounds_mm.values()])
    src = {k: solids[i] for k, i in zip(request.bounds_mm, indices, strict=True)}
    old = {k: _bounds(v) for k, v in src.items()}
    axis = "XYZ".index(request.axis)
    result, members = src.copy(), {}
    for m in request.members:
        edits, plan = solve(request, m, old)
        key = m.body
        members[key] = dict(plan, replay=[], followers={})
        for edit in edits:
            result[key], row = resize(result[key], edit)
            members[key]["replay"].append(row)
        if not edits:
            continue
        for direction, followers in ((1, m.low_followers), (-1, m.high_followers)):
            for name in followers:
                distance = direction*plan["inset_mm"]
                result[name] = _move(src[name], axis, distance)
                members[key]["followers"][name] = distance
    if all(result[k] is src[k] for k in src):
        raise ValueError("clearances already exceed the requested budget")
    reopened, buf = _roundtrip(result, max_bytes=16 << 20)
    new = {k: _bounds(v) for k, v in reopened.items()}
    for k, v in result.items():
        if v is not src[k] and not _difference(v, reopened[k])["same_solid"]:
            raise ValueError(f"{k}: changed trial geometry after readback")
    target = request.clearance_mm+request.loss_mm
    for k, row in members.items():
        lo, hi = new[k]
        gaps = [lo[axis]-new[request.low_stop][1][axis], new[request.high_stop][0][axis]-hi[axis]]
        if min(gaps) <= target+_EPS or any(abs(b-a-row["inset_mm"]) > _EPS
                                          for a, b in zip(row["original_gaps_mm"], gaps)):
            raise ValueError(f"{k}: end gaps inconsistent after readback")
        row.update(gaps_mm=gaps, net_min_mm=min(gaps)-request.loss_mm, length_mm=hi[axis]-lo[axis])
        if row["inset_mm"]:
            a, b = row["protected_interval_mm"]
            before = _clip(src[k], axis, a, b, old[k])
            after = _clip(reopened[k], axis, a, b, new[k])
            if not _difference(before, after)["same_solid"]:
                raise ValueError(f"{k}: middle section changed")
            row["middle_verified"] = True
    pairs, summary = _audit(dict(original=src, reopened=reopened), dict(original=old, reopened=new),
                            max(1., target))
    if summary["reopened"]["new_or_larger"]:
        raise ValueError("new or increased interference after moving the ends")
    trial = dict(sha256=hashlib.sha256(buf).hexdigest(), bounds_mm=new, production_release=False)
    if request.export_trial:
        trial["step_base64"] = base64.b64encode(buf).decode("ascii")
    return dict(basis=request.basis, scene_sha256=request.scene.sha256, axis=request.axis, members=members,
                pairs=pairs, summary=summary, trial=trial, pair_count=math.comb(len(src), 2),
                status="review_only", motion_verified=False, mounting_verified=False, production_release=False)
