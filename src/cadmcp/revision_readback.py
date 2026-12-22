"""Compare a single planned part replacement with two independently reviewed SW assemblies."""
import math
from pathlib import Path, PureWindowsPath

from .assembly_revision import AssemblyRevision, plan_assembly_revision
from .axial_overlap import _measurement
from .drawing_delivery import Digest, Label
from .drawing_set import DrawingSet, ReviewFile
from .expr import resolve_parameters
from .interference_evidence import confirmed_hits
from .ir import AssemblySpec
from .ir.assembly_resolve import component_frames, same_frame
from .ir.common import Strict
from .ir.resolve import ResolvedRef
from .stepped_joint import _rigid_matrix


class RevisionCapture(Strict):
    drawings: DrawingSet
    interference: ReviewFile
    assembly_revision: Label
    part_no: Label
    part_sha256: Digest
    configuration: Label


class RevisionReadback(Strict):
    plan: AssemblyRevision
    before: RevisionCapture
    after: RevisionCapture


def _file_key(source):
    kind, _, value = source.partition(":")
    if kind == "part":
        value += ".SLDPRT"
    path = PureWindowsPath(value)
    if kind not in ("file", "part") or path.suffix.lower() != ".sldprt":
        raise ValueError("requires a flat part or SLDPRT source")
    return path.name.casefold()


def _instances(spec, structure, coverage):
    """Use the design instance id across batches, never the SW occurrence suffix."""
    files = {row["model"]: row for row in coverage}
    if len({Path(f).name.casefold() for f in files}) != len(files):
        raise ValueError("ambiguous component basenames")
    definitions = {row["path"][0]: row["definition"] for row in structure["native"] if row["path"]}
    parts, available = {}, {}
    for loc in structure["locations"]:
        name, = loc["path"]
        if definitions.pop(name) != loc["definition"]:
            raise ValueError("inconsistent occurrence identity")
        file, config = loc["definition"].rsplit("|", 1)
        if files[file]["configuration"] != config:
            raise ValueError("occurrence configuration mismatch")
        parts[name] = file, config, _rigid_matrix(loc["matrix_mm"])
        available.setdefault(Path(file).name.casefold(), set()).add(name)
    if definitions or spec.bom_extras:
        raise ValueError("missing poses or non-modelled BOM extras")
    references = {c.id: {"CS_Origin": ResolvedRef("CS_Origin", "csys", (0., 0., 0.))} for c in spec.components}
    frames = component_frames(spec, resolve_parameters(spec.parameters), references)
    mapping, matched, sources = {}, {}, {}
    for iid, component, matrix in frames:
        key = _file_key(component.source)
        if sources.setdefault(key, component.source.casefold()) != component.source.casefold():
            raise ValueError("ambiguous component sources")
        found = [name for name in available.get(key, ()) if same_frame(parts[name][2], matrix)]
        if len(found) != 1:
            raise ValueError(f"{iid}: missing, moved or ambiguous occurrence of {key}")
        name, = found
        available[key].remove(name)
        mapping[name] = iid
        matched[iid] = dict(occurrence=name, row=files[parts[name][0]], pose=parts[name][2])
    if len(matched) != len(parts):
        raise ValueError("unplanned occurrences in assembly")
    return parts, mapping, matched


def _bind(capture, spec, records, target_ids):
    report, structure, candidates, interference = records
    assembly = report["assembly"]
    title = assembly["title"]
    if (Path(assembly["model"]).stem != spec.name or title["PartNo"] != spec.part_no
            or title["Description"] != spec.title or title.get("Revision") != capture.assembly_revision
            or interference["file"] != assembly["model"]):
        raise ValueError("wrong assembly, title or revision")
    rows = report["coverage"]
    if report["absent"] or any(r["status"] not in {"linked", "scope_review"} for r in rows):
        raise ValueError("missing, ambiguous or mismatched drawing requirements")
    targets = [r for r in rows if r["part_no"] == capture.part_no]
    if len(targets) != 1:
        raise ValueError("expected one replacement BOM row")
    target, = targets
    if (target["status"] != "linked" or target["configuration"] != capture.configuration
            or target["model_sha256"] != capture.part_sha256
            or not capture.drawings.requirements[capture.part_no].revision):
        raise ValueError("replacement needs an exact part hash, configuration and revision-bound sheet")
    parts, names, occurrences = _instances(spec, structure, rows)
    if {iid for iid, item in occurrences.items() if item["row"] is target} != set(target_ids):
        raise ValueError("replacement is bound to the wrong occurrences")
    hits = confirmed_hits(interference, parts, assembly["model_sha256"], structure["configuration"],
                          {r["model"]: r["model_sha256"] for r in rows})
    by_id = {}
    for pair, hit in hits.items():
        volume, center, box = _measurement(hit)
        by_id[tuple(sorted(names[name] for name in pair))] = dict(
            components=pair, volume_mm3=volume, centroid_mm=center, body_box_mm=box)
    used = {r["matches"][0]["drawing_sha256"] for r in rows if r["status"] == "linked"}
    summary = dict(assembly=assembly, replacement=target, counts=report["counts"],
                   structure_sha256=capture.drawings.structure.sha256, interference_sha256=capture.interference.sha256,
                   excluded=[dict(drawing=c["drawing"], part_no=c["title"]["PartNo"], pdf_sha256=c["pdf_sha256"])
                             for c in candidates if c["drawing_sha256"] not in used],
                   pending={r["part_no"]: (r["matches"][0]["pending"] if r["status"] == "linked" else [r["role"]])
                            for r in rows if r["status"] != "linked" or r["matches"][0]["pending"]})
    return summary, occurrences, by_id


def _unchanged_fields(row):
    result = {k: row[k] for k in ("model_sha256", "configuration", "part_no", "title", "material", "qty", "role")}
    if row["status"] == "linked":
        match, = row["matches"]
        result.update(drawing_sha256=match["drawing_sha256"], pdf_sha256=match["pdf_sha256"])
    return result


def compare_revision(request, before, after):
    plan = plan_assembly_revision(request.plan)
    revised = AssemblySpec.model_validate(plan["assembly"])
    if (request.before.part_sha256 == request.after.part_sha256
            or before[1]["configuration"] != after[1]["configuration"]):
        raise ValueError("expected a different replacement model and unchanged assembly configuration")
    a, old, previous = _bind(request.before, request.plan.assembly, before, plan["instances"])
    b, new, current = _bind(request.after, revised, after, plan["instances"])
    if old.keys() != new.keys():
        raise ValueError("assembly instance population changed")
    instances = []
    for iid, original in old.items():
        changed = iid in plan["instances"]
        latest = new[iid]
        left, right = original["row"], latest["row"]
        if not same_frame(original["pose"], latest["pose"]):
            raise ValueError(f"{iid}: placement changed between revisions")
        if not changed and _unchanged_fields(left) != _unchanged_fields(right):
            raise ValueError(f"{iid}: unplanned change to model, BOM or drawing")
        instances.append(dict(id=iid, replacement=changed, before=original["occurrence"], after=latest["occurrence"],
                              before_item=left["item"], after_item=right["item"]))
    differences = []
    for pair in sorted(previous.keys() | current.keys()):
        left, right = previous.get(pair), current.get(pair)
        if not left or not right:
            state = "added" if right else "removed"
        else:
            same = (abs(left["volume_mm3"]-right["volume_mm3"]) <= 1e-5
                    and math.dist(left["centroid_mm"], right["centroid_mm"]) <= 1e-5
                    and math.dist(left["body_box_mm"], right["body_box_mm"]) <= 1e-5)
            state = "unchanged" if same else "changed"
        differences.append(dict(instances=pair, status=state, before=left, after=right))
    return dict(status="hold", basis=plan["basis"], before=a, after=b, instances=instances,
                replaced=plan["instances"], interferences=differences,
                counts={key: sum(h["status"] == key for h in differences)
                        for key in ("added", "removed", "changed", "unchanged")},
                production_release=False, purchase_authorized=False, interference_waived=False,
                independent_geometry_verified=False, configuration_on_part_sheet_verified=False)
