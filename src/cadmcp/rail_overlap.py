"""Volume extrema of a translating strip clipped by disjoint circular openings."""
import math


def _segment(offset, radius):
    """Area of a disk to the left of a signed offset from its centre."""
    x = min(radius, max(-radius, offset))
    return x*math.sqrt(max(0., radius**2-x**2)) + radius**2*math.acos(-x/radius)


def strip_extrema(span, travel, bores, thickness, volume):
    """Bores are (axial centre, radius) in a single row, normal to the strip."""
    low, high = span
    start, end = travel
    holes = sorted(bores)
    if (not 1 <= len(holes) <= 128 or low >= high or not start <= 0 <= end or start == end
            or min(thickness, volume) <= 0 or any(r <= 0 for _, r in holes)
            or not all(map(math.isfinite, [low, high, start, end, thickness, volume,
                                            *(v for row in holes for v in row)]))
            or any(a+r >= b-s for (a, r), (b, s) in zip(holes, holes[1:]))):
        raise ValueError("expected a finite strip and axially separated holes")

    def at(q):
        losses = [thickness*(_segment(high+q-c, r)-_segment(low+q-c, r)) for c, r in holes]
        return dict(travel_mm=q, overlap_mm3=volume-math.fsum(losses), removed_mm3=math.fsum(losses))

    candidates = {start, end, 0.}
    # Between rim events each edge cuts at most one hole. The derivative of
    # lost area is the leading chord minus the trailing chord. Equal squared
    # chords give a linear equation. Coincident chords give a flat interval.
    for c, r in holes:
        a = c-low
        candidates.update((a-r, a+r, c-high-r, c-high+r))
        for d, s in holes:
            b = d-high
            if a != b and abs(a-b) < r+s:
                t = (a+b)/2 + (r*r-s*s)/(2*(b-a))
                if abs(t-a) <= r and abs(t-b) <= s:
                    candidates.add(t)
    rows = [at(q) for q in sorted(candidates) if start <= q <= end]
    smallest = min(rows, key=lambda row: row["overlap_mm3"])
    if smallest["overlap_mm3"] < -1e-6:
        raise ValueError("holes remove more material than the entire overlap")
    largest = max(rows, key=lambda row: row["overlap_mm3"])
    # Repeated holes can give equal peaks. Keep tied event positions even
    # when rounding at the rim changes which maximum wins by a few ulps.
    peaks = [row["travel_mm"] for row in rows if
             math.isclose(row["overlap_mm3"], largest["overlap_mm3"], rel_tol=1e-12, abs_tol=1e-10)]
    return dict(minimum=smallest, maximum=largest, peak_candidates_mm=peaks,
                reference=at(0.), endpoints=[at(start), at(end)], candidate_count=len(rows))
