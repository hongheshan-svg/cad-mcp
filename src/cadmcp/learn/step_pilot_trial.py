"""Offline STEP pilot extensions on disposable solids. Never overwrite the source."""
import math
from types import SimpleNamespace

from OCP.BRepAdaptor import BRepAdaptor_Surface
from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
from OCP.BRepBuilderAPI import BRepBuilderAPI_Copy
from OCP.BRepCheck import BRepCheck_Analyzer
from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder
from OCP.StdFail import StdFail_NotDone
from OCP.TopAbs import TopAbs_SOLID
from OCP.TopExp import TopExp_Explorer
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

from .step_pair import _volume
from .step_wall_distance import _TOL, _split, thread_checks, wall_distances


def _extend(shape, site, drill, depth, record):
    axis = gp_Dir(*site.inward)
    radius = site.drill_diameter_mm/2
    tip = math.dist(site.entry_mm, drill["apex_mm"])-drill["straight_mm"]
    if tip <= _TOL:
        record["status"] = "invalid_tip"
        return

    def point(d):
        return [x+d*n for x, n in zip(site.entry_mm, axis.Coord())]

    # Align the periodic tool seam to the existing cylinder for oblique placements.
    existing = _split(shape, site.entry_mm, point(drill["straight_mm"]), radius, drill["apex_mm"])
    if not existing:
        record["status"] = "unresolved_original_wall"
        return
    surface = BRepAdaptor_Surface(existing["straight"][0]).Cylinder()
    radial = surface.XAxis().Direction()
    start = gp_Ax2(gp_Pnt(*site.entry_mm), axis, radial)
    end = gp_Ax2(gp_Pnt(*point(depth)), axis, radial)
    shaft = BRepPrimAPI_MakeCylinder(start, radius, depth).Shape()
    cone = BRepPrimAPI_MakeCone(end, radius, 0., tip).Shape()
    tool = BRepAlgoAPI_Fuse(shaft, cone)
    if not tool.IsDone() or tool.Shape().IsNull():
        record["status"] = "invalid_tool"
        return
    cut = BRepAlgoAPI_Cut(shape, tool.Shape())
    if not cut.IsDone():
        record["status"] = "invalid_cut"
        return
    # Join the original and extended cylindrical faces before remeasuring the wall.
    cut.SimplifyResult(True, True)
    result = cut.Shape()
    if result.IsNull() or not BRepCheck_Analyzer(result).IsValid():
        record["status"] = "invalid_cut"
        return
    solids = TopExp_Explorer(result, TopAbs_SOLID)
    if not solids.More():
        record["status"] = "missing_solid"
        return
    solids.Next()
    if solids.More():
        record["status"] = "split_solid"
        return
    removed = _volume(shape)-_volume(result)
    expected = math.pi*radius**2*(depth-drill["straight_mm"])
    record.update(expected_mm3=expected, removed_mm3=removed, apex_mm=point(depth+tip))
    if removed <= 0 or not math.isclose(removed, expected, rel_tol=1e-7, abs_tol=1e-6):
        record["status"] = "volume_mismatch"
        return
    drill.update(straight_mm=depth, total_mm=depth+tip, apex_mm=record["apex_mm"])
    return result


def _part_trial(shape, key, changes, scene, sites, walls, records, comparison):
    drills = {w["site"]: dict(w) for w in walls if w["role"] == "drill" and w["part"] == key}
    if not drills or any(w["status"] != "matched" for w in drills.values()):
        return "unmatched_drill"
    shape = BRepBuilderAPI_Copy(shape).Shape()
    for change, record in zip(changes, records, strict=True):
        drill = drills[change.site]
        record["original_mm"] = drill["straight_mm"]
        if change.new_straight_mm < drill["straight_mm"]-_TOL:
            return "shortening_unsupported"
        if abs(change.new_straight_mm-drill["straight_mm"]) <= _TOL:
            record.update(expected_mm3=0., removed_mm3=0., apex_mm=drill["apex_mm"])
            continue
        shape = _extend(shape, sites[change.site], drill, change.new_straight_mm, record)
        if shape is None:
            return "cut_not_verified"

    if comparison is not None:
        from .port_body import _residual

        candidate, evidence = comparison
        evidence.update(delta_mm3=_volume(candidate) - _volume(shape),
                        trial_minus_readback=_residual(shape, candidate),
                        readback_minus_trial=_residual(candidate, shape))
        matches = (not evidence["trial_minus_readback"] and not evidence["readback_minus_trial"]
                   and abs(evidence["delta_mm3"]) <= 1e-4)
        evidence["status"] = "matched" if matches else "different"
    # Evaluate all changes together. Adjacent declared thread envelopes can be
    # closer than the original pilot surfaces.
    subset = SimpleNamespace(sites=scene.sites, thread_envelopes=[s for s in scene.thread_envelopes if s.tap == key])
    extra = [s for s in scene.standalone_threads if s.tap == key]
    profiles = thread_checks({key: shape}, subset, list(drills.values()), extra=extra)
    by_site = {p["site"]: p for p in profiles}
    resolved = all(p["status"] in ("measured", "measured_with_shoulder") for p in profiles)
    for change, record in zip(changes, records, strict=True):
        distances = wall_distances(shape, sites[change.site], drills[change.site])
        record["pilot_surfaces"] = distances
        if not distances or any(d["segment"] != "inside_sample_no_crossing" for d in distances.values()):
            record["status"] = "unresolved_wall"
            continue
        samples = list(distances.values())
        profile = by_site.get(change.site)
        if profile:
            record["thread_profile"] = profile
            if profile["status"] != "measured":
                record["status"] = "review_thread_profile"
                continue
            samples.extend(profile["surface_distances"].values())
        minimum = min(d["distance_mm"] for d in samples)
        record["nearest_mm"] = minimum
        if change.min_wall_mm is None:
            record["status"] = "missing_wall_limit"
        elif minimum <= change.min_wall_mm+_TOL:
            record["status"] = "wall_at_or_below_limit"
        else:
            record["status"] = "above_supplied_limit"
    if not resolved or set(drills) != set(by_site):
        return "thread_coverage_incomplete"
    return "screened" if all(r["status"] == "above_supplied_limit" for r in records) else "review"


def pilot_trials(shapes, scene, sites, walls, *, readback=None):
    results = []
    for key in dict.fromkeys(c.tap for c in scene.pilot_trials):
        changes = [c for c in scene.pilot_trials if c.tap == key]
        records = [dict(site=c.site, requested_mm=c.new_straight_mm, min_wall_mm=c.min_wall_mm,
                        status="not_verified") for c in changes]
        comparison = None
        if readback is not None and key == readback[0]:
            comparison = (readback[1], dict(status="not_verified"))
        try:
            status = _part_trial(shapes[key], key, changes, scene, sites, walls, records, comparison)
            if comparison and comparison[1]["status"] != "matched" and status == "screened":
                status = "readback_mismatch"
        except (StdFail_NotDone, ValueError):
            status = "unresolved_geometry"
        results.append(dict(part=key, status=status, changes=records, scope="occurrence_only",
                            production_release=False))
        if comparison:
            results[-1]["readback"] = comparison[1]
    return results
