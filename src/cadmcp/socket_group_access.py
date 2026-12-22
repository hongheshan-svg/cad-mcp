"""Conservative straight-feed and driver envelopes for orthogonal plate joints."""
from graphlib import CycleError, TopologicalSorter


def intervals(box):
    return [(box.xmin, box.xmax), (box.ymin, box.ymax), (box.zmin, box.zmax)]


def _gap(a, b):
    # Lower bound on Euclidean separation. Nonpositive values require review.
    return max(max(lo-y, x-hi) for (lo, hi), (x, y) in zip(a, b, strict=True))


def _envelopes(site, radius, length, head_radius, height, driver, reach, gap, feed, origin):
    seat = site["seat_mm"]
    n = site["inward"]
    axis = max(range(3), key=lambda j: abs(n[j]))
    sign = 1 if n[axis] > 0 else -1
    travel = length+gap

    def box(r, start, end):
        result = [(p-r, p+r) for p in seat]
        result[axis] = sorted((seat[axis]+sign*start, seat[axis]+sign*end))
        return result

    fixed, swept = {}, []
    for role, r, start, end in (("shank", radius, 0, length), ("head", head_radius, -height, 0),
                                ("driver", driver, -height-reach, -height)):
        if role != "driver":
            fixed[role] = box(r, start, end)
        advance = box(r, start-travel, end)
        front = box(r, start-travel, end-travel)
        front[feed] = (min(origin, seat[feed])-r, max(origin, seat[feed])+r)
        swept.extend([("feed", role, front), ("drive", role, advance)])
    return fixed, swept


def access(request, sites, assembly, dims, gap):
    """A precedence edge means a previously fitted screw may obstruct this operation."""
    feed = "XYZ".index(request.feed_from[1])
    positive = request.feed_from[0] == "+"
    clearance = request.clearance_mm + 1e-7
    if any(abs(site["inward"][feed]) > 1e-8 for site in sites):
        return dict(tip_gap_mm=gap, issues=["feed_parallel_to_screw"], order=[])
    radius, length, head, height = dims
    rim = intervals(assembly.bbox)[feed][int(positive)]
    origin = rim + (1 if positive else -1)*(max(head, request.tool_radius_mm)+clearance+1)
    walls = {i.id: intervals(i.world_bbox) for i in assembly.instances}
    shapes = {site["id"]: _envelopes(site, radius, length, head, height, request.tool_radius_mm,
                                      request.tool_depth_mm, gap, feed, origin) for site in sites}
    blocked, edges = [], set()
    names = sorted(shapes)
    worst = None

    def record(key, other, phase, role, distance):
        nonlocal worst
        detail = dict(screw=key, other=other, phase=phase, member=role, gap_lower_mm=distance)
        if distance <= clearance:
            if len(blocked) < 24:
                blocked.append(detail)
        elif worst is None or distance < worst["gap_lower_mm"]:
            worst = detail

    for site in sites:
        key = site["id"]
        fixed, swept = shapes[key]
        for phase, role, body in swept:
            for part, bounds in walls.items():
                # The local seat and concentric passage are verified separately.
                if phase == "drive" and ((role == "shank" and part in (site["plate"], site["tap"]))
                                         or (role == "head" and part == site["plate"])):
                    continue
                record(key, part, phase, role, _gap(body, bounds))
            for other, (installed, _) in shapes.items():
                if other == key:
                    continue
                distance = min(_gap(body, piece) for piece in installed.values())
                if distance <= clearance:
                    edges.add((key, other))
        for other, (installed, _) in shapes.items():
            if key >= other:
                continue
            for role, body in fixed.items():
                record(key, other, "installed", role, min(_gap(body, piece) for piece in installed.values()))
    graph = TopologicalSorter()
    for key in names:
        graph.add(key)
    for before, after in sorted(edges):
        graph.add(after, before)
    issues = ["envelope_obstruction"] if blocked else []
    try:
        order = list(graph.static_order())
    except CycleError:
        order = []
        issues.append("cyclic_access")
    return dict(tip_gap_mm=gap, drive_mm=length+gap, feed_origin_mm=origin,
                order=[] if issues else order, issues=issues, must_precede=sorted(edges),
                first_obstructions=blocked, closest_clear_envelope=worst)
