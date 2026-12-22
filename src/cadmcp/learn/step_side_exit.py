"""Staged lift, driver separation and transverse motion of a nominal screw."""
import math

from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

from .step_access import _cylinder, _proximity, check_access
from .step_pair import _cross
from .step_scene import EPS, _enclosing_box, _near


def _swept_band(origin, n, side, radius, start, end):
    # The union of both circular caps and the tangent prism is the exact
    # translation sweep. Never add the overlapping component volumes.
    x = gp_Dir(*side)
    y = _cross(n, x.Coord())
    corner = [p+start*u-radius*v for p, u, v in zip(origin, n, y)]
    axes = gp_Ax2(gp_Pnt(*corner), gp_Dir(*n), x)
    yield _cylinder(origin, n, radius, start, end)
    yield BRepPrimAPI_MakeBox(axes, math.hypot(*side), 2*radius, end-start).Shape()
    yield _cylinder([a+b for a, b in zip(origin, side)], n, radius, start, end)


def _hits(shapes, bounds, probes):
    seen = {}
    for probe in probes:
        box = _enclosing_box(probe)
        for key, other in bounds.items():
            if not _near(box, other) or seen.get(key, {}).get("status") == "blocked":
                continue
            hit = _proximity(probe, shapes[key], key, test_volume=True)
            if hit and (key not in seen or hit["status"] == "blocked"):
                seen[key] = hit
    return list(seen.values())


def _projection(bounds, origin, side, radius):
    # Positive margin means the entire cylinder has passed a supporting plane
    # of every registered solid. Negative margin alone does not prove a collision.
    length = math.hypot(*side)
    unit = [x/length for x in side]
    limits = {key: sum((box[int(u > 0)][i]-origin[i])*u for i, u in enumerate(unit))
              for key, box in bounds.items()}
    margins = {k: length-radius-limit for k, limit in limits.items()}
    return dict(min_margin_mm=min(margins.values()), beyond_all=all(v > EPS for v in margins.values()),
                not_beyond=sorted(k for k, v in margins.items() if v <= EPS))


def _trial(scene, shapes, bounds, req, probe, thread, record):
    site = scene.sites[req.site]
    length = req.shank_mm
    engagement = length-site.web_mm
    head = probe.sections[0]
    radius = thread.major_mm/2+probe.radial_allowance_mm
    record.update(engagement_mm=engagement, thread_reserve_mm=thread.depth_mm-engagement,
                  thread_basis=thread.basis, nominal_major_mm=thread.major_mm,
                  tip_clearance_mm=req.lift_mm-length, driver_separation_mm=probe.stroke_mm-req.lift_mm)
    if engagement <= EPS or engagement >= thread.depth_mm-EPS:
        return "thread_range"
    if 2*radius >= site.clearance_diameter_mm-EPS or head.diameter_mm <= site.clearance_diameter_mm+EPS:
        return "fit_review"
    if req.lift_mm <= length+EPS or probe.stroke_mm <= req.lift_mm+EPS:
        return "separation_review"

    row, = check_access(shapes, bounds, scene.sites, [probe], set(), head_stroke=req.lift_mm)
    record["axial"] = row
    if row["status"] != "clear":
        return "axial_"+row["status"]
    origin, n = row["origin_mm"], gp_Dir(*row["outward"]).Coord()
    # The threaded receiver is represented by its nominal envelope only within
    # engagement. Check the rest of the shaft against the real receiver face.
    shank = _cylinder(origin, n, radius, -length, req.lift_mm)
    hits = _hits(shapes, {k: b for k, b in bounds.items() if k != site.tap}, [shank])
    exposed = _cylinder(origin, n, radius, -site.web_mm+4*EPS, req.lift_mm)
    hits.extend(_hits(shapes, {site.tap: bounds[site.tap]}, [exposed]))
    record["shank_hits"] = hits
    if hits:
        return "shank_review"

    bands = [("head", head.diameter_mm/2+probe.radial_allowance_mm,
              req.lift_mm, req.lift_mm+head.length_mm),
             ("shank", radius, req.lift_mm-length, req.lift_mm)]
    lateral = {}
    for name, r, start, end in bands:
        lateral[name] = _hits(shapes, bounds, _swept_band(origin, n, req.side_mm, r, start, end))
    record["side_hits"] = lateral
    if any(h["status"] == "blocked" for hits in lateral.values() for h in hits):
        return "side_blocked"
    if any(lateral.values()):
        return "side_review"
    record["endpoint_projection"] = _projection(bounds, origin, req.side_mm, max(b[1] for b in bands))
    return "stroke_clear"


def side_exits(scene, shapes, bounds, failed, thread_issues):
    threads = {t.site: t for t in scene.thread_envelopes}
    probes = {(p.site, p.name): p for p in scene.access_sweeps}
    invalid = set(failed) | {t["site"] for t in thread_issues}
    results = []
    for req in scene.side_exits:
        record = dict(request=req.model_dump(mode="json"), removal_path_verified=False, production_release=False)
        if req.site in invalid:
            record["status"] = "unverified_site"
        else:
            record["status"] = _trial(scene, shapes, bounds, req, probes[req.site, req.sweep],
                                      threads[req.site], record)
        results.append(record)
    return results
