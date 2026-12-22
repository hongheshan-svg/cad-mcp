"""Trace stacked purchase callouts to individual holes, in PDF sheet mm."""
import math

from ..pdf_delivery import MM_PER_POINT

_EPS = .06


def anchor(text, match):
    left = text.get_charbox(match.start("top"))[0]
    _, base, right, _ = text.get_charbox(match.end("top")-1)
    if match.groupdict().get("reverse"):
        # The extra face marker can make the lower row wider than the upper one.
        left = min(left, text.get_charbox(match.start("bottom"))[0])
        right = max(right, text.get_charbox(match.end("bottom")-1)[2])
    return tuple(x*MM_PER_POINT for x in (left, right, base))


def _arrow(poly, elbow, tip):
    if not 4 <= len(poly) <= 20 or math.dist(poly[0], poly[-1]) > _EPS:
        return False
    dx, dy = (a-b for a, b in zip(elbow, tip))
    length = math.hypot(dx, dy)
    if length < 3:
        return False
    back, sides = [], []
    for x, y in poly[:-1]:
        x, y = x-tip[0], y-tip[1]
        if math.hypot(x, y) <= _EPS:
            continue
        back.append((x*dx+y*dy)/length)
        sides.append((x*dy-y*dx)/length)
    return (len(back) == len(poly)-2 and 1.3 <= min(back) <= max(back) <= 3
            and -.8 <= min(sides) < -.15 and .15 < max(sides) <= .8)


def trace(paths, anchors):
    """Require one shelf, one sloping segment and one closed arrow outline."""
    lines = [p for p in paths if len(p) == 2]
    arrows = [p for p in paths if 4 <= len(p) <= 20]
    if len(anchors) > 64 or len(lines) > 4096 or len(arrows) > 1024:
        return
    for item, (left, right, base) in anchors:
        shelves = [sorted(p) for p in lines if abs(p[0][1]-p[1][1]) <= _EPS
                   and abs(p[0][1]-base) <= .25 and left-3 <= min(x for x, y in p) <= left+.2
                   and right-.2 <= max(x for x, y in p) <= right+3]
        if len(shelves) != 1:
            continue
        legs = [(e, b) for e in shelves[0] for line in lines for a, b in (line, line[::-1])
                if math.dist(e, a) <= _EPS and abs(e[1]-b[1]) > 1]
        if len(legs) != 1:
            continue
        elbow, tip = legs[0]
        heads = [p for p in arrows if any(math.dist(tip, v) <= _EPS for v in p)]
        if sum(_arrow(poly, elbow, tip) for poly in heads) != 1:
            continue
        item["leader"] = dict(elbow_mm=elbow, tip_mm=tip)


def _target(leader, rings, matched, scale, item, nominal):
    tip, elbow = leader["tip_mm"], leader["elbow_mm"]
    dx, dy = (a-b for a, b in zip(tip, elbow))
    length = math.hypot(dx, dy)
    if length < 3:
        return None
    hits = []
    for ring in rings:
        x, y = (a-b for a, b in zip(ring["center_mm"], tip))
        if (abs(math.hypot(x, y)-ring["diameter_mm"]/2) <= _EPS
                and abs(x*dy-y*dx) <= _EPS*length and x*dx+y*dy > 0):
            hits.append(ring)
    if len(hits) != 1:
        return None
    hit = hits[0]
    sites = [s for i, s in matched.items()
             if math.dist(rings[i]["center_mm"], hit["center_mm"]) <= _EPS]
    if len(sites) != 1:
        return None
    site = sites[0]
    if "pilot_mm" in item:
        valid = (site["thread"] and nominal.get(site["group"]) == item["nominal_mm"]
                 and abs(site["drill_mm"]-item["pilot_mm"]) <= 1e-5
                 and abs(hit["diameter_mm"]-item["pilot_mm"]*scale) <= 2*_EPS)
    else:
        valid = (site["recess_mm"] and abs(site["drill_mm"]-item["bore_mm"]) <= 1e-5
                 and math.dist(site["recess_mm"], (item["seat_mm"], item["depth_mm"])) <= 1e-5
                 and any(abs(hit["diameter_mm"]-item[k]*scale) <= 2*_EPS for k in ("seat_mm", "bore_mm")))
    return dict(status="candidate_match" if valid else "target_conflict",
                xy_mm=site["xy_mm"], group=site["group"], index=site["index"],
                sheet_xy_mm=hit["center_mm"], tip_mm=tip)


def compare_leaders(reference, review, view):
    items = [t for t in review["pdf_threads"]+review.get("pdf_seats", [])
             if t.get("evidence") == "aligned_chinese_through"]
    rows = [dict(kind="thread" if "pilot_mm" in t else "counterbore",
                 status="unresolved", count=t["count"]) for t in items]
    rings = review.get("sheet_circles", [])
    if view is None or not any("leader" in t for t in items):
        return rows
    scale, _, matched = view
    nominal = {h.name: h.nominal for h in reference.holes if h.type == "tapped"}
    for row, item in zip(rows, items):
        if "leader" in item:
            row.update(_target(item["leader"], rings, matched, scale, item, nominal) or {})
    return rows
