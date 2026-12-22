"""Signed travel relative to the captured carriage, positive along cylinder extension."""
from .rod_coupling import coupling_windows


def _interval(lo, hi):
    return [lo, hi] if lo <= hi else None


def guide_limits(q, drive, rail, spans, gap):
    """Take the near stop extreme for operation and the far extreme for protection."""
    g = q.guide
    side = 0 if g.toward == "retract" else 1
    sign = -1 if side == 0 else 1
    target = list(q.travel_mm)
    ends = [min(pair[0] for pair in spans)-rail[0], rail[1]-max(pair[1] for pair in spans)]
    reserve = g.guide_reserve_mm+g.guide_error_mm
    travel = [d-reserve for d in ends]
    first = gap-g.stop_error_mm
    last = gap+g.stop_error_mm+g.overrun_mm
    operating = first-g.operating_clearance_mm
    need = sign*target[side]
    guide_margin = travel[side]-last
    issues = []
    if min(travel[0]+target[0], travel[1]-target[1]) < 0:
        issues.append("guide_working_range")
    if need > operating:
        issues.append("stop_before_target")
    if guide_margin < 0:
        issues.append("guide_stop_overrun")
    # Test the original setting and the common insertion interval independently.
    budget = drive["budget"]
    required = list(budget["required_extensions_mm"])
    required[side] += sign*max(0., last-need)
    _, projection = coupling_windows(q.cases, q, budget["stroke_mm"], drive["geometry"], required)
    windows = {}
    max_gap = travel[side]-g.stop_error_mm-g.overrun_mm
    for name, row in budget["cases"].items():
        available = row["available_fork_travel_mm"]
        if available is None:
            windows[name] = None
            max_gap = None
            continue
        distances = [min(travel[0], -available[0]), min(travel[1], available[1])]
        distances[side] = min(distances[side], operating)
        limit = sign*available[side]
        windows[name] = dict(working_range_mm=_interval(-distances[0], distances[1]),
                             drive_margin_at_stop_mm=limit-last)
        if max_gap is not None:
            max_gap = min(max_gap, limit-g.stop_error_mm-g.overrun_mm)
    if any(w is None or w["drive_margin_at_stop_mm"] < 0 for w in windows.values()):
        issues.append("drive_stop_overrun")
    lower = need+g.operating_clearance_mm+g.stop_error_mm
    gap_range = _interval(lower, max_gap) if max_gap is not None else None
    if ("guide_stop_overrun" in issues or "stop_before_target" in issues or
            "guide_working_range" in issues or not budget["shared_projection"]):
        projection = None
    return dict(end_gaps_mm=ends, after_guide_reserve_mm=travel,
                end_margins_at_target_mm=[travel[0]+target[0], travel[1]-target[1]],
                stop_side=g.toward, nominal_gap_mm=gap, earliest_contact_mm=sign*first,
                worst_stop_mm=sign*last, operating_margin_mm=operating-need,
                raw_end_gap_at_worst_stop_mm=ends[side]-last, guide_margin_at_stop_mm=guide_margin,
                stop_side_gap_range_mm=gap_range, cases=windows, projection_with_stop_mm=projection,
                issues=issues, requires_recheck=True, adjustment_verified=False)
