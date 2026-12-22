"""Classify nominal contacts between versioned STEP instances at their planned poses."""
import math
from collections import Counter
from functools import lru_cache
from itertools import combinations

from .step_pair import _bounds, _mounted, _overlap, _read
from .translation import _gap


def _pair(first, second):
    from OCP.BRep import BRep_Tool
    from OCP.TopAbs import TopAbs_FACE, TopAbs_EDGE, TopAbs_VERTEX

    gap = _gap(first, second)
    volume, region = _overlap(first, second)
    guard = 1e-6 + sum(max(BRep_Tool.MaxTolerance_s(part, kind)
                           for kind in (TopAbs_FACE, TopAbs_EDGE, TopAbs_VERTEX))
                       for part in (first, second))
    if not math.isfinite(guard+gap+volume):
        raise ValueError("non-finite STEP measurement")
    if volume > 0 and gap > guard:
        raise ValueError("distance conflicts with shared material")
    if volume > 0:
        return dict(status="overlap", gap_mm=gap, overlap_mm3=volume, overlap_bounds_mm=_bounds(region))
    return dict(status="separated" if gap > guard else "contact_review", gap_mm=gap,
                overlap_mm3=0., guard_mm=guard)


def _disjoint(a, b):
    # Unlike the display rule, include thin penetrations, tangency and containment.
    return any(max(lo, low) > min(hi, high)+1e-6 for lo, hi, low, high in (
        (a.xmin, a.xmax, b.xmin, b.xmax), (a.ymin, a.ymax, b.ymin, b.ymax),
        (a.zmin, a.zmax, b.zmin, b.zmax)))


def inspect_contacts(instances, sources, warnings, load, *, budget=256):
    """No global shape cache. A bounded report must distinguish skipped and measured pairs."""
    ids = [i for i in instances if i.source.source in sources]
    total = math.comb(len(instances), 2)
    pairs = math.comb(len(ids), 2)
    flags = {f["target"] for f in warnings if f["rule"] == "A001"}
    rows, counts = [], Counter()
    omitted = total-pairs

    @lru_cache(maxsize=6)
    def shape(key):
        return _read(load(key))

    def body(i):
        return _mounted(shape(i.source.source), i.transform[:3], copy=False)

    try:
        for a, b in combinations(ids, 2):
            flagged = f"{a.id}~{b.id}" in flags
            if not flagged and _disjoint(a.world_bbox, b.world_bbox):
                counts["box_separated"] += 1
                continue
            if len(rows) >= budget:
                counts["budget_exhausted"] += 1
                continue
            try:
                result = _pair(body(a), body(b))
            except (ValueError, RuntimeError, ArithmeticError) as exc:
                result = dict(status="unresolved", reason=str(exc)[:240])
            counts[result["status"]] += 1
            rows.append(dict(a=a.id, b=b.id, a001=flagged, **result))
    finally:
        shape.cache_clear()
    complete = not (omitted or counts["budget_exhausted"] or counts["unresolved"])
    return dict(basis="planned_step", total_pairs=total, outside_scope=omitted,
                counts=dict(counts), pairs=rows, complete=complete,
                no_overlap_detected=complete and not counts["overlap"],
                clearance_verified=False, production_release=False)
