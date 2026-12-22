"""Pairwise nominal clearance of opposed parallel conical drills in one frame."""
from __future__ import annotations

from itertools import combinations
import math

from .profile_clearance import segment_distance


def opposed_gap(a, b):
    """Project onto the plane containing both axes, preserving the 3D minimum.

    Each meridian point is on or inside its actual cut. Orthogonal projection
    into this plane stays inside the respective meridian, so the minimum over
    the two sections is also a minimum over the solids of revolution.
    """
    u, v = a["inward"], b["inward"]
    la, lb = math.hypot(*u), math.hypot(*v)
    if not la or not lb or math.hypot(*(x/la+y/lb for x, y in zip(u, v, strict=True))) > 1e-10:
        return None
    u = tuple(x/la for x in u)
    if not all(map(math.isfinite, u)):
        return None
    delta = [y-x for x, y in zip(a["rim_center_mm"], b["rim_center_mm"], strict=True)]
    span = math.fsum(x*y for x, y in zip(delta, u))
    if span <= 0:
        return None
    offset = math.hypot(*(x-span*y for x, y in zip(delta, u)))
    ra, rb = a["pilot_diameter_mm"]/2, b["pilot_diameter_mm"]/2
    # Only pairs with overlapping or tangent footprints at the entry planes.
    if offset > ra+rb+1e-8:
        return None
    da, db = a["straight_depth_mm"], b["straight_depth_mm"]
    ta, tb = a["tip"]["length_mm"], b["tip"]["length_mm"]
    # At fixed transverse offset, put as much of that offset as possible
    # on the shallower cone slope. This maximizes combined axial reach.
    (m, r), (n, _) = sorted(((ta/ra, ra), (tb/rb, rb)))
    axial = span-da-db-ta-tb + min(offset, r)*m + max(0., offset-r)*n
    # The Minkowski sum of the two meridians has two sloping front edges.
    # Measure from the relative entry point to this sum for the shortest gap.
    apex = (da+db+ta+tb, 0.)
    bend = (apex[0]-m*r, r)
    base = (da+db, ra+rb)
    p = (span, offset)
    gap = 0. if axial <= 0 else min(segment_distance(p, p, apex, bend), segment_distance(p, p, bend, base))
    return dict(entry_span_mm=span, axis_offset_mm=offset, straight_end_gap_mm=span-da-db,
                signed_axial_gap_mm=axial, cut_gap_mm=gap,
                status="contact_or_overlap" if gap <= 1e-6 else "separate")


def step_opposed_pairs(pilots):
    rows = []
    for a, b in combinations(pilots, 2):
        if (row := opposed_gap(a, b)) is not None:
            rows.append(dict(rim_edges=[a["rim_edges"], b["rim_edges"]], **row))
    return rows


def opposed_drill_pairs(part):
    if part.base_type != "extrude":
        return []
    pilots = []
    for h in part.holes:
        if (h.through or h.slot or h.cbore or h.csink or h.plate_box or not h.drill_point_depth
                or h.drill_point_exit_depth is not None):
            continue
        for inst in h.instances:
            pilots.append(dict(target=f"{h.name}[{inst.index}]", rim_center_mm=inst.xyz,
                               inward=tuple(-v for v in inst.normal), pilot_diameter_mm=h.drill,
                               straight_depth_mm=h.depth, tip=dict(length_mm=h.drill_point_depth)))
    return [dict(target=a["target"]+"~"+b["target"], **row)
            for a, b in combinations(pilots, 2) if (row := opposed_gap(a, b)) is not None]
