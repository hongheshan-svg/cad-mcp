"""Pair opposite through counterbores only when one intact pilot joins both seats."""
from collections import defaultdict


def opposed_seats(holes, thickness):
    by_center = defaultdict(list)
    for h in holes:
        if (h.cbore and h.through and h.at is None and h.face in ("top", "bottom")
                and not (h.slot or h.plate_box or h.sheet_base_box)):
            for i in h.instances:
                by_center[i.uv].append((h, i))
    result = {}
    for sites in by_center.values():
        if len(sites) != 2:
            continue
        (a, i), (b, j) = sites
        if (a.face != b.face and a.drill == b.drill
                and a.cbore[1]+b.cbore[1] < thickness-1e-6):
            result[a.name, i.index] = b, j
            result[b.name, j.index] = a, i
    return result
