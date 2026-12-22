"""Explain, without accepting, a translated body and a set of new cylindrical voids."""
import math

from ..ir.assembly_resolve import apply, invert_rigid, translate
from ..step_change import MaterialEdit
from ..traverse_trial import _walls
from .step_change import _difference, _replay
from .step_pair import _bounds, _mounted, _volume

_EPS = 1e-5
_LIMIT = 24


def _blank(old, new, target):
    base = _mounted(old[2], invert_rigid(old[1].pose)[:3])
    if target:
        base, _ = _replay(base, target.edits, target.resizes)
    result = _mounted(new[2], invert_rigid(new[1].pose)[:3])
    lo, hi = _bounds(base)
    a, b = _bounds(result)
    start, end = [[v-u for u, v in zip(x, y)] for x, y in ((lo, a), (hi, b))]
    if math.dist(start, end) > _EPS or _volume(result) >= _volume(base):
        raise ValueError("expected net removal with unchanged extents")
    shift = [(x+y)/2 for x, y in zip(start, end)]
    if math.hypot(*shift) < 1e-6:
        shift = [0., 0., 0.]
    else:
        base = _mounted(base, translate(*shift)[:3])
    return base, result, shift


def _cuts(base, result):
    change = _difference(base, result)
    removed = change["removed"]
    if change["added"]["count"] or not 1 <= removed["count"] <= _LIMIT:
        raise ValueError("expected isolated new holes only")
    walls = [(i, w) for i in range(3) for w in _walls(result, i)]
    edits = []
    for region in removed["regions"]:
        lo, hi = region["bounds_mm"]
        candidates = []
        for axis, (x, y, diameter, low, high) in walls:
            radial = [j for j in range(3) if j != axis]
            center = [(lo[j]+hi[j])/2 for j in radial]
            if (math.dist(center, (x, y)) > _EPS
                    or math.dist((low, high), (lo[axis], hi[axis])) > _EPS
                    or any(abs(hi[j]-lo[j]-diameter) > _EPS for j in radial)):
                continue
            volume = math.pi*(diameter/2)**2*(high-low)
            if math.isclose(volume, region["volume_mm3"], rel_tol=1e-6, abs_tol=1e-6):
                candidates.append(dict(shape="cylinder", axis="XYZ"[axis], center_mm=center,
                                       diameter_mm=diameter, span_mm=(low, high)))
        if len(candidates) != 1:
            raise ValueError("removed region has no unique full cylinder")
        edits.append(MaterialEdit(name=f"bore-{len(edits)+1}", operation="remove", tool=candidates[0]))
    replayed, _ = _replay(base, edits)
    if not _difference(replayed, result)["same_solid"]:
        raise ValueError("cylinders do not reproduce revised solid")
    return edits, removed["volume_mm3"]


def _mating_cylinders(edit, member, revised):
    axis = "XYZ".index(edit.tool.axis)
    u, v = edit.tool.center_mm
    low, high = edit.tool.span_mm
    frame = member[1].pose
    ends = []
    for z in (low, high):
        point = [u, v]
        point.insert(axis, z)
        ends.append(apply(frame, point))
    r = edit.tool.diameter_mm/2
    box = [(min(a, b)-r, max(a, b)+r) for a, b in zip(*ends)]
    candidates = []
    for key, item, solid in revised.values():
        if key == member[0]:
            continue
        if any(a > d+_EPS or b < c-_EPS for (a, b), (c, d) in zip(box, zip(*item.bounds_mm))):
            continue
        # Use actual installed geometry in the bore's frame, including reflections.
        local = _mounted(solid, invert_rigid(frame)[:3])
        for x, y, diameter, first, last in _walls(local, axis, inner=False):
            overlap = min(high, last)-max(low, first)
            offset = math.dist((x, y), (u, v))
            if overlap <= _EPS or offset >= r:
                continue
            clearance = r-diameter/2-offset
            status = "interference" if clearance < -_EPS else "contact" if clearance <= _EPS else "separated"
            if len(candidates) == _LIMIT:
                raise ValueError("too many external cylinder candidates")
            candidates.append(dict(member=key, diameter_mm=diameter, offset_mm=offset,
                                   axial_overlap_mm=overlap, full_span=overlap >= high-low-_EPS,
                                   nominal_radial_mm=clearance, status=status))
    return dict(edit=edit.model_dump(mode="json"), installed_ends_mm=ends, candidates=candidates)


def diagnose(old, new, revised, target):
    """Only report an explanation when every residual region replays exactly."""
    try:
        if (old[1].configuration, old[1].source) != (new[1].configuration, new[1].source):
            raise ValueError("source or configuration changed")
        base, result, shift = _blank(old, new, target)
        edits, removed = _cuts(base, result)
        holes = [_mating_cylinders(op, new, revised) for op in edits]
        return dict(status="replayed", local_shift_mm=shift, holes=holes, removed_mm3=removed,
                    fit_verified=False, thread_verified=False, production_release=False)
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        return dict(status="unresolved", reason=str(exc), production_release=False)
