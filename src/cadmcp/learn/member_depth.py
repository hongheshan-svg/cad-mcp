"""Screen depth callouts on the independently registered landmark group."""
import math
import re

from ..pdf_delivery import MM_PER_POINT
from .member_threads import _DIAM, _POS, _matches, _rings, thread_support
from .purchase_leaders import _arrow, anchor

_DEPTH = re.compile(r"(?<![\d.])(?P<top>(\d+) *[x×] *M(\d+(?:\.\d+)?) *- *(\dH) +(\d+(?:\.\d+)?))"
                    r" *[\r\n]+ *[Ø⌀]? *(\d+(?:\.\d+)?) +(\d+(?:\.\d+)?)(?![\d.])")


def _depth_symbol(lines, left, right, bottom, top):
    # A centered crossbar, vertical stem and two strokes meeting at its lower tip.
    local = [line for line in lines if all(left < x < right and bottom-.6 <= y <= top+.6 for x, y in line)]
    if len(local) != 4:
        return False
    for line in local:
        tip, head = sorted(line, key=lambda p: p[1])
        length = head[1]-tip[1]
        if abs(head[0]-tip[0]) > .05 or length < 1:
            continue
        parts = set()
        for other in local:
            if other is line:
                continue
            a, b = sorted(other)
            if (abs(a[1]-head[1]) < .05 and abs(b[1]-head[1]) < .05
                    and abs((a[0]+b[0])/2-head[0]) < .05 and .8*length < b[0]-a[0] < 1.2*length):
                parts.add("bar")
            for point, end in (other, other[::-1]):
                if (math.dist(point, tip) < .05 and .2*length < end[1]-tip[1] < .65*length
                        and .2*length < abs(end[0]-tip[0]) < .6*length):
                    parts.add("left" if end[0] < tip[0] else "right")
        if len(parts) == 3:
            return True
    return False


def _leader(text, match, paths):
    lines = [p for p in paths if len(p) == 2]
    if len(lines) > 4096:
        return None
    for before, after in ((4, 5), (6, 7)):
        left = text.get_charbox(match.end(before)-1)[2]
        right, bottom, _, top = text.get_charbox(match.start(after))
        if not _depth_symbol(lines, *(v*MM_PER_POINT for v in (left, right, bottom, top))):
            return None
    left, right, base = anchor(text, match)
    shelves = [sorted(p) for p in lines if abs(p[0][1]-p[1][1]) < .05
               and left-3 < min(x for x, _ in p) <= left+.2 and right-.2 <= max(x for x, _ in p) < right+3
               and 0 < base-p[0][1] < 1.2]
    if len(shelves) != 1:
        return None
    legs = [(e, a) for e in shelves[0] for line in lines if sorted(line) != shelves[0]
            for a, b in (line, line[::-1]) if math.dist(b, e) < .05 and math.dist(a, e) > 3]
    if len(legs) != 1:
        return None
    elbow, tip = legs[0]
    if sum(_arrow(p, elbow, tip) for p in paths if any(math.dist(tip, v) < .04 for v in p)) != 1:
        return None
    return tip


def _entry(bodies, boxes, point, axis, sign, pilot, nominal):
    from OCP.BRepTools import BRepTools
    from OCP.TopAbs import TopAbs_FACE, TopAbs_WIRE
    from .locator_walls import _items, _profile
    from .step_pair import _bounds

    across = [i for i in range(3) if i != axis]
    nearby = [i for i, (lo, hi) in enumerate(boxes)
              if all(lo[j]-nominal/2 <= point[j] <= hi[j]+nominal/2 for j in across)]
    boundary = max(sign*boxes[i][sign > 0][axis] for i in nearby)
    mouths = []
    for i in nearby:
        if abs(sign*boxes[i][sign > 0][axis]-boundary) > 1e-5:
            continue
        for face in _items(bodies[i], TopAbs_FACE, "Face"):
            if any(abs(sign*p[axis]-boundary) > 1e-5 for p in _bounds(face)):
                continue
            outer = BRepTools.OuterWire_s(face)
            for wire in _items(face, TopAbs_WIRE, "Wire"):
                if wire.IsSame(outer):
                    continue
                profile = _profile(wire)
                if (profile and profile["kind"] == "round" and abs(profile["width_mm"]-pilot) < 1e-5
                        and all(abs(profile["center_mm"][j]-point[j]) < 1e-5 for j in across)):
                    mouths.append((i+1, profile["center_mm"]))
    if len(mouths) != 1:
        raise ValueError("expected one coaxial outer pilot rim")
    return mouths[0][0], mouths[0][1], nearby


def _site(bodies, boxes, point, axis, sign, pilot, nominal, depth, tail):
    entry, origin, nearby = _entry(bodies, boxes, point, axis, sign, pilot, nominal)
    inward = [0, 0, 0]
    inward[axis] = -sign
    inner = pilot + (nominal-pilot)/15
    evidence = thread_support([bodies[i] for i in nearby], origin, inward, depth, inner, nominal, tail)
    spans = evidence["equivalent_mm_by_body"]
    last = evidence["tail_mm_by_body"]
    return dict(entry_body=entry, origin_mm=origin, inner_witness_mm=inner, tail_mm=tail,
                contributions=[dict(body_index=i+1, equivalent_mm=v, tail_equivalent_mm=t)
                               for i, v, t in zip(nearby, spans, last) if v or t],
                status="empty_tail" if not any(last) else "review_required")


def review_depth(bodies, members, text, content, paths, transform, side, pilot, tail):
    from .step_pair import _bounds

    axis = "xyz".index(side[1])
    sign = 1 if side[0] == "+" else -1
    bands = [(m["body_index"], b["mouth_mm"]) for m in members for b in m["side_bands"]
             if b["side"] == side and abs(b["diameter_mm"]-pilot) < 1e-5]
    rings, _ = _rings(paths)
    scale = transform[2]
    centers = [p for p, width in rings if abs(width-pilot*scale) <= _DIAM]
    hits = _matches([[v for i, v in enumerate(p) if i != axis] for _, p in bands], centers, transform)
    if not hits:
        raise ValueError("missing or ambiguous depth landmarks")
    candidates = []
    for m in _DEPTH.finditer(content):
        if int(m[2]) != len(hits) or abs(float(m[6])-pilot) > 1e-5:
            continue
        nominal, depth, drill = map(float, (m[3], m[5], m[7]))
        if not all(math.isfinite(x) for x in (nominal, depth, drill)) or not (nominal > pilot and 0 < tail <= depth <= drill):
            continue
        tip = _leader(text, m, paths)
        if not tip:
            continue
        near = [p for p, width in rings if abs(math.dist(p, tip)-width/2) <= _POS]
        if len(near) == 1 and near[0] in [centers[i] for i in hits]:
            candidates.append((m[0], nominal, depth, drill, near[0]))
    if len(candidates) != 1:
        raise ValueError("missing or ambiguous depth symbols or leader")
    note, nominal, depth, drill, target = candidates[0]
    boxes = [_bounds(s) for s in bodies]
    rows = []
    for (index, point), i in zip(bands, hits):
        row = _site(bodies, boxes, point, axis, sign, pilot, nominal, depth, tail)
        rows.append(dict(**row, member_body=index, sheet_mm=centers[i], leader_target=centers[i] == target))
    return dict(text=note, nominal_mm=nominal, thread_depth_mm=depth, pilot_depth_mm=drill,
                sites=rows, thread_confirmed=False, production_release=False)
