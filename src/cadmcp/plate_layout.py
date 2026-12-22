"""Compare through-hole patterns without treating matching mass as proof of identity."""
import math

EPS = 1e-5


def _rotate(point, turns):
    x, y = point
    return ((x, y), (-y, x), (-x, -y), (y, -x))[turns]


def _layout(part):
    if (part.base_type != "extrude" or not part.profile or part.profile.shape not in ("rect", "polygon")
            or part.pockets or part.bosses or not part.holes):
        raise ValueError("layout comparison requires a straight-sided plate with through holes")
    b = part.bbox
    cx, cy = (b.xmin+b.xmax)/2, (b.ymin+b.ymax)/2
    if len(part.profile.outline) > 1024 or sum(len(h.instances) for h in part.holes) > 1024:
        raise ValueError("layout comparison supports up to 1024 vertices and 1024 holes")
    points = [(x-cx, y-cy) for x, y in part.profile.outline]
    if part.finishes:
        f = part.finishes[0]
        if (len(part.finishes) != 1 or part.profile.shape != "rect" or f["type"] != "chamfer"
                or f["edges"] != "outer_vertical"):
            raise ValueError("only uniform vertical corner chamfers are supported")
        x, y, c = b.xmax-cx, b.ymax-cy, f["size"]
        if not 0 < c < min(x, y):
            raise ValueError("invalid corner chamfer")
        points = [(-x, -y+c), (-x+c, -y), (x-c, -y), (x, -y+c),
                  (x, y-c), (x-c, y), (-x+c, y), (-x, y-c)]
    sites = []
    for h in part.holes:
        if (h.type not in ("simple", "clearance", "counterbore", "tapped") or not h.through
                or h.face not in ("top", "bottom") or h.intermediate_recesses or h.at is not None
                or abs(h.depth-(b.zmax-b.zmin)) > EPS):
            raise ValueError("expected through holes normal to the plate")
        for instance in h.instances:
            x, y, _ = instance.xyz
            if any(math.dist((x-cx, y-cy), s["xy_mm"]) <= 2*EPS for s in sites):
                raise ValueError("ambiguous coincident through holes")
            sites.append(dict(group=h.name, index=instance.index, xy_mm=(x-cx, y-cy), drill_mm=h.drill,
                              recess_mm=h.cbore, recess_face=h.face if h.cbore else None,
                              thread=h.size_label if h.type == "tapped" else None))
    return points, sites, b.zmax-b.zmin


def _outline_matches(a, b):
    if len(a) != len(b):
        return False
    for k, point in enumerate(b):
        if math.dist(point, a[0]) <= EPS:
            for sign in (1, -1):
                if all(math.dist(p, b[(k+sign*i) % len(b)]) <= EPS for i, p in enumerate(a)):
                    return True
    return False


def compare_plate_layout(reference, measured):
    """Rotate the measured plate about +Z. A flip changes the seating face."""
    outline, required, depth = _layout(reference)
    stock, found, thickness = _layout(measured)
    result = dict(reference=reference.name, part_no=reference.part_no, reference_count=len(required),
                  measured_count=len(found), epsilon_mm=EPS, production_release=False,
                  thread_verification_required=[s for s in required if s["thread"]],
                  status="outline_mismatch", orientations=[])
    for turn in range(4):
        if abs(depth-thickness) > EPS or not _outline_matches(outline, [_rotate(p, turn) for p in stock]):
            continue
        remaining = [dict(s, xy_mm=_rotate(s["xy_mm"], turn)) for s in found]
        missing, conflicts = [], []
        for site in required:
            hit = next((s for s in remaining if math.dist(s["xy_mm"], site["xy_mm"]) <= EPS), None)
            if hit is None:
                missing.append(site)
                continue
            remaining.remove(hit)
            if (abs(site["drill_mm"]-hit["drill_mm"]) > EPS or site["recess_face"] != hit["recess_face"]
                    or math.dist(site["recess_mm"] or (0, 0), hit["recess_mm"] or (0, 0)) > EPS):
                conflicts.append(dict(expected=site, observed=hit))
        result["orientations"].append(dict(rotation_deg=90*turn, missing=missing, unexpected=remaining,
                                           conflicts=conflicts, matched=len(required)-len(missing)-len(conflicts)))
    matches = [r["rotation_deg"] for r in result["orientations"]
               if not (r["missing"] or r["unexpected"] or r["conflicts"])]
    result["matching_rotations_deg"] = matches
    if result["orientations"]:
        result["status"] = ("pattern_mismatch" if not matches else
                            "ambiguous_orientation" if len(matches) > 1 else "nominal_pattern_match")
    return result
