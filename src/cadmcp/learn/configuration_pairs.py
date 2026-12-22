"""Inspect every active occurrence pair of one registered static configuration."""
from collections import Counter
from hashlib import sha256
from itertools import combinations
import math

from ..ir.assembly_resolve import apply
from ..stepped_joint import _rigid_matrix
from .step_leaf import _measure
from .step_pair import _bounds, _mounted, _overlap, _require_solid, _volume_center
from .translation import _box_gap, _gap


def _load(raw):
    from OCP.BRep import BRep_Tool
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_VERTEX

    if not isinstance(raw, bytes) or not raw:
        raise ValueError("expected nonempty STEP bytes")
    bodies = []
    _measure(1, raw, _capture=bodies, max_count=1)
    body, = bodies
    volume, center = _volume_center(body)
    tolerance = max(BRep_Tool.MaxTolerance_s(body, k) for k in (TopAbs_FACE, TopAbs_EDGE, TopAbs_VERTEX))
    if not math.isfinite(tolerance) or tolerance < 0:
        raise ValueError("invalid imported STEP tolerance")
    return body, volume, center, tolerance, sha256(raw).hexdigest()


def _place(member, source):
    body, volume, center, tolerance, digest = source
    pose = member["pose"]
    if not isinstance(pose, (list, tuple)):
        raise ValueError("expected a homogeneous transform")
    _rigid_matrix(pose)
    expected = apply(pose, center)
    if not all(math.ulp(v) <= 1e-6 for v in expected):
        raise ValueError("unresolved coordinate precision")
    mounted = _require_solid(_mounted(body, pose[:3], copy=False))
    actual, centroid = _volume_center(mounted)
    bounds = _bounds(mounted)
    if (not math.isclose(volume, actual, rel_tol=1e-8, abs_tol=1e-6)
            or not math.dist(centroid, expected) <= 1e-6
            or not all(math.isfinite(a) and math.isfinite(b) and a < b for a, b in zip(*bounds, strict=True))):
        raise ValueError("invalid STEP placement, centroid or volume")
    row = dict(instance=member["instance"], model=member["model"], sha256=digest,
               bounds_mm=bounds, volume_mm3=actual, tolerance_mm=tolerance)
    return mounted, row


def _inspect(left, right):
    first, a = left
    second, b = right
    # Use both Boolean orders even for broad-phase separation. A small positive
    # result may never be rounded down to a contact or averaged with a zero.
    volume, region = _overlap(first, second)
    reverse, _ = _overlap(second, first)
    capacity = min(a["volume_mm3"], b["volume_mm3"])
    if (not all(math.isfinite(v) and 0 <= v <= capacity*(1+1e-8)+1e-6 for v in (volume, reverse))
            or bool(volume) != bool(reverse) or not math.isclose(volume, reverse, rel_tol=1e-8, abs_tol=1e-6)):
        raise ValueError("inconsistent forward and reverse intersection volumes")
    gap = _gap(first, second)
    guard = 1e-6 + a["tolerance_mm"] + b["tolerance_mm"]
    lower = _box_gap(a["bounds_mm"], b["bounds_mm"], (0.,)*3, (0.,)*3)
    if not math.isfinite(gap+guard+lower) or gap < 0 or gap+guard < lower or volume and gap > guard:
        raise ValueError("minimum distance contradicts solid measurements")
    row = dict(a=a["instance"], b=b["instance"], gap_mm=gap, guard_mm=guard,
               overlap_mm3=volume, reverse_overlap_mm3=reverse)
    if volume:
        box = _bounds(region)
        if not all(math.isfinite(lo) and math.isfinite(hi) and lo < hi for lo, hi in zip(*box, strict=True)):
            raise ValueError("invalid overlap bounds")
        return dict(row, status="overlap", overlap_bounds_mm=box)
    return dict(row, status="contact_review" if gap <= guard else "separated")


def inspect_pairs(members, shapes) -> dict:
    """Return all unordered pairs, measured in mm. Only active model bytes belong in shapes."""
    if not isinstance(members, (list, tuple)) or len(members) > 32 or not isinstance(shapes, dict):
        raise ValueError("expected at most 32 active instances and their STEP models")
    names, models = set(), set()
    for member in members:
        if (not isinstance(member, dict) or "pose" not in member or
                any(not isinstance(value, str) or not value or value != value.strip()
                    for value in (member.get("instance"), member.get("model")))):
            raise ValueError("invalid instance, model or pose")
        name = member["instance"].casefold()
        if name in names:
            raise ValueError("duplicate active instance")
        names.add(name)
        models.add(member["model"])
    if models != shapes.keys() or len({k.casefold() for k in models}) != len(models):
        raise ValueError("missing, extra or ambiguous active model")

    loaded, placed, rows = {}, [], []
    for member in members:
        key = member["model"]
        try:
            if key not in loaded:
                loaded[key] = _load(shapes[key])
            placed.append(_place(member, loaded[key]))
        except (ValueError, RuntimeError, TypeError, ArithmeticError) as exc:
            raise ValueError(f"invalid occurrence {member['instance']}: {exc}") from exc
    for left, right in combinations(placed, 2):
        try:
            rows.append(_inspect(left, right))
        except (ValueError, RuntimeError, ArithmeticError) as exc:
            raise ValueError(f"invalid pair {left[1]['instance']}, {right[1]['instance']}: {exc}") from exc
    counts = Counter(row["status"] for row in rows)
    return dict(basis="planned_step", complete=True, total_pairs=len(rows), outside_scope=0,
                counts=dict(counts), no_overlap_detected=not counts["overlap"] if rows else None,
                pairs=rows, members=[row for _, row in placed], clearance_verified=False, production_release=False)
