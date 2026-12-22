"""Validated circular flange with local pilot exits and a chamfered register."""
import math


def flange_geometry(profile, t, bosses, holes, finishes):
    if (profile.shape != "circle" or len(bosses) != 1 or not any(h.cbore for h in holes)
            or len(finishes) not in (3, 5)
            or any(not h.through or h.at is not None or h.intermediate_recesses or h.slot for h in holes)):
        return None
    hub, = bosses
    if hub["profile"].shape != "circle" or hub["z0"] != t:
        return None
    center = profile.data["center"]
    if math.dist(center, hub["profile"].data["center"]) > 1e-6:
        return None
    central = [h for h in holes if h.plain_through_hole and h.face == "top"]
    r, u = profile.data["diameter"]/2, hub["profile"].data["diameter"]/2
    total = t+hub["height"]
    targets = [(r, 0.), (r, t), (u, total)]
    b = None
    if len(finishes) == 5:
        if len(central) != 1 or len(central[0].instances) != 1 or math.dist(central[0].instances[0].uv, center) > 1e-6:
            return None
        b = central[0].drill/2
        targets.extend([(b, 0.), (b, total)])
    sizes = {}
    for f in finishes:
        if f["type"] != "chamfer" or f.get("arc_count") != 1 or len(f["edge_points"]) != 1:
            return None
        p, = f["edge_points"]
        hits = [i for i, (radius, z) in enumerate(targets)
                if abs(math.dist(p[:2], center)-radius) < 1e-6 and abs(p[2]-z) < 1e-6]
        if len(hits) != 1 or hits[0] in sizes:
            return None
        sizes[hits[0]] = f["size"]
    lower, upper, nose = (sizes[i] for i in range(3))
    if lower+upper >= t or nose >= total-t or u >= r-upper or nose >= u or lower >= r:
        return None
    if b is not None and (sizes[3]+sizes[4] >= total or b+sizes[4] >= u-nose or b+sizes[3] >= r-lower):
        return None
    gaps = []
    sites = []
    for h in holes:
        if b is None:
            if h.face != "top" or not (h.cbore or h.plain_through_hole) or (h.cbore and h.cbore[1] >= total):
                return None
            radius = h.max_dia/2
            for site in h.instances:
                if any(math.dist(pt, site.uv) <= radius+other for pt, other in sites):
                    return None
                sites.append((site.uv, radius))
                gaps.append(min(u-nose, r-lower)-math.dist(site.uv, center)-radius)
            continue
        if h is central[0]:
            continue
        if h.face != "bottom" or not h.cbore or h.cbore[1] >= t:
            return None
        for site in h.instances:
            rho = math.dist(site.uv, center)
            seat, pilot = h.cbore[0]/2, h.drill/2
            if any(math.dist(pt, site.uv) <= seat+other for pt, other in sites):
                return None
            sites.append((site.uv, seat))
            top_radius = max(pilot+upper, seat+max(0., upper-(t-h.cbore[1])))
            gaps.append(min(rho-u-pilot, rho-b-sizes[3]-seat, r-rho-max(lower+seat, top_radius)))
    if not gaps or (b is None and len(sites) < 2) or min(gaps) <= 1e-6:
        return None
    # Per unit pi, the removed triangle of revolution is c²(R ± c/3).
    removed = math.pi*sum(c*c*(radius+(-1 if i < 3 else 1)*c/3)
                          for i, (radius, _) in enumerate(targets) for c in [sizes[i]])
    return dict(center=center, plate=r, hub=u, bore=b, total=total, sizes=tuple(sizes[i] for i in range(len(targets))),
                wall=min(gaps), removed=removed)


def resolved_flange(part):
    if part.base_type != "extrude" or not part.profile or part.pockets or not part.bosses:
        return None
    return flange_geometry(part.profile, part.thickness, part.bosses, part.holes, part.finishes)
