"""T plate with a shortened arm, four equal longitudinal chamfers and a cross bore."""
from .end_step import perimeter

_EPS = 1e-5


def arm_geometry(profile, thickness, pockets, holes, finishes):
    if (len(pockets) != 1 or len(finishes) != 1 or profile.shape != "polygon"
            or not 7 <= len(profile.outline) <= 132):
        raise ValueError("unsupported arm construction")
    pk, = pockets
    finish, = finishes
    if (pk["face"] != "top" or pk["through"] or pk.get("at") is not None
            or pk["profile"].shape != "rect" or pk["profile"].data.get("corner_radius")
            or finish["type"] != "chamfer" or finish["edges"] != "points" or finish.get("arc_count")):
        raise ValueError("unsupported arm cut")
    l, r, root, end = pk["profile"].bbox2d
    h = thickness-pk["depth"]
    c = finish["size"]
    if not (0 < h < thickness and 0 < 2*c < min(r-l, h) and end > root):
        raise ValueError("invalid arm dimensions")
    expected = {(x, (root+end)/2, z) for x in (l, r) for z in (0., h)}
    if set(finish["edge_points"]) != expected:
        raise ValueError("arm edge selection mismatch")
    arm = [(r, root), (r, end), (l, end), (l, root)]
    pts = list(profile.outline)
    head = perimeter([p for p in pts if p not in arm])
    i, = [j for j, p in enumerate(head) if p[1] == root and head[j-1][1] == root]
    head = head[i:]+head[:i]
    if not (head[0][0] < l < r < head[-1][0] and max(p[1] for p in head) == root):
        raise ValueError("arm overhang")
    path = head+arm
    if len(pts) != len(path) or not any((seq+seq)[seq.index(head[0]):seq.index(head[0])+len(path)] == path
                                       for seq in (pts, pts[::-1])):
        raise ValueError("arm stock mismatch")
    a, b = l+c, r-c
    section = [(a, 0.), (b, 0.), (r, c), (r, h-c), (b, h), (a, h), (l, h-c), (l, c)]
    near, far = [[(x, y, z) for x, z in section] for y in (root, end)]
    lower = head+[(b, root), (b, end), (a, end), (a, root)]
    faces = [[(*p, 0.) for p in lower], [(*p, thickness) for p in head], far,
             [(*head[0], 0.), near[0], *near[:0:-1], (*head[-1], 0.), (*head[-1], thickness), (*head[0], thickness)]]
    for p, q in zip(head, head[1:]):
        faces.append([(*p, 0.), (*q, 0.), (*q, thickness), (*p, thickness)])
    for j in range(1, 8):
        k = (j+1) % 8
        faces.append([near[j], near[k], far[k], far[j]])
    from .resolve import dist_to_outline
    for group in holes:
        if not group.through or group.csink or group.slot:
            raise ValueError("unsupported arm drill")
        for site in group.instances:
            u, v = site.uv
            if group.face == "left" and group.plain_through_hole:
                if abs(site.xyz[0]-l) > _EPS or abs(group.depth-(r-l)) > _EPS:
                    raise ValueError("wrong arm drill span")
                gap = min(u-root, end-u, v-c, h-c-v)
            elif group.face in ("bottom", "top") and group.at is None:
                if any((q[0]-p[0])*(v-p[1]) <= (q[1]-p[1])*(u-p[0])
                       for p, q in zip(head, head[1:]+head[:1])):
                    raise ValueError("seat outside arm head")
                gap = dist_to_outline(site.uv, head)
            else:
                raise ValueError("unsupported arm drill direction")
            if gap <= group.max_dia/2+_EPS:
                raise ValueError("drill intersects arm edge")
    return faces, 2*c*c*(end-root), (root, end, c, h-c)
