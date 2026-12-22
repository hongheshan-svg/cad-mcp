"""Check every visible counterbore rim without deriving depth or face from circles."""
from collections import Counter
import math

from .thread_symbols import _TOL


def _dimensions(bore, seat, depth):
    return tuple(round(v, 5) for v in (bore, seat, depth))


def compare_rims(review, view):
    result = dict(status="unresolved", sites=[], depth_verified=False, face_verified=False,
                  placement_verified=False, production_release=False)
    annotations = review["pdf_seats"]
    if view is None or any(t.get("evidence") != "aligned_chinese_through" for t in annotations):
        return result
    scale, origin, matched = view
    rings = review["sheet_circles"]
    required = Counter(_dimensions(s["drill_mm"], *s["recess_mm"])
                       for s in matched.values() if s["recess_mm"])
    printed = Counter()
    for t in annotations:
        printed[_dimensions(t["bore_mm"], t["seat_mm"], t["depth_mm"])] += t["count"]
    result.update(sheet_scale=scale, origin_mm=origin, required_count=sum(required.values()),
                  printed_count=sum(printed.values()), callouts_match=printed == required)
    if printed != required:
        result["status"] = "callout_conflict"
        return result
    if any((seat-bore)*scale <= 4*_TOL for bore, seat, _ in required):
        return result

    used = set()
    for i, site in matched.items():
        center = rings[i]["center_mm"]
        expected = site["recess_mm"]
        outer = [j for j, c in enumerate(rings) if j not in matched
                 and c["diameter_mm"] > rings[i]["diameter_mm"]+2*_TOL
                 and math.dist(center, c["center_mm"]) <= _TOL]
        if not outer and not expected:
            continue
        row = dict(group=site["group"], index=site["index"], xy_mm=site["xy_mm"],
                   sheet_xy_mm=center, bore_mm=site["drill_mm"],
                   expected_rim_mm=expected[0] if expected else None,
                   observed_rims_mm=[round(rings[j]["diameter_mm"]/scale, 4) for j in outer])
        if not outer:
            row["status"] = "rim_not_found"
        elif len(outer) != 1 or outer[0] in used:
            row["status"] = "ambiguous"
        elif not expected:
            row["status"] = "unexpected_rim"
        elif abs(rings[outer[0]]["diameter_mm"]-expected[0]*scale) > 2*_TOL:
            row["status"] = "diameter_conflict"
        else:
            row["status"] = "candidate_match"
        used.update(outer)
        result["sites"].append(row)

    # An unassigned rim may indicate a displaced circle or a second view.
    result["unassigned_mm"] = [c["center_mm"] for j, c in enumerate(rings)
                               if j not in matched and j not in used
                               and any(abs(c["diameter_mm"]-d*scale) <= 2*_TOL for _, d, _ in required)]
    statuses = {row["status"] for row in result["sites"]}
    if "ambiguous" in statuses or result["unassigned_mm"]:
        return result
    if "unexpected_rim" in statuses or "diameter_conflict" in statuses:
        result["status"] = "pattern_conflict"
    elif "rim_not_found" in statuses:
        result["status"] = "incomplete"
    elif statuses == {"candidate_match"}:
        result["status"] = "candidate_match"
    return result


def registered_view(draft, review):
    """Register only by STEP drill geometry, retaining STEP draft coordinates."""
    from ..ir import PartSpec
    from ..ir.resolve import resolve_part
    from ..plate_layout import _layout, _rotate
    from .thread_symbols import _views

    result = dict(status="unresolved", production_release=False, placement_verified=False)
    rings = review.get("sheet_circles", [])
    if not rings:
        return result, None
    try:
        _, sites, _ = _layout(resolve_part(PartSpec.model_validate(draft["part"])))
    except ValueError:
        return result, None
    if not 3 <= len(sites) <= 128:
        return result, None
    unique = None
    for turn in range(4):
        rotated = [dict(s, xy_mm=_rotate(s["xy_mm"], turn), original=s) for s in sites]
        for scale, origin, hits in _views(rotated, rings):
            if unique is not None:
                return dict(result, status="ambiguous_view"), None
            unique = (turn, scale, origin, {i: s["original"] for i, s in hits.items()})
    if unique is None:
        return result, None
    turn, scale, origin, matched = unique
    result.update(status="candidate_view", rotation_deg=90*turn, sheet_scale=scale,
                  origin_mm=origin, drill_count=len(sites))
    return result, (scale, origin, matched)


def step_view(draft, review):
    result, view = registered_view(draft, review)
    if view is None:
        return result
    scale, origin, matched = view
    rings = review["sheet_circles"]
    if review["pdf_seats"]:
        result["counterbore_symbols"] = compare_rims(review, (scale, origin, matched))
    threads = review["pdf_threads"]
    if len(threads) == 1 and "pilot_mm" in threads[0]:
        t = threads[0]
        candidates = []
        for i, s in matched.items():
            if s["recess_mm"] or abs(s["drill_mm"]-t["pilot_mm"]) > 1e-5:
                continue
            arcs = rings[i]["outer_arcs_mm"]
            if len(arcs) == 1 and abs(arcs[0]-scale*t["nominal_mm"]) <= 2*_TOL:
                candidates.append(dict(group=s["group"], index=s["index"], xy_mm=s["xy_mm"],
                                       sheet_xy_mm=rings[i]["center_mm"]))
        result["thread_candidates"] = dict(sites=candidates, nominal_mm=t["nominal_mm"],
                                            printed_count=t["count"], count_matches=len(candidates) == t["count"],
                                            thread_confirmed=False)
    return result
