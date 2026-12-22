"""Volume removed by end chamfers and tangent rounds on full-width bevels."""
import math


def _round_loss(length, slope, radius, corner):
    # At height u from the end, each corner trims max(corner-u, 0)
    # from the span. Integrate the arc segment only over the remaining span.
    angle = math.atan2(1., slope)
    setback = radius * math.tan(angle/2)
    height = radius * (1-math.cos(angle))
    area = radius*setback - radius**2*angle/2
    if not corner:
        return length*area
    u = min(corner, height)
    root = math.sqrt(u*(2*radius-u))
    theta = math.atan2(root, radius-u)
    # Area and first moment of sqrt(2*r*u - u*u) on [0, u].
    arc = (radius**2*theta - (radius-u)*root)/2
    moment = radius*arc - root**3/3
    segment = setback*u + slope*u**2/2 - arc
    first = setback*u**2/2 + slope*u**3/3 - moment
    return length*area - 2*(corner*segment-first)


def _bevel(pocket, box):
    profile = pocket["profile"]
    if (pocket["face"] not in ("left", "right") or not pocket["through"] or pocket["at"] is not None
            or profile.shape != "polygon" or len(profile.outline) != 3):
        return None
    for z, dz in ((box.zmin, 1), (box.zmax, -1)):
        for y, dy in ((box.ymin, 1), (box.ymax, -1)):
            points = {((a-y)*dy, (b-z)*dz) for a, b in profile.outline}
            drop = max(a for a, _ in points)
            run = max(b for _, b in points)
            if (0 < drop < box.ymax-box.ymin and 0 < run < box.zmax-box.zmin
                    and points == {(0., 0.), (drop, 0.), (0., run)}):
                return z, y+dy*drop, drop, run, y+dy*(box.ymax-box.ymin)
    return None


def bevel_section_outline(part, x):
    """YZ outline away from end chamfers, with tangent rounds sampled to 0.005 mm sag."""
    box = part.bbox
    if part.bosses or not bevel_finish_losses(part.profile, box, part.pockets, part.holes, part.finishes):
        return None
    chamfer = max((f["size"] for f in part.finishes if f["type"] == "chamfer"), default=0.)
    if not box.xmin + chamfer < x < box.xmax - chamfer:
        return None
    radius = max((f["size"] for f in part.finishes if f["type"] == "fillet"), default=0.)
    ends = {box.zmin: [(box.ymin, box.zmin), (box.ymax, box.zmin)],
            box.zmax: [(box.ymin, box.zmax), (box.ymax, box.zmax)]}
    for pocket in part.pockets:
        z, land, drop, run, opposite = _bevel(pocket, box)
        dy = 1 if land < opposite else -1
        dz = 1 if z == box.zmin else -1
        points = [(land - dy * drop, z + dz * run)]
        if radius:
            angle = math.atan2(run, drop)
            center = land + dy * radius * math.tan(angle / 2)
            steps = max(2, math.ceil(angle / (2 * math.acos(max(0., 1 - .005 / radius)))))
            for i in range(steps, -1, -1):
                theta = angle * i / steps
                points.append((center - dy * radius * math.sin(theta), z + dz * radius * (1 - math.cos(theta))))
        else:
            points.append((land, z))
        points.append((opposite, z))
        ends[z] = points if dy > 0 else points[::-1]
    return [(x, y, z) for y, z in ends[box.zmin] + ends[box.zmax][::-1]]


def bevel_finish_losses(profile, box, pockets, holes, finishes):
    """Recognize one or two disjoint end bevels, without relying on part names."""
    if (profile.shape != "rect" or profile.data["corner_radius"] or not 1 <= len(pockets) <= 2
            or not 1 <= len(finishes) <= 2 or any(
                f["edges"] != "points" or f.get("arc_count") for f in finishes)):
        return None
    length, thickness, height = box.size
    bevels = [_bevel(p, box) for p in pockets]
    if (None in bevels or len({b[0] for b in bevels}) != len(bevels)
            or sum(b[3] for b in bevels) >= height):
        return None
    # Every bore envelope must stay in the unmodified central strip.
    if sum(len(h.instances) for h in holes) > 512:
        return None
    centers = []
    for hole in holes:
        if hole.face not in ("front", "back") or hole.slot or hole.at is not None:
            return None
        r = hole.max_dia/2
        for inst in hole.instances:
            x, _, z = inst.xyz
            if (min(x-box.xmin, box.xmax-x, z-box.zmin, box.zmax-z) < r
                    or any(abs(z-end) < run+r for end, _, _, run, _ in bevels)
                    or any(math.hypot(x-a, z-b) < r+other for a, b, other in centers)):
                return None
            centers.append((x, z, r))

    losses = {}
    corner = 0.
    for f in finishes:
        size = f["size"]
        if f["type"] == "chamfer" and not losses:
            corner = size
            if 2*corner >= length or any(corner > run for _, _, _, run, _ in bevels):
                return None
            expected = [(x, (land+opposite)/2, z)
                        for z, land, _, _, opposite in bevels for x in (box.xmin, box.xmax)]
            # Per end, two triangular cuts with linearly increasing available thickness.
            loss = sum(corner**2*(thickness-drop+corner*drop/(3*run)) for _, _, drop, run, _ in bevels)
        elif f["type"] == "fillet" and f is finishes[-1]:
            expected = [((box.xmin+box.xmax)/2, land, z) for z, land, _, _, _ in bevels]
            loss = 0.
            for _, _, drop, run, _ in bevels:
                setback = size*math.tan(math.atan2(run, drop)/2)
                if setback >= min(thickness-drop, math.hypot(run, drop)):
                    return None
                loss += _round_loss(length, drop/run, size, corner)
        else:
            return None
        points = f["edge_points"]
        if (not math.isfinite(loss) or loss <= 0 or len(points) != len(expected)
                or any(math.dist(a, b) > 1e-7 for a, b in zip(sorted(points), sorted(expected)))):
            return None
        losses[f["name"]] = loss
    return losses
