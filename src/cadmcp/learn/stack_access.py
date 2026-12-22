"""Check hypothetical shim seats and axial tool envelopes on registered STEP stacks."""
from collections import Counter
from functools import lru_cache
import math

from .stack_fit import _points, _pose, _same, _xy
from .step_pair import _bounds, _mounted, _overlap
from .step_scene import EPS


def _hit(probe, obstacle, origin_z, sign):
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    from OCP.StdFail import StdFail_NotDone

    try:
        volume, shape = _overlap(probe, obstacle)
        if volume > 0:
            low, high = _bounds(shape)
            first = (low[2]-origin_z) if sign > 0 else (origin_z-high[2])
            return dict(status="blocked", common_mm3=volume, first_overlap_mm=max(0., first))
        query = BRepExtrema_DistShapeShape(probe, obstacle)
        if query.IsDone() and query.NbSolution() and math.isfinite(query.Value()):
            gap = query.Value()
            return dict(status="contact" if gap <= EPS else "separated", gap_mm=gap)
    except (ValueError, StdFail_NotDone):
        pass
    return dict(status="unresolved")


def _mouth(geometry, xy, bottom, top, clearance):
    """Join the two cylindrical walls at a shared planar shoulder."""
    rows = [(p, 2*r, w) for (p, axis, r), w in zip(*geometry, strict=True)
            if abs(abs(axis[2])-1) <= EPS and math.dist(p[:2], xy) <= EPS and "opposite" in w]
    paths = []
    for p, d, lower in rows:
        if abs(p[2]-bottom) > EPS or abs(d-clearance) > EPS:
            continue
        for q, dia, upper in rows:
            if abs(q[2]-top) > EPS or dia <= d+EPS:
                continue
            z = q[2]-upper["length_mm"]
            if abs(z-p[2]-lower["length_mm"]) > EPS:
                continue
            def shoulder(wall):
                return [w["face"] for point, _, w in rows if abs(point[2]-z) <= EPS
                        and w["edges"] == wall["opposite"] and w["opposite"] == wall["edges"]]
            inner, outer = shoulder(lower), shoulder(upper)
            if len(inner) == 1 and inner == outer:
                paths.append(dict(diameter_mm=dia, depth_mm=upper["length_mm"], shoulder_face=inner[0]))
    if len(paths) != 1:
        raise ValueError("expected one upper counterbore sharing a shoulder with the clearance hole")
    return paths[0]


def check_stack_access(study, solutions, cache, keys, bounds, plates):
    from .step_access import _cylinder

    req = study.access
    shim = next(p.id for p in study.parts if p.role == "shim")
    geo = cache.geometry[keys[shim]]
    low, high = (c[2] for c in bounds[shim])
    centers = _points(geo, req.shim_bore_mm, low, high-low)
    if len(centers) != 1 or not _same(centers, _points(geo, req.shim_bore_mm, high, high-low)):
        raise ValueError("expected one axial through bore in shim")
    by_role = {role: [p.id for p in study.parts if p.role == role] for role in ("support", "bridge")}

    @lru_cache(maxsize=4096)
    def local_hit(kind, part, x, y, z, orientation):
        # Move the probe into the obstacle's STEP frame. Only +Z rotations
        # are permitted, so cylinder diameters and axial lengths are invariant.
        if kind == "seat":
            obj = _mounted(cache[keys[shim]], _pose(orientation, centers[0], (x, y), z-high))
            sign = -1
        else:
            sign = 1 if kind == "upper" else -1
            dia, reach = ((req.upper_diameter_mm, req.upper_reach_mm) if sign > 0
                          else (req.lower_diameter_mm, req.lower_reach_mm))
            obj = _cylinder((x, y, z), (0, 0, sign), dia/2, 0., reach)
        return _hit(obj, cache[keys[part]], z, sign)

    def examine(kind, xy, z, poses, orientation=0):
        role = "bridge" if kind == "upper" else "support"
        hits = []
        for key in by_role[role]:
            pose = poses[key]
            x, y = (a-row[3] for a, row in zip(xy, pose[:2]))
            u, v = (pose[0][j]*x+pose[1][j]*y for j in range(2))
            w = z-pose[2][3]
            # Broad phase only. A missed box gives no claimed exact clearance.
            if kind == "seat":
                reach = high-low
                radius = max(math.dist(centers[0], (a, b)) for a in [c[0] for c in bounds[shim]]
                             for b in [c[1] for c in bounds[shim]])
            elif kind == "upper":
                radius, reach = req.upper_diameter_mm/2, req.upper_reach_mm
            else:
                radius, reach = req.lower_diameter_mm/2, req.lower_reach_mm
            end = w+reach if kind == "upper" else w-reach
            box = ((u-radius, u+radius), (v-radius, v+radius), (min(w, end), max(w, end)))
            if any(a > hi+EPS or b < lo-EPS for (a, b), lo, hi in zip(box, *bounds[key])):
                continue
            hits.append(dict(part=key, **local_hit(kind, key, u, v, w, orientation)))
        statuses = {h["status"] for h in hits}
        status = next((s for s in ("blocked", "unresolved", "contact") if s in statuses), "separated")
        return dict(status=status, origin_mm=[*xy, z], checks=hits)

    mouths = {(pid, p): _mouth(cache.geometry[keys[pid]], p, bottom, top, study.clearance_mm)
              for pid, (holes, _, bottom, top) in plates.items() for p in holes}
    for solution in solutions:
        rows = []
        poses = solution["poses"]
        for pid, (holes, windows, bottom, top) in plates.items():
            pose = poses[pid]
            turn = [(1, 0), (0, 1), (-1, 0), (0, -1)].index((pose[0][0], pose[1][0]))
            for p in holes:
                mouth = mouths[pid, p]
                rows.append(dict(plate=pid, kind="upper", counterbore=mouth,
                                 radial_gap_mm=(mouth["diameter_mm"]-req.upper_diameter_mm)/2,
                                 **examine("upper", _xy(pose, p), top+pose[2][3], poses)))
            for p in windows:
                xy, z = _xy(pose, p), bottom+pose[2][3]
                rows.append(dict(plate=pid, kind="seat", **examine("seat", xy, z, poses, turn)))
                rows.append(dict(plate=pid, kind="lower", **examine("lower", xy, z-(high-low), poses)))
        solution["access_checks"] = rows
        blocked = {(r["plate"], hit["part"]) for r in rows if r["kind"] == "upper"
                   for hit in r["checks"] if hit["status"] == "blocked"}
        solution["summary"]["order_candidates"] = [
            dict(fasten_first=plate, install_after=bridge, verified=False) for plate, bridge in sorted(blocked)]
        solution["summary"]["access"] = {kind: dict(Counter(r["status"] for r in rows if r["kind"] == kind))
                                           for kind in ("upper", "seat", "lower")}
    if req.shim_entry is not None:
        from .shim_entry import check_entries

        check_entries(study, solutions, cache, keys, bounds, centers[0], shim)
    return dict(**req.model_dump(exclude_none=True), shim=shim, shim_thickness_mm=high-low,
                basis="hypothetical_axial_envelopes", upper_obstacles=by_role["bridge"],
                lower_obstacles=by_role["support"], shim_insertion_verified=False,
                upper_mouth_fit=all(req.upper_diameter_mm < m["diameter_mm"]-2*EPS for m in mouths.values()),
                tool_operation_verified=False,
                assembly_verified=False, production_release=False)
