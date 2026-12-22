"""Screen a hole entry against perpendicular through cuts in rectangular stock."""
from .resolve import FACE_NORMAL, face_point, point_in_polygon


def _sections(outline, plane):
    """Closed slice intervals, retaining isolated contacts and gaps in concave cuts."""
    hits = set()
    for (x, y), (u, v) in zip(outline, outline[1:] + outline[:1]):
        if abs(x - plane) < 1e-7:
            hits.add(y)
        if (x - plane) * (u - plane) < 0:
            hits.add(y + (plane - x) / (u - x) * (v - y))
    levels = sorted(hits)
    if not levels:
        return
    start = levels[0]
    for lo, hi in zip(levels, levels[1:]):
        mid = (lo + hi) / 2
        boundary = any(abs(x - plane) < 1e-7 and abs(u - plane) < 1e-7
                       and min(y, v) <= mid <= max(y, v)
                       for (x, y), (u, v) in zip(outline, outline[1:] + outline[:1]))
        if not boundary and not point_in_polygon((plane, mid), outline):
            yield start, lo
            start = hi
    yield start, levels[-1]


def opening_cuts(part, hole, inst):
    """Signed entry-plane projection only. No depth, fillet or tolerance credit."""
    normal = next(i for i, v in enumerate(inst.normal) if v)
    u, v, radius = hole.capsule(inst)
    a, b = (face_point(hole.face, pt, part.bbox, hole.at) for pt in (u, v))
    contacts = []
    for pk in part.pockets:
        if not pk.get("through") or pk.get("at") is not None or pk["profile"].shape != "polygon":
            continue
        other = next(i for i, v in enumerate(FACE_NORMAL[pk["face"]]) if v)
        if other == normal:
            continue
        k = 3 - normal - other
        rim = [face_point(pk["face"], uv, part.bbox) for uv in pk["profile"].outline]
        section = _sections([(pt[normal], pt[k]) for pt in rim], inst.xyz[normal])
        gap = min((max(lo - max(a[k], b[k]), min(a[k], b[k]) - hi) - radius
                   for lo, hi in section), default=None)
        if gap is not None:
            contacts.append(dict(pocket=pk["name"], projected_gap_mm=gap))
    return contacts
