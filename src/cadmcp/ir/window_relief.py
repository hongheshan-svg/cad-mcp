"""Volume corrections for through windows above non-overlapping bottom reliefs."""
import math
from itertools import combinations


def _area(a, b):
    return (max(0., min(a[1], b[1])-max(a[0], b[0])) *
            max(0., min(a[3], b[3])-max(a[2], b[2])))


def window_relief_delta(profile, thickness, pockets, finishes):
    """Undo double subtraction of window stock, then finish local vertical edges.

    Returns None outside this family. Round through shanks are handled separately
    by the existing groove overlap calculation.
    """
    if any(p.shape != "rect" or p.data["corner_radius"] for p in [profile, *(q["profile"] for q in pockets)]):
        return None
    outer = profile.bbox2d
    windows, lands = [], []
    for q in pockets:
        rect = q["profile"].bbox2d
        if q["at"] is not None or abs(_area(outer, rect)-q["profile"].area) > 1e-7:
            return None
        if q["face"] == "top" and q["through"]:
            if any(abs(a-b) < 1e-8 for a, b in zip(rect, outer, strict=True)):
                return None
            windows.append(rect)
        elif q["face"] == "bottom" and not q["through"] and 0 < q["depth"] < thickness:
            lands.append((rect, q["depth"]))
        else:
            return None
    if not lands or not windows and len(lands) < 2:
        return None
    for group in (windows, [r for r, _ in lands]):
        if any(_area(a, b) > 1e-8 for a, b in combinations(group, 2)):
            return None

    delta = sum(_area(w, r)*depth for w in windows for r, depth in lands)
    seen = set()
    for f in finishes:
        if f["edges"] not in ("points", "outer_vertical") or f["type"] not in ("fillet", "chamfer"):
            return None
        s = f["size"]
        full = f["edges"] == "outer_vertical"
        points = [(x, y, None) for x in outer[:2] for y in outer[2:]] if full else f["edge_points"]
        for x, y, z in points:
            corners = [r for r in [outer, *windows] if x in r[:2] and y in r[2:]]
            if len(corners) != 1 or (x, y) in seen:
                return None
            seen.add((x, y))
            a, b, c, d = corners[0]
            if 2*s >= min(b-a, d-c):
                return None
            # The whole corner square must have a single floor height.
            square = (a if x == a else b-s, a+s if x == a else b,
                      c if y == c else d-s, c+s if y == c else d)
            floors = [(depth, _area(square, r)) for r, depth in lands if _area(square, r) > 0]
            floor = 0.
            if floors:
                floor = floors[0][0]
                if (any(h != floor for h, _ in floors) or
                        not math.isclose(sum(area for _, area in floors), s*s, abs_tol=1e-9)):
                    return None
            if z is not None and not floor < z < thickness:
                return None
            area = s*s*(1-math.pi/4 if f["type"] == "fillet" else .5)
            # Outer vertical finishes were already subtracted at full height.
            if full:
                delta += area*floor
            else:
                delta += (-1 if corners[0] == outer else 1)*area*(thickness-floor)
    return delta
