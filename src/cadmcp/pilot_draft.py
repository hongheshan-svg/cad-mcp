"""Transfer verified nominal pilot extensions to a separate trial part in scene coordinates."""
import math

from .ir import PartSpec
from .ir.resolve import resolve_part


def draft_pilot_part(report, spec: PartSpec, tap: str):
    scene = report["scene"]
    groups = [g for g in report["pilot_trial_results"] if g["part"] == tap]
    if len(groups) != 1 or groups[0]["status"] != "screened":
        raise ValueError("expected a screened joint pilot trial for the requested occurrence")
    if any(r["part"] == tap for r in report["unassigned_blind_pilots"]):
        raise ValueError("unassigned pilot on trial part")
    sites = {i: s for i, s in enumerate(scene["sites"]) if s["tap"] == tap}
    walls = {w["site"]: w for w in report["wall_checks"] if w["part"] == tap and w["role"] == "drill"}
    threads = {t["site"]: t for t in scene["thread_envelopes"] if t["tap"] == tap}
    edits = {c["site"]: c for c in groups[0]["changes"]}
    if not sites or not (sites.keys() == walls.keys() == threads.keys() == edits.keys()):
        raise ValueError("expected complete paired pilot coverage")
    if set(report["failed_sites"]).intersection(sites):
        raise ValueError("unresolved paired site")
    data = spec.model_dump(mode="json")
    data.update(name=spec.name + "Trial", part_no="TEST-" + (spec.part_no or spec.name))
    features = {f["name"]: f for f in data["features"] if f.get("feature") == "hole"}
    used, changes = set(), []
    for hole in resolve_part(spec).holes:
        if (hole.type != "tapped" or hole.through or not hole.drill_point_depth
                or hole.pilot_depth_tolerance or hole.thread_depth_tolerance
                or type(features[hole.name].get("depth")) not in (float, int)):
            raise ValueError("expected direct nominal blind tap depths and explicit tips")
        depths = set()
        for inst in hole.instances:
            candidates = [i for i, s in sites.items()
                          if math.dist(inst.xyz, s["entry_mm"]) <= 1e-5
                          and math.dist(inst.normal, [-x for x in s["inward"]]) <= 1e-7]
            if len(candidates) != 1 or candidates[0] in used:
                raise ValueError("ambiguous or missing pilot in scene frame")
            i, = candidates
            used.add(i)
            w, t, edit = walls[i], threads[i], edits[i]
            if (w["status"] != "matched" or edit["status"] != "above_supplied_limit"
                    or max(abs(hole.drill - sites[i]["drill_diameter_mm"]),
                           abs(hole.depth - w["straight_mm"]),
                           abs(hole.depth + hole.drill_point_depth - w["total_mm"]),
                           abs(hole.thread_depth - t["depth_mm"]), abs(hole.nominal - t["major_mm"])) > 1e-5):
                raise ValueError("pilot or thread geometry mismatch")
            depths.add(edit["requested_mm"])
            changes.append(dict(group=hole.name, index=inst.index, site=i, original_mm=hole.depth,
                                trial_mm=edit["requested_mm"], nearest_mm=edit["nearest_mm"]))
        if len(depths) != 1:
            raise ValueError("trial would split a shared hole depth")
        features[hole.name]["depth"] = depths.pop()
    if used != sites.keys():
        raise ValueError("unmapped scene pilots")
    trial = PartSpec.model_validate(data)
    revised = resolve_part(trial)
    for h in revised.holes:
        if abs(h.depth - features[h.name]["depth"]) > 1e-6:
            raise ValueError("trial depth did not resolve")
    return dict(spec=trial.model_dump(mode="json", exclude_unset=True), changes=changes,
                removed_mm3=sum(c["removed_mm3"] for c in edits.values()),
                scope="declared_pilots_only", status="review", production_release=False)
