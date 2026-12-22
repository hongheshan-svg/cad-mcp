"""Material accounting for concentric two-level slots in a rectangular plate."""
import math

from .profile_clearance import rounded_boundary, segment_distance


def _stock(profile):
    if profile.shape == "rect":
        return not profile.data["corner_radius"]
    if profile.shape != "polygon" or not 4 <= len(profile.outline) <= 8:
        return False
    # Allow a straight clip at any of the four corners. Every edge must keep
    # the remaining vertices on its inner side, excluding concave or crossed cuts.
    points = profile.outline
    if len(set(points)) != len(points):
        return False
    sides = set()
    for (x, y), (u, v) in zip(points, points[1:]+points[:1]):
        if (x == u and y == v) or any((u-x)*(b-y) < (v-y)*(a-x) for a, b in points):
            return False
        if x == u:
            sides.add((0, x))
        if y == v:
            sides.add((1, y))
    x0, x1, y0, y1 = profile.bbox2d
    return sides == {(0, x0), (0, x1), (1, y0), (1, y1)} and all(
        x in (x0, x1) or y in (y0, y1) for x, y in points)


def recessed_geometry(profile, thickness, pockets, holes, finishes):
    """Match the whole pattern or leave the general volume estimate alone."""
    if (profile is None or thickness is None or not pockets or len(pockets) > 64 or finishes or not _stock(profile)
            or any(pk["face"] != "top" or pk["profile"].shape != "slot" or pk["through"]
                   or pk["at"] is not None or pk.get("entry_flare") or not 0 < pk["depth"] < thickness
                   or pk["depth"] != pockets[0]["depth"] for pk in pockets)):
        return None
    clearance, _ = rounded_boundary(profile, thickness, [])
    depth = pockets[0]["depth"]
    remaining = list(pockets)
    slots, bores, envelopes, losses = [], [], [], []
    for hole in holes:
        if (hole.at is not None or not hole.through or hole.depth != thickness
                or hole.csink or hole.drill_point_depth or hole.intermediate_recesses):
            return None
        if hole.type == "counterbore":
            if (hole.face != "bottom" or not hole.cbore or hole.slot
                    or not hole.cbore[0] > hole.drill or not 0 < hole.cbore[1] < thickness):
                return None
        elif (hole.face != "top" or hole.cbore
              or hole.type not in {"slot", "simple", "tapped", "clearance"}):
            return None
        for inst in hole.instances:
            a, b, _ = hole.capsule(inst)
            r = hole.drill/2
            if hole.slot:
                pitch, angle = hole.slot["length"], hole.slot["angle"] % 180
                matches = [pk for pk in remaining if math.dist(pk["profile"].data["center"], inst.uv) < 1e-9]
                if len(matches) != 1 or angle not in (0, 90):
                    return None
                pocket, = matches
                remaining.remove(pocket)
                head = pocket["profile"].data
                big = head["width"]/2
                if (big <= r or head["angle"] % 180 != angle
                        or abs(head["length"]-head["width"]-pitch) > 1e-9):
                    return None
                # The narrow opening removes material only below the shoulder.
                losses.extend([(math.pi*r*r+2*r*pitch)*(thickness-depth), pocket["profile"].area*depth])
                slots.append(dict(center_mm=inst.uv, angle_deg=angle, pitch_mm=pitch,
                                  slot_width_mm=2*r, head_width_mm=2*big,
                                  slot_z_mm=(0., thickness-depth), head_z_mm=(thickness-depth, thickness)))
                layers = [(r, 0., thickness-depth), (big, thickness-depth, thickness)]
            elif hole.cbore:
                diameter, seat = hole.cbore
                layers = [(diameter/2, 0., seat), (r, seat, thickness)]
                for radius, low, high in layers:
                    losses.append(math.pi*radius**2*(high-low))
                    bores.append((*inst.uv, 2*radius, low, high))
            else:
                # A tapped hole contributes the pilot diameter only.
                losses.append(math.pi*r*r*thickness)
                bores.append((*inst.uv, hole.drill))
                layers = [(r, 0., thickness)]
            # Opposed recesses may overlap in XY while separated in Z. Check
            # the actual layers, including shoulders that touch at one plane.
            if clearance(a, b)[0] <= max(layer[0] for layer in layers):
                return None
            for u, v, previous in envelopes:
                distance = segment_distance(a, b, u, v)
                if any(max(lo, start) <= min(hi, end) and distance <= radius+other
                       for radius, lo, hi in layers for other, start, end in previous):
                    return None
            envelopes.append((a, b, layers))
    if remaining:
        return None
    return dict(volume=profile.area*thickness-math.fsum(losses), slots=slots, bores=bores)
