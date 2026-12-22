"""Check the entire swept prism of each registered payload block after parking."""
from collections import Counter
import hashlib

from ..pivot_sweep import transform
from ..pivot_withdrawal import segments
from .paired_span import _distance_bound, _EPS
from .pivot_context import _neighbors, _parts
from .step_pair import _bounds, _mounted
from .translation import _distance


def _box(bounds):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    lo, hi = bounds
    return BRepPrimAPI_MakeBox(gp_Pnt(*lo), gp_Pnt(*hi)).Shape()


def _reading(prism, obstacle, target):
    gap, volume = _distance(prism, obstacle, (0., 0., 0.))
    return dict(gap_mm=gap, envelope_overlap_mm3=volume,
                status="envelope_hit" if volume else "clearance_hold" if gap <= target+_EPS else "clear")


def _shift(bounds, offset):
    return tuple(tuple(a+b for a, b in zip(p, offset, strict=True)) for p in bounds)


def _leg(leg, boxes, obstacles, target, budget):
    counts = Counter()
    issues = []
    minimum = None
    by_kind = {}
    for payload, bounds in leg["swept_mm"].items():
        prism = _box(bounds)
        for kind, key, obstacle, fixed in obstacles:
            lower = _distance_bound(bounds, fixed)
            if lower > target+_EPS:
                counts["box_clear"] += 1
                how = "bounds"
            else:
                where = dict(payload=payload, kind=kind, obstacle=key, bounds_mm=fixed)
                if budget[0] < 3:
                    counts["unresolved"] += 1
                    if len(issues) < 64:
                        issues.append(dict(**where, status="unresolved"))
                    continue
                budget[0] -= 1
                reading = _reading(prism, obstacle, target)
                lower = reading["gap_mm"]
                how = "swept_prism"
                counts[reading["status"]] += 1
                if reading["status"] != "clear" and len(issues) < 64:
                    # Show whether the limiting condition is already present at rest.
                    ends = [_reading(_box(_shift(boxes[payload], offset)), obstacle, target)
                            for offset in (leg["start_mm"], leg["end_mm"])]
                    budget[0] -= 2
                    issues.append(dict(**where, **reading, start=ends[0], end=ends[1]))
            if kind not in by_kind or lower < by_kind[kind]["gap_lower_mm"]:
                by_kind[kind] = dict(payload=payload, kind=kind, obstacle=key, bounds_mm=fixed,
                                     method=how, gap_lower_mm=lower)
                if minimum is None or lower < minimum["gap_lower_mm"]:
                    minimum = by_kind[kind]
    holds = counts.total()-counts["box_clear"]-counts["clear"]
    return dict(**leg, pairs=counts.total(), summary=dict(counts), issues=issues, truncated=holds > len(issues),
                limiting=None if counts["unresolved"] else minimum,
                limiting_by_kind={} if counts["unresolved"] else by_kind,
                status="hold" if holds else "envelope_clear")


def check(request, host, original, revised):
    ctx = request.context
    motion = ctx.motion
    for ref, data in ((ctx.host, host), (ctx.original, original), (motion.scene, revised)):
        if hashlib.sha256(data).hexdigest() != ref.sha256:
            raise ValueError("withdrawal input changed")
    old = _parts(original, ctx.original_bounds_mm)
    new = _parts(revised, motion.bounds_mm)
    neighbors = [("host" if k is None else "keepout", k, obj, _bounds(obj))
                 for obj, k, _ in _neighbors(ctx, host, old)]
    axis = "XYZ".index(motion.axis)
    groups = {k: g for g in motion.groups for k in g.members}
    target = motion.clearance_mm+motion.loss_mm
    budget = [3200]
    routes = []
    for route in request.routes:
        boxes = {k: ctx.keepouts[k].bounds_mm for k in route.payload}
        obstacles = [row for row in neighbors if row[0] != "keepout" or row[1] not in boxes]
        for k, shape in new.items():
            if k in groups:
                g = groups[k]
                matrix = transform(axis, g.pivot_mm, route.parked_deg[g.name])
                shape = _mounted(shape, matrix, copy=False)
            obstacles.append(("moving_group_parked" if k in groups else "stationary", k, shape, _bounds(shape)))
        legs = [_leg(leg, boxes, obstacles, target, budget) for leg in segments(route, boxes)]
        hold = any(leg["status"] == "hold" for leg in legs)
        routes.append(dict(name=route.name, payload=route.payload, parked_deg=route.parked_deg,
                           exit_direction=route.exit_direction, exit_plane_mm=route.exit_plane_mm,
                           overrun_mm=route.overrun_mm, legs=legs, status="hold" if hold else "envelope_clear"))
    return dict(basis=request.basis, host_sha256=ctx.host.sha256, original_sha256=ctx.original.sha256,
                revised_sha256=motion.scene.sha256, target_mm=target, evaluated=3200-budget[0], routes=routes,
                coverage="registered_payload_envelopes_after_parking", opening_verified=False,
                motion_authorized=False, production_release=False)
