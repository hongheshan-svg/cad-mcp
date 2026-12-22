"""Counterfactual enlargement of unassigned through bores in one STEP occurrence."""
from collections import ChainMap
import math

from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCP.BRepBuilderAPI import BRepBuilderAPI_Copy, BRepBuilderAPI_MakeVertex
from OCP.BRepExtrema import BRepExtrema_DistShapeShape
from OCP.gp import gp_Pnt
from OCP.BRepCheck import BRepCheck_Analyzer
from OCP.StdFail import StdFail_NotDone
from OCP.TopAbs import TopAbs_SOLID
from OCP.TopExp import TopExp_Explorer

from ..rules import hole_edge_screen_mm
from .step_access import _cylinder, check_access
from .step_pair import _volume
from .step_scene import EPS, _thread_issues
from .step_wall_distance import _compound, _distances, _segment, _split, thread_checks


def _through(row, rims, walls):
    origin, n = row["origin_mm"], row["outward"]
    matches = []
    for i, (p, axis, diameter) in enumerate(rims):
        offset = sum((x-y)*u for x, y, u in zip(p, origin, n))
        if (offset < -EPS or math.dist(p, [x+offset*u for x, u in zip(origin, n)]) > EPS
                or min(math.dist(axis, n), math.dist(axis, [-u for u in n])) > EPS):
            continue
        first = walls[i]
        if "opposite" not in first:
            continue
        for j, (q, _, other) in enumerate(rims):
            second = walls[j]
            length = first["length_mm"]
            if (first["opposite"] == second["edges"] and second.get("opposite") == first["edges"]
                    and first["faces"] == second["faces"] and abs(other-diameter) <= EPS
                    and math.dist(q, [x+length*u for x, u in zip(p, n)]) <= EPS):
                matches.append(dict(site=row["site"], entry_mm=p, exit_mm=q, direction=n,
                                    length_mm=length, original_mm=diameter, rims=[i, j]))
    return matches[0] if len(matches) == 1 else None


def _cut(shape, bore, diameter):
    tool = _cylinder(bore["entry_mm"], bore["direction"], diameter/2, -10*EPS, bore["length_mm"]+10*EPS)
    op = BRepAlgoAPI_Cut(shape, tool)
    if not op.IsDone() or op.Shape().IsNull() or not BRepCheck_Analyzer(op.Shape()).IsValid():
        return None
    result = op.Shape()
    solids = TopExp_Explorer(result, TopAbs_SOLID)
    if not solids.More():
        return None
    solids.Next()
    removed = _volume(shape)-_volume(result)
    expected = math.pi/4*(diameter**2-bore["original_mm"]**2)*bore["length_mm"]
    if solids.More() or removed <= 0 or not math.isclose(removed, expected, rel_tol=1e-7, abs_tol=1e-6):
        return None
    return result, removed


def _midspan(shape, faces, bore, record):
    """Validate a tied minimum on the trimmed faces away from the opening edge."""
    if record["segment"] == "inside_sample_no_crossing" or record["target"] != "GeomAbs_Plane":
        return
    n = bore["direction"]
    a = record["from_mm"]
    along = sum((x-y)*u for x, y, u in zip(a, bore["entry_mm"], n))
    delta = bore["length_mm"]/2-along
    moved = {}
    for field, group in (("from_mm", "straight"), ("to_mm", "other")):
        point = [x+delta*u for x, u in zip(record[field], n)]
        vertex = BRepBuilderAPI_MakeVertex(gp_Pnt(*point)).Vertex()
        query = BRepExtrema_DistShapeShape(vertex, _compound(faces[group]))
        if not query.IsDone() or not query.NbSolution() or not (0 <= query.Value() <= EPS):
            return
        moved[field] = point
    moved["segment"] = _segment(shape, moved["from_mm"], moved["to_mm"])
    record["midspan"] = moved


def _trial(scene, shapes, bounds, walls, bores, probes, option):
    req = scene.access_relief
    key = req.part
    diameter = option["diameter_mm"]
    shape = BRepBuilderAPI_Copy(shapes[key]).Shape()
    for bore in bores:
        cut = _cut(shape, bore, diameter)
        if cut is None:
            return "cut_or_volume_failed"
        shape, removed = cut
        option["removed_mm3"] += removed
    modified = ChainMap({key: shape}, shapes)
    after = check_access(modified, bounds, scene.sites, probes, set())
    option["clear_count"] = sum(r["status"] == "clear" for r in after)
    option["access_issues"] = [r for r in after if r["status"] != "clear"]

    # Measure with the declared thread major diameters present, including standalone holes.
    specs = [s for s in scene.thread_envelopes if s.tap == key]
    extra = [s for s in scene.standalone_threads if s.tap == key]
    threaded = {}
    records = thread_checks(modified, scene.model_copy(update={"thread_envelopes": specs}), walls,
                            extra=extra, inspect_solid=threaded.__setitem__)
    option["thread_issues"] = list(_thread_issues(records))
    option["thread_count"] = len(records)
    if option["thread_issues"] or (records and key not in threaded):
        return "thread_review"
    final = threaded.get(key, shape)
    for bore in bores:
        faces = _split(final, bore["entry_mm"], bore["exit_mm"], diameter/2, None)
        if not faces:
            return "unverified_wall"
        measure = _distances(final, {"web": faces["straight"]}, faces["other"])
        if not measure:
            return "unverified_wall"
        _midspan(final, faces, bore, measure["web"])
        option["walls"].append(dict(site=bore["site"], **measure["web"]))
    # A nearest plane may be internal. Flag it for edge review without declaring an outline.
    option["edge_screen_mm"] = hole_edge_screen_mm(diameter)
    option["plane_review_sites"] = [w["site"] for w in option["walls"]
                                    if w["target"] == "GeomAbs_Plane"
                                    and w["distance_mm"] < option["edge_screen_mm"]]
    if any(w["distance_mm"] < req.min_web_mm+EPS for w in option["walls"]):
        return "web_limit"
    if any(w.get("midspan", w)["segment"] != "inside_sample_no_crossing" for w in option["walls"]):
        return "unverified_wall"
    if option["access_issues"]:
        return "access_review"
    return "edge_review" if option["plane_review_sites"] else "engineering_review"


def trial_relief(scene, shapes, bounds, rims, walls, checks, wall_checks, access, failed, unassigned):
    req = scene.access_relief
    key = req.part
    source = next(p for p in scene.parts if p.id == key)
    siblings = [p.id for p in scene.parts if p.sha256 == source.sha256 and p.id != key]
    bores, options = [], []
    result = dict(request=req.model_dump(mode="json"), source_sha256=source.sha256,
                  unchanged_instances=siblings, bores=bores, options=options, production_release=False)
    specs = {t.site for t in scene.thread_envelopes}
    if (failed or any(r["part"] == key for r in unassigned)
            or any(s.tap == key and i not in specs for i, s in enumerate(scene.sites))):
        return dict(result, status="incomplete_registration")
    claimed = {(r["part"], r["rim_index"]): r["site"] for r in checks if "rim_index" in r}
    used = set()
    for row in access:
        if row["name"] != req.name or key not in row.get("neighbor_obstructions", []):
            continue
        bore = _through(row, rims[key], walls[key])
        if not bore or used.intersection(bore["rims"]):
            return dict(result, status="unverified_through_bore")
        used.update(bore["rims"])
        roles = {(k, site) for (k, i), site in claimed.items() if k in siblings and i in bore["rims"]}
        bore["shared_roles"] = [dict(part=k, site=site) for k, site in sorted(roles, key=str)]
        bores.append(bore)
        if any((key, i) in claimed for i in bore["rims"]):
            return dict(result, status="scheduled_bore")
        hits = [(s, h) for s in row["sections"] for h in s["hits"] if h["part"] == key]
        if any(h["status"] == "unresolved" for _, h in hits):
            return dict(result, status="unresolved_obstruction")
        bore["required_mm"] = max(s["swept_diameter_mm"] for s, _ in hits)+2*req.extra_radial_mm
    if not bores or len(bores) > 16:
        return dict(result, status="no_target" if not bores else "too_many_bores")
    probes = [p for p in scene.access_sweeps if p.name == req.name]
    for diameter in sorted(req.diameters_mm):
        option = dict(diameter_mm=diameter, removed_mm3=0., walls=[])
        options.append(option)
        if any(diameter < b["required_mm"] or diameter <= b["original_mm"]+EPS for b in bores):
            option["status"] = "undersize"
            continue
        try:
            option["status"] = _trial(scene, shapes, bounds, wall_checks, bores, probes, option)
        except (ValueError, StdFail_NotDone):
            option["status"] = "unresolved"
    return dict(result, status="review")
