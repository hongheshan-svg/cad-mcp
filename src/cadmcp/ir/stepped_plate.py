"""Closed-form mass of a polygonal plate with a milled strip on its underside."""
import math

from .prismatic_mass import _clipped_area
from .profile_clearance import rounded_boundary, segment_distance
from .resolve import _signed_poly_area, polygon_fillet_geometry


def stepped_geometry(profile, thickness, pockets, holes, finishes):
    """Return None outside the supported, non-overlapping cutter arrangement."""
    if profile.shape != "polygon" or len(pockets) not in (1, 2):
        return None
    steps = [p for p in pockets if p["face"] == "bottom" and p["profile"].shape == "rect"]
    if len(steps) != 1 or any(p.get("entry_flare") or p["at"] is not None or p["through"]
                              or not 0 < p["depth"] < thickness for p in pockets):
        return None
    step, = steps
    x0, x1, y0, y1 = profile.bbox2d
    a, b, c, split = step["profile"].bbox2d
    if step["profile"].data["corner_radius"] or not (a <= x0 and b >= x1 and c <= y0 < split < y1):
        return None
    lower = step["depth"]
    points = profile.outline
    # The cut-area sign and visibility of the split walls assume CCW order.
    if _signed_poly_area(points) <= 0:
        return None
    cut_area = _clipped_area(points, (x0, x1), (y0, split))
    norm, rounds = [], {}
    for finish in finishes:
        if finish["type"] != "fillet" or finish["edges"] != "points":
            return None
        r = finish["size"]
        sites = []
        for x, y, z in finish["edge_points"]:
            arc = polygon_fillet_geometry(points, (x, y), r)
            if not arc or (x, y) in rounds:
                return None
            _, (u, v) = arc
            if min(y, u[1], v[1]) <= split <= max(y, u[1], v[1]):
                return None
            base = lower if y < split else 0.
            if abs(z-(base+thickness)/2) > 1e-6:
                return None
            sites.append((x, y, thickness/2))
            rounds[x, y] = r
            if base:
                run = math.dist((x, y), u)
                cross = (u[0]-x)*(v[1]-y)-(u[1]-y)*(v[0]-x)
                cut_area += math.copysign(r*(run-r*math.atan2(run, r)), cross)
        norm.append(dict(finish, edge_points=sites))
    boundary = rounded_boundary(profile, thickness, norm)
    if boundary is None:
        return None
    distance, delta = boundary
    volume = (profile.area+delta)*thickness-cut_area*lower
    cuts = []
    for h in holes:
        if (h.face != "top" or not h.through or h.at is not None or h.type not in ("simple", "slot", "tapped")
                or h.csink or h.cbore or (h.type != "tapped" and h.drill != h.max_dia)):
            return None
        for instance in h.instances:
            u, v, _ = h.capsule(instance)
            r = h.drill/2
            if (min(u[1], v[1])-r <= split <= max(u[1], v[1])+r or distance(u, v)[0] <= r
                    or any(segment_distance(u, v, s, t) <= r+w for s, t, w in cuts)):
                return None
            cuts.append((u, v, r))
            length = thickness-(lower if u[1] < split else 0.)
            volume -= length*(math.pi*r*r+2*r*math.dist(u, v))
    relief = next((p for p in pockets if p is not step), None)
    if relief:
        pr = relief["profile"]
        if relief["face"] != "top" or pr.shape != "slot" or pr.data["angle"] % 180 != 90:
            return None
        x, y = pr.data["center"]
        r = pr.data["width"]/2
        half = pr.data["length"]/2-r
        u, v = (x, y-half), (x, y1)
        if not (split+r < u[1] < y1 <= y+half):
            return None
        # Exactly one straight upper edge must meet the tool. Stay clear of corner rounds.
        opening = 0
        for s, t in zip(points, points[1:]+points[:1]):
            if s[1] == t[1] == y1 and min(s[0], t[0]) < x-r and x+r < max(s[0], t[0]):
                opening += 1
            elif segment_distance(s, t, u, v) <= r:
                return None
            if s in rounds and segment_distance(s, s, u, v) <= r+rounds[s]:
                return None
        if opening != 1 or any(segment_distance(u, v, s, t) <= r+w for s, t, w in cuts):
            return None
        volume -= (2*r*(y1-u[1])+math.pi*r*r/2)*relief["depth"]
    return dict(volume=volume, step=step, split=split, lower=lower, rounds=rounds, cuts=cuts,
                relief=relief, planar_finishes=norm)
