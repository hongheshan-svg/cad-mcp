"""Corner-wall checks for an isolated blind pocket on a rectangular plate."""
import math

_EPS = 1e-5  # numerical readback in mm, not a manufacturing allowance


def corner_plan(part, index):
    """Only require intact quarters when the material at cut time is known."""
    pk = part.pockets[index]
    profile = pk["profile"]
    if (part.base_type != "extrude" or part.bosses or part.profile.shape != "rect"
            or part.profile.data["corner_radius"] or profile.shape != "rect"
            or pk["face"] not in ("top", "bottom") or pk["through"] or pk.get("at") is not None
            or not _EPS < pk["depth"] < part.thickness - _EPS):
        return None
    x0, x1, y0, y1 = profile.bbox2d
    radius = profile.data["corner_radius"]
    a, b, c, d = part.profile.bbox2d
    if (not _EPS < radius < min(x1-x0, y1-y0)/2 - _EPS
            or min(x0-a, b-x1, y0-c, d-y1) <= _EPS):
        return None
    for prior in part.pockets[:index]:
        if prior["face"] not in ("top", "bottom") or prior.get("entry_flare"):
            return None
        ax, bx, ay, by = prior["profile"].bbox2d
        if max(x0-bx, ax-x1, y0-by, ay-y1) <= _EPS:
            return None
    low = part.bbox.zmin if pk["face"] == "bottom" else part.bbox.zmax - pk["depth"]
    return dict(bounds_mm=[x0, x1, y0, y1], radius_mm=radius, z_mm=[low, low+pk["depth"]])


def _corners(plan):
    x0, x1, y0, y1 = plan["bounds_mm"]
    r = plan["radius_mm"]
    for x, sx in ((x0, 1), (x1, -1)):
        for y, sy in ((y0, 1), (y1, -1)):
            yield (x+sx*r, y+sy*r), [(x, y+sy*r), (x+sx*r, y)]


def _pair(points, targets):
    return len(points) == 2 and any(
        math.dist(points[i], targets[0]) <= _EPS and math.dist(points[1-i], targets[1]) <= _EPS
        for i in (0, 1))


def _rims(face, center, plan):
    r = plan["radius_mm"]
    arcs = face["arcs"]
    return (abs(face["diameter_mm"]-2*r) <= _EPS
            and all(abs(arc["diameter_mm"]-2*r) <= _EPS for arc in arcs)
            and _pair([arc["center_mm"] for arc in arcs], [(*center, z) for z in plan["z_mm"]]))


def check_corners(plan, faces):
    """Four distinct internal cylinder quarters with both axial tangencies."""
    r = plan["radius_mm"]
    z0, z1 = plan["z_mm"]
    area = math.pi*r*(z1-z0)/2
    remaining = list(faces)
    if len(remaining) != 4:
        raise ValueError(f"expected four cylindrical pocket walls, found {len(remaining)}")
    for center, tangencies in _corners(plan):
        matches = [f for f in remaining if f["kind"] == "cylinder" and f["reversed"] is True
                   and _rims(f, center, plan)]
        if len(matches) != 1:
            raise ValueError(f"missing or ambiguous R{r:g} pocket wall at {center}")
        face, = matches
        if not math.isclose(face["area_mm2"], area, rel_tol=1e-8, abs_tol=1e-5):
            raise ValueError(f"wrong quarter-cylinder area at {center}")
        edges = list(face["lines"])
        for x, y in tangencies:
            hits = [line for line in edges if _pair(line, [(x, y, z0), (x, y, z1)])]
            if len(hits) != 1:
                raise ValueError(f"missing or ambiguous tangent edge at {(x, y)}")
            edges.remove(hits[0])
        if edges:
            raise ValueError(f"unexpected split wall at {center}")
        remaining.remove(face)
    return dict(corners=4, radius_mm=r, depth_mm=z1-z0, tangent_edges=8)


def compare_corner_rims(plans, cylinders):
    """Archived rim pairs can localize a loss but do not establish trim or solid equality."""
    faces = [dict(diameter_mm=2*c["radius_mm"],
                  arcs=[dict(center_mm=r["center_mm"], diameter_mm=2*r["radius_mm"])
                        for r in c["circular_rims"]]) for c in cylinders]
    missing, ambiguous, matches = [], [], {}
    for feature, plan in plans.items():
        for center, _ in _corners(plan):
            hits = [i for i, face in enumerate(faces) if _rims(face, center, plan)]
            item = dict(feature=feature, center_mm=center, radius_mm=plan["radius_mm"], z_mm=plan["z_mm"])
            if not hits:
                missing.append(item)
            elif len(hits) != 1 or hits[0] in matches:
                ambiguous.append(item)
            else:
                matches[hits[0]] = item
    loss = math.fsum((1-math.pi/4)*m["radius_mm"]**2*(m["z_mm"][1]-m["z_mm"][0]) for m in missing)
    return dict(expected=4*len(plans), matched=len(matches), missing=missing, ambiguous=ambiguous,
                loss_if_square_mm3=loss, trim_verified=False, production_release=False)
