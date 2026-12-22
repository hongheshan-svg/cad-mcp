"""Two section outlines of a plate with a single end-open milled seat."""
import math
from dataclasses import replace

from .profile_clearance import rounded_boundary, segment_distance
from .resolve import end_groove_axis


def _rim(profile, pocket):
    """Splice the four pocket vertices into the edge it opens onto."""
    u0, u1, v0, v1 = pocket["profile"].bbox2d
    path = []
    for i, b in enumerate(profile.outline):
        a = profile.outline[i-1]
        for j, (ends, limits) in enumerate((((u0, u1), (v0, v1)), ((v0, v1), (u0, u1)))):
            if a[j] != b[j]:
                continue
            for end, root in (ends, ends[::-1]):
                if abs(a[j]-end) > 1e-8:
                    continue
                left, right = limits if a[1-j] < b[1-j] else limits[::-1]
                corners = [(end, left), (root, left), (root, right), (end, right)]
                path.extend((y, x) if j else (x, y) for x, y in corners)
        path.append(b)
    return replace(profile, shape="polygon", outline=path)


def channel_sections(profile, thickness, pocket, holes, finishes):
    """Return signed finish volumes and hole lands only for independent, complete cuts."""
    d = pocket["depth"]
    if (profile.shape != "rect" or not 0 < d < thickness or pocket["through"]
            or pocket.get("entry_flare") or not end_groove_axis(profile, pocket)):
        return None
    top = pocket["face"] == "top"
    floor = thickness-d if top else d
    rim_mid = thickness-d/2 if top else d/2
    rim_profile = _rim(profile, pocket)
    if len(rim_profile.outline) != 8:
        return None
    base, rim = [], []
    for f in finishes:
        if f["edges"] != "points" or f.get("arc_count"):
            return None
        for x, y, z in f["edge_points"]:
            outer = any(math.dist((x, y), xy) < 1e-7 for xy in profile.outline)
            if abs(z-(thickness/2 if outer else rim_mid)) > 1e-7:
                return None
            edge = dict(f, edge_points=[(x, y, thickness/2)])
            if outer:
                base.append(edge)
            rim.append(edge)
    bottom = rounded_boundary(profile, thickness, base)
    upper = rounded_boundary(rim_profile, thickness, rim)
    if not bottom or not upper:
        return None
    openings = []
    cutters = []
    for h in holes:
        on_floor = h.at is not None
        if (not h.through or h.face not in ("top", "bottom") or h.drill_point_depth
                or (on_floor and (h.face != pocket["face"] or abs(h.at-floor) > 1e-7))):
            return None
        for inst in h.instances:
            a, b, radius = h.capsule(inst)
            land = bottom[0](a, b)[0]-radius
            clearance = upper[0](a, b)[0]
            # The floor holes must lie wholly in the opening. A shank
            # through the full stock must lie in material on both sections.
            rim_land = (-clearance if on_floor else clearance)-radius
            if min(land, rim_land) <= 1e-7 or any(
                    segment_distance(a, b, u, v) <= radius+r+1e-7 for u, v, r in cutters):
                return None
            cutters.append((a, b, radius))
            openings.append(dict(name=h.name, index=inst.index, floor_start=on_floor,
                                 outer_wall_mm=land, rim_gap_mm=rim_land))
    delta = bottom[1]*(thickness-d) + upper[1]*d
    return dict(finish_delta_mm3=delta, openings=openings)
