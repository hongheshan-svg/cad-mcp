"""Exact nominal volume for the pickup seat, with or without a flush tail.

Only the resolved, ordered feature arrangement below is supported. Separate
the fork, side taps and end relief along X, then account for their common
bottom groove. No material is removed twice where the cuts overlap.
"""
from __future__ import annotations

from math import acos, fsum, hypot, isclose, isfinite, pi, sqrt


def _require(condition):
    if not condition:
        raise ValueError("unsupported pickup seat geometry")


def _shape(profile, slot=False):
    a, b, c, d = profile.bbox2d
    data = profile.data
    w, h = data["width"], data["length" if slot else "height"]
    u, v = data["center"]
    _require(all(isfinite(t) for t in (a, b, c, d, w, h, u, v)) and w > 0 and h > 0)
    if slot:
        _require(profile.shape == "slot" and data["angle"] == 90 and h > w)
        area = w * (h - w) + pi * (w / 2)**2
    else:
        _require(profile.shape == "rect" and data["corner_radius"] == 0)
        area = w * h
    _require(isclose(area, profile.area, rel_tol=1e-12))
    _require(all(abs(x - y) < 1e-9 for x, y in zip(
        (a, b, c, d), (u - w / 2, u + w / 2, v - h / 2, v + h / 2))))
    return a, b, c, d


def _corners(finish, x, low, high, z):
    _require(finish["type"] == "chamfer" and finish["edges"] == "points" and not finish.get("arc_count"))
    _require(sorted(finish["edge_points"]) == [(x, low, z), (x, high, z)] and finish["size"] > 0)
    return finish["size"]


def _centers(hole, count, face, at, normal):
    _require(hole.face == face and len(hole.instances) == count and hole.drill > 0)
    _require(hole.csink is None and hole.slot is None and hole.drill_point_exit_depth is None)
    for i in hole.instances:
        u, v = i.uv
        xyz = (u, v, at) if normal[2] else (u, at, v)
        _require(i.face == face and i.xyz == xyz and i.normal == normal)
        yield u, v


def _bore(hole, height, datum):
    _require(hole.type == "counterbore" and hole.through and hole.drill_point_depth == 0)
    diameter, depth = hole.cbore
    _require(diameter == hole.max_dia > hole.drill and 0 < depth < height)
    _require(hole.at == datum or (hole.at is None and (datum == 0 or hole.face == "top")))
    return diameter / 2, depth


def _segment(r, distance):
    # Area on the land outside the groove. Center must lie in the groove.
    if distance >= r:
        return 0.
    return r*r*acos(distance/r) - distance*sqrt(r*r - distance*distance)


def _volume(profile, t, pockets, holes, finishes):
    left, right, low, high = _shape(profile)
    tail = pockets[0] if len(pockets) == 7 else None
    rail, front, back, slot, mouth, end = pockets[1:] if tail is not None else pockets
    runner, mount, front_tap, back_tap = holes
    entry_finish, end_finish = finishes
    for cut in pockets:
        through = any(cut is p for p in (front, back, slot, mouth))
        _require(cut["face"] == ("bottom" if cut is rail or cut is tail else "top"))
        _require(cut["at"] is None and cut["through"] is through)
        _require(cut["depth"] == t if through else 0 < cut["depth"] < t)

    # The two overhanging bottom cuts, when present, share a common floor.
    a, b, gl, gh = _shape(rail["profile"])
    g = rail["depth"]
    _require(a <= left < right <= b and low < gl < gh < high)
    ex, ey, el, eh = _shape(end["profile"])
    _require(el <= low < high <= eh and left < ex < ey < right and end["depth"] < t - g)
    removed = [(right-left)*(gh-gl)*g, (ey-ex)*(high-low)*end["depth"]]
    datum, limit = 0., ex
    if tail is not None:
        tx, tr, tl, th = _shape(tail["profile"])
        _require(left < tx <= ex and tr >= right and tl <= low and th >= high and tail["depth"] == g)
        datum, limit = g, tx
        removed.append((right-tx)*((gl-low)+(high-gh))*g)

    # Chamfers cut two vertical edges on each end. Their triangles must
    # remain entirely on the original lands or entirely on the flush tail.
    ca = _corners(entry_finish, left, low, high, t/2)
    cb = _corners(end_finish, right, low, high, (t+datum)/2)
    _require(max(ca, cb) < min(gl-low, high-gh) and ey < right-cb)
    removed.extend([ca**2*t, cb**2*(t-datum)])

    # Only the mouth preceding the capsule cuts new material. Its overlap
    # must be inside the parallel portion, away from both semicircles.
    sx, sr, sl, sh = _shape(slot["profile"], slot=True)
    mx, mr, ml, mh = _shape(mouth["profile"])
    r = slot["profile"].data["width"]/2
    _require(mx <= left and left+ca < sx < mr <= sr and gl < sl and sh < gh)
    _require(sl+r < ml < mh < sh-r)
    removed.append((t-g)*(slot["profile"].area + (sx-left)*(mh-ml)))

    # Both side notches stop on the lands. Their blind drills, including
    # tips, stay inside this X strip and never meet across the mid-plane.
    nx, nr, nl, ny = _shape(front["profile"])
    bx, br, by, bh = _shape(back["profile"])
    _require((nx, nr) == (bx, br) and sr < nx < nr < limit)
    _require(nl <= low < ny < gl and gh < by < high <= bh)
    removed.append((nr-nx)*((ny-low)+(high-by))*t)
    tap_axes = []
    for hole, face, y, sign in ((front_tap, "front", ny, -1), (back_tap, "back", by, 1)):
        _require(hole.type == "tapped" and not hole.through and hole.cbore is None and hole.at == y)
        (x, z), = _centers(hole, 1, face, y, (0, sign, 0))
        r = hole.drill/2
        _require(nx+r < x < nr-r and g+r < z < t-r)
        _require(0 < hole.thread_depth <= hole.depth and hole.drill_point_depth > 0)
        _require(hole.depth + hole.drill_point_depth < (by-ny)/2)
        tap_axes.append((x, r))
        removed.append(pi*r*r*(hole.depth + hole.drill_point_depth/3))

    # Runner holes flank the tap strip. Both their bores and counterbores
    # are contained in the groove footprint.
    r, h = _bore(runner, t-g, t)
    _require(runner.depth == t)
    points = []
    for x, y in _centers(runner, 4, "top", t, (0, 0, 1)):
        _require(sr+r < x < limit-r and gl+r < y < gh-r)
        _require(all(abs(x-u) > r+s for u, s in tap_axes))
        _require(all(hypot(x-u, y-v) > 2*r for u, v in points))
        points.append((x, y))
        removed.append(pi*(r*r*h + (runner.drill/2)**2*(t-g-h)))

    # With no tail skim the bore starts at the original stock face. The
    # residual land segments are additional cuts above the full cylinder.
    total = t-end["depth"]
    r, h = _bore(mount, total-datum, datum)
    _require(mount.depth == t-datum and h+datum > g)
    points = []
    for x, y in _centers(mount, 2, "bottom", datum, (0, 0, -1)):
        _require(ex+r < x < ey-r and low+r < y < high-r and gl < y < gh)
        _require(all(hypot(x-u, y-v) > 2*r for u, v in points))
        points.append((x, y))
        removed.append(pi*(r*r*(h+datum-g) + (mount.drill/2)**2*(total-datum-h)))
        if tail is None:
            removed.append(g*(_segment(r, y-gl) + _segment(r, gh-y)))
    return profile.area*t - fsum(removed)


def pickup_seat_volume(profile, thickness, pockets, holes, finishes) -> float | None:
    """Return mm³ for the validated seat geometry, otherwise defer to the caller."""
    try:
        if not (len(pockets) in (6, 7) and len(holes) == 4 and len(finishes) == 2):
            return None
        volume = _volume(profile, thickness, pockets, holes, finishes)
    except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
        return None
    return volume if isfinite(volume) and volume > 0 else None
