"""Find dimensioned edges and test circular BOM leaders in printed sheet coordinates."""
from collections import defaultdict
from dataclasses import dataclass
import math

from .balloon_layout import _clear, _identity, _TIP_ERROR
from .detailing import _leaders_cross, _seg_point_dist


@dataclass(frozen=True)
class Dimension:
    axis: int  # 0 = vertical line (a fixed paper X), 1 = horizontal
    coordinate: float
    low: float
    high: float
    inward: int
    boundary: float | None

    def point(self, offset, along):
        return (offset, along) if self.axis == 0 else (along, offset)

    def segment(self):
        return self.point(self.coordinate, self.low), self.point(self.coordinate, self.high)


def _closed_base(a, b, axis, adjacent):
    """Straight or faceted, rounded arrow backs. Do not bridge gaps or leave the cap."""
    width = a[axis]-b[axis]
    seen, pending = {a}, [a]
    while pending and len(seen) <= 32:
        point = pending.pop()
        for q in adjacent[point]:
            if q == b:
                return True
            if (q not in seen and b[axis] <= q[axis] < point[axis]
                    and abs(q[1-axis]-a[1-axis]) <= .6*width):
                pending.append(q)
                seen.add(q)
    return False


def _arrow(tip, toward, axis, adjacent):
    """Require two flanks and the closed base of an axial, inward-facing arrow."""
    other = 1-axis
    if len(adjacent[tip]) > 16:
        return None
    for a in sorted(adjacent[tip]):
        depth = (a[other]-tip[other])*toward
        width = a[axis]-tip[axis]
        if not (.8 <= depth <= 6 and .065*depth <= width <= .32*depth):
            continue
        for b in sorted(adjacent[tip]):
            if (b[axis] < tip[axis] and abs(a[other]-b[other]) <= .06
                    and abs(b[axis]+width-tip[axis]) <= .08 and _closed_base(a, b, axis, adjacent)):
                return depth, width
    return None


def dimension_lines(lines):
    """Accept a span only with paired arrowheads and two extension lines to the same side."""
    adjacent = defaultdict(set)
    by_axis = [set(), set()]
    for a, b in lines:
        if not 0 < math.dist(a, b):
            continue
        a, b = (tuple(round(c, 3) for c in p) for p in (a, b))
        adjacent[a].add(b)
        adjacent[b].add(a)
        for k in range(2):
            if a[k] == b[k] and abs(a[1-k]-b[1-k]) >= 2:
                by_axis[k].add(((a[k]+b[k])/2, *sorted((a[1-k], b[1-k]))))
    result = []
    comparisons = 0
    for k in range(2):
        for coord, lo, hi in sorted(by_axis[k]):
            if hi-lo < 12:
                continue
            dim = Dimension(k, coord, lo, hi, 1, None)
            a, b = dim.segment()
            left = _arrow(a, 1, k, adjacent)
            right = _arrow(b, -1, k, adjacent)
            if not left or not right or math.dist(left, right) > .15:
                continue
            comparisons += 2*len(by_axis[1-k])+len(by_axis[k])
            if comparisons > 10_000_000:
                raise ValueError("too many potential dimension boundaries")
            sides = []
            for end in (lo, hi):
                directions = set()
                for fixed, start, stop in by_axis[1-k]:
                    if abs(fixed-end) <= .1 and start-.05 <= coord <= stop+.05:
                        if coord-start <= 4 and stop-coord >= max(2, 1.5*(coord-start)):
                            directions.add(1)
                        if stop-coord <= 4 and coord-start >= max(2, 1.5*(stop-coord)):
                            directions.add(-1)
                sides.append(directions)
            if len(sides[0]) != 1 or sides[0] != sides[1]:
                continue
            side, = sides[0]
            # Only the nearest long parallel stroke is a candidate boundary. Short
            # marks, unrecognised text and intervening geometry are checked on the raster.
            distances = [(x-coord)*side for x, low, high in by_axis[k]
                         if .2 < (x-coord)*side <= 50 and min(high, hi)-max(low, lo) >= min(12., (hi-lo)/3)]
            boundary = coord + min(distances)*side if distances else None
            result.append(Dimension(k, coord, lo, hi, side, boundary))
    return result


def _intersects(start, tip, line):
    a, b = line.segment()
    return (_leaders_cross(start, tip, a, b) or min(_seg_point_dist(p, a, b) for p in (start, tip)) <= .05
            or min(_seg_point_dist(p, start, tip) for p in (a, b)) <= .05)


def _axis_name(line):
    return dict(axis="xy"[line.axis], coordinate_mm=line.coordinate, span_mm=[line.low, line.high],
                boundary_mm=line.boundary)


def _observations(page):
    rows = page["balloons"]
    if not 1 <= len(rows) <= 150 or len(set(map(_identity, rows))) != len(rows):
        raise ValueError("expected 1 to 150 uniquely named balloons")
    centers, radii, native, printed = [], [], [], []
    for row in rows:
        if (row["status"] != "clear" or row["printed_item"]["status"] != "verified"
                or row["printed_item"]["text"] != row["item"] or not row.get("native_tip_mm")
                or not row.get("radial_stroke_mm") or not all(_identity(row))):
            raise ValueError(f"{row['item']}: requires verified text, native tip and one straight printed leader")
        start, tip = row["radial_stroke_mm"]
        left, bottom, right, top = row["circle_bounds_mm"]
        center = (left+right)/2, (bottom+top)/2
        radius = max(right-left, top-bottom)/2
        points = [center, start, tip, row["native_tip_mm"], row["position_mm"]]
        if (any(len(p) != 2 or not all(math.isfinite(c) for c in p) for p in points)
                or not 0 < min(right-left, top-bottom) <= 2*radius <= 40
                or abs(math.dist(center, start)-radius) > .5 or math.dist(tip, points[3]) > _TIP_ERROR):
            raise ValueError(f"{row['item']}: inconsistent balloon geometry")
        centers.append(center)
        radii.append(radius)
        native.append(points[3])
        printed.append(tip)
    return centers, radii, native, printed


# The SW arrow on the default BOM style extends about 4 mm back from the
# tip. Keep an extra millimetre of visible straight leader on strip moves.
_MIN_LEADER_MM = 5.


def plan_clearance(page, dimensions, tables, clearance, blank):
    """Search equal-pitch rows in observed strips. No reassignment of leader targets."""
    if not .1 <= clearance <= 10:
        raise ValueError("paper clearance must be 0.1 to 10 mm")
    rows = page["balloons"]
    centers, radii, native, printed = _observations(page)
    frame = page["frame_bounds_mm"]
    if (not frame or len(frame) != 4 or not all(math.isfinite(c) for c in frame)
            or frame[0] >= frame[2] or frame[1] >= frame[3]):
        raise ValueError("missing verified drawing frame")
    keys = {_identity(row): i for i, row in enumerate(rows)}
    active = {keys[_identity(m)] for issue in page.get("leader_conflicts", []) for m in issue["members"]}
    issues, relevant = [], []
    for d in dimensions:
        for i, row in enumerate(rows):
            gap = _seg_point_dist(centers[i], *d.segment()) - radii[i]
            cross = _intersects(*row["radial_stroke_mm"], d)
            if gap < clearance or cross:
                issues.append(dict(item=row["item"], view=row["view"], dimension=_axis_name(d),
                                   circle_gap_mm=round(gap, 4), leader_intersects=cross))
                active.add(i)
                if d not in relevant:
                    relevant.append(d)
    report = dict(status="review_required", clearance_mm=clearance, dimension_lines=list(map(_axis_name, dimensions)),
                  issues=issues, leader_conflicts=page.get("leader_conflicts", []),
                  production_release=False, automatic_edit=False)
    short = []
    for i, row in enumerate(rows):
        length = math.dist(*row["radial_stroke_mm"])
        if length >= _MIN_LEADER_MM:
            continue
        short.append(dict(item=row["item"], view=row["view"], length_mm=length))
        active.add(i)
        for d in dimensions:
            k = d.axis
            if (d.boundary is not None and d.low < centers[i][1-k] < d.high
                    and min(d.coordinate, d.boundary) < centers[i][k] < max(d.coordinate, d.boundary)
                    and d not in relevant):
                relevant.append(d)
    if short:
        report.update(short_leaders=short, minimum_leader_mm=_MIN_LEADER_MM)
    if not dimensions:
        return dict(report, reason="no_supported_dimension")
    if not active:
        return dict(report, status="no_detected_conflict")
    if len(active) > 6 or len({(_identity(rows[i])[:2]) for i in active}) != 1 or len(relevant) > 12:
        return dict(report, reason="split_by_view_or_review_manually")
    best = None
    radius = max(radii[i] for i in active)
    for d in relevant:
        k = d.axis
        if d.boundary is None:
            continue
        # A pair of narrow plates can end well before the first long parallel
        # line. Only shrink the strip, using both measured attachment points.
        depth = min((d.boundary-d.coordinate)*d.inward,
                    min((tips[i][k]-d.coordinate)*d.inward for i in active for tips in (native, printed)))
        if depth/2 < radius+clearance+.2:
            continue
        order = sorted(active, key=lambda i: (native[i][1-k], _identity(rows[i])))
        side = d.coordinate+d.inward*depth/2
        first = math.ceil(d.low+radius+clearance+1)
        last = math.floor(d.high-radius-clearance-1)
        if last-first > 2500:
            continue
        slots = {s: d.point(side, s) for s in range(first, last+1)}
        free = {s for s, pt in slots.items() if blank(pt, radius+clearance+.2)}
        # If the old leader spans the inner row, offset toward the tip,
        # keeping the circle and its clearance inside both extension lines.
        if not free and len(order) == 1 and depth < abs(d.boundary-d.coordinate)-.1:
            side = d.coordinate+d.inward*(depth-radius-clearance-.55)
            if abs(side-d.coordinate) >= radius+clearance+.2:
                slots = {s: d.point(side, s) for s in slots}
                free = {s for s, pt in slots.items() if blank(pt, radius+clearance+.2)}
        min_pitch = math.ceil(2*radius+2*clearance+1)
        for pitch in range(min_pitch, min_pitch+(6 if len(order) > 1 else 1)):
            for start in sorted(free):
                row = [start+j*pitch for j in range(len(order))]
                if not free.issuperset(row):
                    continue
                placed = centers.copy()
                for i, s in zip(order, row, strict=True):
                    placed[i] = slots[s]
                score = (sum(math.dist(placed[i], native[i]) for i in order),
                         sum(math.dist(placed[i], centers[i]) for i in order))
                if best and score >= best[0]:
                    continue
                if any(_seg_point_dist(placed[i], *line.segment()) < radii[i]+clearance+.2
                       or any(_intersects(placed[i], tips[i], line) for tips in (native, printed))
                       for line in dimensions for i in order):
                    continue
                if any(math.dist(placed[i], tips[i]) < radii[i]+_MIN_LEADER_MM+.25
                       for tips in (native, printed) for i in order):
                    continue
                if not all(_clear(placed, radii, tips, active, frame, tables) for tips in (native, printed)):
                    continue
                best = score, placed, d, pitch
    if not best:
        return dict(report, reason="no_clear_row")
    _, placed, d, pitch = best
    edits = []
    for i in sorted(active):
        sheet, view, name = _identity(rows[i])
        position = [round(rows[i]["position_mm"][k]+placed[i][k]-centers[i][k], 3) for k in range(2)]
        edits.append(dict(op="rebuild_bom_balloon", mode="move", sheet=sheet, view=view, name=name,
                          position_mm=position))
    return dict(report, status="simulation_only", dimension=_axis_name(d), pitch_mm=pitch,
                items=[rows[i]["item"] for i in sorted(active)], proposed_edits=edits)


def scan_clearance(data, page, tables, clearance):
    from contextlib import closing
    import pypdfium2 as pdfium
    from .pdf_delivery import _PDFIUM_LOCK, MM_PER_POINT, _drawing_lines

    def require(ok, message):
        if not ok:
            raise ValueError(message)

    with _PDFIUM_LOCK, closing(pdfium.PdfDocument(data)) as doc:
        require(len(doc) == 1 and page["page"] == 1, "single page required")
        with closing(doc[0]) as sheet:
            left, bottom, right, top = (x*MM_PER_POINT for x in sheet.get_bbox())
            require(0 < right <= 2500 and 0 < top <= 2500 and abs(left)+abs(bottom) < .001
                   and sheet.get_rotation() == 0, "expected unrotated sheet at origin")
            lines = []
            for line in _drawing_lines(sheet, (-1, -1, right+1, top+1)):
                if len(lines) == 250000:
                    raise ValueError("too many drawing segments")
                lines.append(line)
            dimensions = dimension_lines(lines)
            require(len(dimensions) <= 500, "too many dimension candidates")
            scale = min(6., math.sqrt(16_000_000/(right*top)))
            with closing(sheet.render(scale=scale*MM_PER_POINT, grayscale=True)) as bitmap, closing(bitmap.to_pil()) as image:
                def blank(pt, margin):
                    x, y = pt
                    box = (math.floor((x-margin)*scale), math.floor((top-y-margin)*scale),
                           math.ceil((x+margin)*scale), math.ceil((top-y+margin)*scale))
                    with image.crop(box) as region:
                        if region.getextrema()[0] >= 245:
                            return True
                    # Cover the actual circular clearance, including every
                    # pixel cell it touches. Square corners are outside it.
                    cx, cy, radius = x*scale, (top-y)*scale, margin*scale
                    for j in range(box[1], box[3]):
                        dy = max(0., cy-j-1, j-cy)
                        half = math.sqrt(max(0., radius**2-dy**2))
                        with image.crop((math.floor(cx-half), j, math.ceil(cx+half), j+1)) as strip:
                            if strip.getextrema()[0] < 245:
                                return False
                    return True

                return plan_clearance(page, dimensions, tables, clearance, blank)
