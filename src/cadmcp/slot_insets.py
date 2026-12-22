"""Explore discrete paired slot offsets without moving registered mating hardware."""
from .ir.profile_clearance import rounded_boundary, segment_distance
from .ir.stepped_plate import stepped_geometry
from .rules import hole_edge_screen_mm


def screen_insets(part, *, include_samples=False):
    """Consider all horizontal slots on the milled feet as a single symmetric pattern."""
    layout = stepped_geometry(part.profile, part.thickness, part.pockets, part.holes, part.finishes)
    if not layout:
        return None
    measure, _ = rounded_boundary(part.profile, part.thickness, layout["planar_finishes"])
    split = layout["split"]
    moving, fixed, threads = [], [], []
    for h in part.holes:
        for inst in h.instances:
            a, b, r = h.capsule(inst)
            target = f"{h.name}[{inst.index}]"
            if h.slot and h.slot["angle"] % 180 == 0 and a[1]+r < split:
                moving.append((a, b, r, target))
                continue
            if h.type == "tapped":
                r = max(r, h.nominal/2)
                wall = measure(a, b)[0]-r
                limit = hole_edge_screen_mm(h.nominal)
                if wall < limit:
                    threads.append(dict(target=target, nominal_wall_mm=wall, screen_mm=limit))
            fixed.append((a, b, r, target))
    report = dict(nominal_thread_warnings=threads, pattern_tested=False, offsets_mm=[],
                  strength_verified=False, mate_verified=False, travel_verified=False, applied=False)
    mirror = {(round(-v[0], 6), round(-u[0], 6), u[1], w) for u, v, w, _ in moving}
    if (not moving or len(moving) > 32 or any(u[0]*v[0] <= 0 or
            (round(u[0], 6), round(v[0], 6), u[1], r) not in mirror for u, v, r, _ in moving)):
        return report
    # Sample inward along each slot's own axis, up to half its center distance.
    # At a fixed stud this trades off exactly that amount of one-sided travel.
    last = min(100, int(min(abs(b[0]-a[0])*5 for a, b, _, _ in moving)+1e-8))
    trials = []
    for i in range(last+1):
        move = i/10
        obstacles = list(fixed)
        limiting = []
        for a, b, r, name in moving:
            dx = -move if a[0] > 0 else move
            u, v = (a[0]+dx, a[1]), (b[0]+dx, b[1])
            gaps = [(measure(u, v)[0]-r, "perimeter"), (split-a[1]-r, "step")]
            gaps.extend((segment_distance(u, v, p, q)-s-r, other) for p, q, s, other in obstacles)
            gap, against = min(gaps)
            limiting.append((gap-hole_edge_screen_mm(2*r), gap, name, against))
            obstacles.append((u, v, r, name))
        margin, wall, who, obstacle = min(limiting)
        trials.append(dict(inset_mm=move, min_margin_mm=margin, limiting_wall_mm=wall,
                           target=who, against=obstacle))
    if include_samples:
        report["samples"] = trials
    accepted = [row for row in trials if row["min_margin_mm"] >= -1e-8]
    report.update(pattern_tested=True, slot_count=len(moving), initial=trials[0],
                  sampled_max_mm=last/10, increment_mm=.1, offsets_mm=[row["inset_mm"] for row in accepted],
                  best_sample=max(accepted, key=lambda row: row["min_margin_mm"], default=None))
    return report
