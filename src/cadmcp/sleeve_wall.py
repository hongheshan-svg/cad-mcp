"""Screen possible full-length coaxial cuts on straight polygonal through-drilled plates."""
from __future__ import annotations

import math

from .ir.resolve import ResolvedPart
from .ir.profile_clearance import rounded_boundary


def sleeve_walls(part: ResolvedPart, sleeves: list[dict]) -> list[dict]:
    """Compare pilot and full envelope clearances without modifying the solid.

    Only for reconstructed plate geometry with all side drills spanning the two
    outer planes, parallel to one another. No interpretation as effective thread.
    Zero denotes contact or overlap, without inferring penetration depth.
    """
    if not sleeves:
        return []
    from .ir.flange import resolved_flange

    flange = resolved_flange(part)
    if flange and flange["bore"] is not None:
        raise ValueError("unsupported sleeve on bored flange")
    arm = None
    t = part.thickness
    if part.pockets and part.finishes and not part.bosses:
        from .ir.arm_plate import arm_geometry
        _, _, arm = arm_geometry(part.profile, t, part.pockets, part.holes, part.finishes)
    if not flange and (not t or not part.profile or part.profile.shape != "polygon"
            or part.bosses or any(not h.through or h.slot or h.csink or (h.at is not None and not arm)
                                                for h in part.holes)):
        raise ValueError("expected straight through-drilled plate")
    if part.pockets and not arm:
        from .ir.end_step import resolved_step
        _, t = resolved_step(part)
    outline = list(part.profile.outline)
    boundary = None if flange else rounded_boundary(part.profile, t, [] if arm else part.finishes)
    if (not flange and not boundary) or (part.finishes and not arm and any(h.face not in ("top", "bottom") for h in part.holes)):
        raise ValueError("unsupported sleeve perimeter")
    axis = {"top": 2, "bottom": 2, "left": 0, "front": 1}
    sites = {}
    for h in part.holes:
        if h.face not in axis or (axis[h.face] != 2 and h.cbore):
            raise ValueError("unexpected drilling direction")
        for inst in h.instances:
            sites[f"{h.name}[{inst.index}]"] = h, inst, axis[h.face]
    if len({a for _, _, a in sites.values() if a != 2}) > 1:
        raise ValueError("expected parallel side bores")
    envelopes = {}
    for s in sleeves:
        a = "XYZ".index(s.get("axis", "Z"))
        uv = s["center_xy_mm"] if a == 2 else s["center_uv_mm"]
        hits = [key for key, (h, i, n) in sites.items() if a == n and h.plain_through_hole
                and math.dist(i.uv, uv) <= 1e-5 and abs(h.drill - s["bore_mm"]) <= 1e-5]
        if len(hits) != 1 or hits[0] in envelopes or not s["surface_diameter_mm"] > s["bore_mm"]:
            raise ValueError("expected one distinct pilot per sleeve")
        envelopes[hits[0]] = s

    def boundaries(i, a):
        if a == 2:
            if flange:
                rho = math.dist(i.uv, flange["center"])
                yield "hub_rim", flange["hub"]-flange["sizes"][2]-rho
                yield "base_rim", flange["plate"]-flange["sizes"][0]-rho
            else:
                yield "outline", boundary[0](i.uv, i.uv)[0]
            return
        u, z = i.uv
        if arm:
            root, end, lower, upper = arm
            yield "arm_root", u-root
            yield "arm_end", end-u
            yield "lower_chamfer", z-lower
            yield "upper_chamfer", upper-z
            return
        yield "bottom", z
        yield "step_floor" if part.pockets else "top", t-z
        planes = [p[a] for p in outline]
        ends = min(planes), max(planes)
        for k, (p, q) in enumerate(zip(outline, outline[1:]+outline[:1])):
            if any(max(abs(p[a]-end), abs(q[a]-end)) <= 1e-5 for end in ends):
                continue
            lo, hi = sorted((p[1-a], q[1-a]))
            yield f"side[{k}]", max(0, lo-u, u-hi)

    def nearest(key, expanded):
        h, i, a = sites[key]
        radius = (envelopes[key]["surface_diameter_mm"] if expanded else h.drill)/2
        gaps = [(d-radius, edge) for edge, d in boundaries(i, a)]
        for other, (g, j, b) in sites.items():
            if key == other:
                continue
            if a == b:
                diameter = envelopes[other]["surface_diameter_mm"] if expanded and other in envelopes else g.max_dia
                gaps.append((math.dist(i.uv, j.uv)-radius-diameter/2, other))
                continue
            # Project the vertical cut onto the side drill's normal plane.
            # The bore spans the plate. The seat occupies only its entry interval.
            if a == 2:
                raise ValueError("unexpected axial sleeve with side drilling")
            offset = abs(i.uv[0]-j.xyz[1-a])
            gaps.append((offset-g.drill/2-radius, other))
            if g.cbore:
                diameter, depth = g.cbore
                dz = abs(i.uv[1]-j.xyz[2])
                gaps.append((math.hypot(max(0, offset-diameter/2), max(0, dz-depth))-radius,
                             other+".seat"))
        gap, target = min(gaps)
        return round(max(0.0, gap), 6), target

    rows = []
    for key, sleeve in envelopes.items():
        pilot, before = nearest(key, False)
        gap, after = nearest(key, True)
        rows.append(dict(target=key, shell=sleeve["shell"], pilot_wall_mm=pilot, pilot_limit=before,
                         envelope_wall_mm=gap, envelope_limit=after, diameter_mm=sleeve["surface_diameter_mm"],
                         assessment="contact" if gap <= 1e-6 else "thin" if gap < 2 else "no_trigger"))
    return rows
