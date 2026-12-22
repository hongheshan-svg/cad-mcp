"""Clearance bounds over a Cartesian product of independent linear travels."""
import base64
from collections import Counter, deque
import hashlib
from itertools import combinations
import math

from ..ir.assembly_resolve import invert_rigid
from ..traverse_trial import _walls
from .step_pair import _bounds, _common, _mounted
from .translation import _box_gap, _distance, _EPS

ZERO = (0., 0., 0.)


def _pair(left, right, boxes, strokes, gap, budget):
    # The relative transform is affine in every stroke. For each cell its
    # full image fits inside a box about the exact midpoint displacement.
    queue = deque([tuple(interval for _, _, interval in strokes)])
    used = 0
    lower = math.inf
    while queue:
        ranges = queue.popleft()
        values = [(a+b)/2 for a, b in ranges]
        halves = [(b-a)/2 for a, b in ranges]
        center, extent = [], []
        for i in range(3):
            col = [axis[i] for _, axis, _ in strokes]
            center.append(math.sumprod(values, col))
            extent.append(math.sumprod(halves, list(map(abs, col))))
        corner = [c-e for c, e in zip(center, extent, strict=True)]
        opposite = [c+e for c, e in zip(center, extent, strict=True)]
        bound = _box_gap(*boxes, corner, opposite)-_EPS
        if bound <= gap:
            if used >= budget:
                return dict(status="unresolved", reason="budget", distance_checks=used)
            distance, volume = _distance(left, right, center)
            used += 1
            if distance <= gap:
                return dict(status="blocked", distance_checks=used, gap_mm=distance,
                            positions_mm={s[0]: v for s, v in zip(strokes, values, strict=True)},
                            relative_offset_mm=center, overlap_mm3=volume)
            bound = max(bound, distance-math.hypot(*extent)-_EPS)
            if bound <= gap:
                if not halves or max(halves) <= _EPS:
                    return dict(status="unresolved", reason="precision", distance_checks=used)
                k = halves.index(max(halves))
                a, b = ranges[k]
                for part in ((a, values[k]), (values[k], b)):
                    queue.append(ranges[:k]+(part,)+ranges[k+1:])
                continue
        lower = min(lower, bound)
    return dict(status="clear", distance_checks=used, gap_lower_mm=lower)


def _shapes(request, installed, poses):
    from .step_access import _cylinder

    parts, tools, owners, rows = {}, {}, {}, {}
    saved = {}
    for label, port in request.ports.items():
        host = port.host
        axis = "XYZ".index(port.outward[0])
        sign = 1 if port.outward[1] == "+" else -1
        if (host, axis) not in saved:
            solid = _mounted(installed[host], invert_rigid(poses[host])[:3])
            saved[host, axis] = list(_walls(solid, axis))
        origin = port.mouth_local_mm
        key = [v for i, v in enumerate(origin) if i != axis]+[port.pilot_mm, origin[axis]]
        matches = [w for w in saved[host, axis]
                   if math.dist(key, (*w[:3], w[4 if sign > 0 else 3])) < 1e-5]
        if len(matches) != 1:
            raise ValueError(f"expected one registered pilot mouth for {label}")
        direction = tuple(sign if i == axis else 0 for i in range(3))
        start = 0.
        names = []
        for i, section in enumerate(port.installed):
            name = f"port/{label}/{i}"
            if name in installed:
                raise ValueError("reserved port name conflicts with installed body")
            end = start+section.length_mm
            shape = _cylinder(origin, direction, section.radius_mm, start, end)
            parts[name] = _mounted(shape, poses[host][:3])
            owners[name] = label
            names.append(name)
            start = end
        if port.service:
            shape = _cylinder(origin, direction, port.service.radius_mm, 0., port.service.length_mm)
            tools[label] = _mounted(shape, poses[host][:3])
        rows[label] = dict(host=host, local_wall_mm=matches[0], sections=names)
    return parts, tools, owners, rows


def _tool_clearance(shape, obstacles, host, required):
    bounds = _bounds(shape)
    best = math.inf
    nearest = None
    overlap = _common(shape, obstacles[host])
    for name, body in obstacles.items():
        if name == host or _box_gap(bounds, _bounds(body), ZERO, ZERO) > best+_EPS:
            continue
        distance, _ = _distance(shape, body, ZERO)
        if distance < best:
            best, nearest = distance, name
    return dict(status="clear" if best > required+_EPS and overlap <= _EPS else "blocked",
                nearest=nearest, gap_mm=best, host_overlap_mm3=overlap, required_mm=required)


def check_space(q, sweep, installed, poses):
    q.cover(sweep)
    sweep.cover(installed)
    parts, tools, owners, ports = _shapes(q, installed, poses)
    bodies = installed | parts
    hosts = {name: q.ports[label].host for name, label in owners.items()}
    internal = q.internal_clearance_mm+q.internal_uncertainty_mm
    external = sweep.clearance_mm+sweep.uncertainty_mm
    axes = [("main", set(sweep.moving), sweep.axis, (sweep.travel_mm[0]-sweep.overrun_mm[0],
                                                     sweep.travel_mm[1]+sweep.overrun_mm[1]))]
    axes.extend((n, set(a.members), a.axis, a.limits_mm) for n, a in q.axes.items())
    boxes = {k: _bounds(v) for k, v in bodies.items()}
    issues, limiting, used = [], None, 0
    counts = Counter()
    for label, tool in tools.items():
        others = {k: v for k, v in bodies.items() if owners.get(k) != label}
        row = ports[label]
        row["service"] = _tool_clearance(tool, others, row["host"], internal)
        if row["service"]["status"] != "clear":
            issues.append(dict(status="blocked", reason="service", port=label))
    for left, right in combinations(bodies, 2):
        a, b = hosts.get(left, left), hosts.get(right, right)
        if a == b and (left in installed or right in installed):
            # Intended face contact with the host. Only volumetric intrusion is forbidden here.
            overlap = _common(bodies[left], bodies[right])
            if overlap > _EPS:
                issues.append(dict(status="blocked", reason="host_overlap", left=left, right=right,
                                   overlap_mm3=overlap))
            counts["host"] += 1
            continue
        if left in owners and owners[left] == owners.get(right):
            continue
        strokes = []
        for name, members, axis, limits in axes:
            sign = int(a in members)-int(b in members)
            if sign:
                strokes.append((name, tuple(sign*x for x in axis), limits))
        if not strokes and left in installed and right in installed:
            continue
        cross = any(n == "main" for n, _, _ in strokes)
        required = external if cross else internal
        row = _pair(bodies[left], bodies[right], (boxes[left], boxes[right]), strokes,
                    required, q.budget-used)
        counts["multi_axis" if len(strokes) > 1 else "single_axis" if strokes else "stationary"] += 1
        used += row["distance_checks"]
        row.update(left=left, right=right, required_mm=required)
        if row["status"] != "clear":
            issues.append(row)
        elif limiting is None or row["gap_lower_mm"]-required < limiting["margin_lower_mm"]:
            limiting = dict(row, margin_lower_mm=row["gap_lower_mm"]-required)
    export = None
    if q.export_step:
        from .bench_export import _roundtrip
        _, raw = _roundtrip(bodies)
        export = dict(step_base64=base64.b64encode(raw).decode("ascii"), sha256=hashlib.sha256(raw).hexdigest(),
                      count=len(bodies), service_tools_included=False, envelopes_only=True)
    status = "blocked" if any(i["status"] == "blocked" for i in issues) else "unresolved" if issues else "clear"
    return dict(status=status, issues=issues[:48], issue_count=len(issues), pair_counts=dict(counts),
                ports=ports, limiting_clear_pair=limiting, distance_checks=used, export=export,
                request=q.model_dump(mode="json"), service_scope="installed_position_only",
                scope="relative_rigid_linear_strokes_and_declared_envelopes", motion_authorized=False,
                production_release=False)
