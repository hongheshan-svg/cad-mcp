"""Collect the registered graph, independently of the selected review views."""
from __future__ import annotations

from collections import defaultdict

from .. import rules
from ..changeset import _sha256
from ..drawing_delivery import check_delivery
from ..drawing_scope import spec_digest


def invalid_registered_drawings(models, owners):
    """Existing sheets are protected from overwrite even when they need repair."""
    result = []
    for model in models.values():
        if model.kind != "drawing" or model.spec.model not in owners:
            continue
        if model.spec.model not in model.deps or not _current(model):
            result.append(dict(model=model.spec.model, name=model.name,
                               rules=sorted({f["rule"] for f in model.findings if f["severity"] == "error"}),
                               regen=model.regen["status"], needs_rebuild=model.needs_rebuild,
                               file_present=model.file.is_file()))
    return result


def external_drawing_checks(session, models, scope):
    """Show file occurrences missed by registered-model drawing jobs.

    Evaluate the same project-wide identity and BOM history as delivery,
    then show only the occurrences reached by the requested assembly scope.
    """
    references = defaultdict(list)
    for name, model in models.items():
        if model.kind != "assembly" or (scope is not None and name not in scope):
            continue
        for occurrence in model.resolved.instances:
            source = occurrence.source.source
            if source.startswith("file:"):
                references[source].append({"assembly": name, "instance": occurrence.id})
    if not references:
        return []
    delivery = drawing_delivery(session, models)
    pending = set(delivery["pending_part_sources"])
    issues = defaultdict(list)
    for issue in delivery["issues"]:
        if issue.get("source") in references:
            issues[issue["source"]].append(issue["reason"])
    result = []
    for row in delivery["models"]:
        key = row["source"]
        if key not in references:
            continue
        observed = row["observed"]
        result.append(dict(source=key, part_no=observed["part_no"], title=observed["title"],
                           configuration=observed["configuration"], role=(row["required"] or {}).get("role"),
                           pending=key in pending, issues=issues[key], occurrences=references[key]))
    return result


def _model_row(spec, drawings, problems):
    role = ("assembly" if spec.kind == "assembly" else
            "buy" if spec.category in ("purchased", "standard") else "make")
    return dict(part_no=spec.part_no, title=spec.title, role=role,
                spec_sha256=spec_digest(spec.model_dump(mode="json")),
                drawings=sorted(drawings), problems=problems)


def planned_delivery(service, project, revision, jobs, stations):
    """Compare a self-contained proposed queue to policy without using live session files."""
    baseline = service.policy.delivery_for(project)
    inventory = {}

    def add(key, spec, drawing):
        effective = drawing.for_ai()
        name = service._name_of(effective)
        row = inventory[key] = _model_row(spec, [name], [])
        if baseline and baseline.study_sha256:
            row["drawing_spec_sha256"] = {name: spec_digest(effective.planning_payload())}
        return row

    for job in jobs:
        add("part:" + job.part.name, job.part, job.drawing)
    for assembly, assembly_drawing, resolved in stations:
        owner = add("asm:" + assembly.name, assembly, assembly_drawing)
        owner["instances"] = {}
        for occurrence in resolved.instances:
            if occurrence.id in owner["instances"]:
                owner["problems"].append("duplicate_instance")
            owner["instances"][occurrence.id] = occurrence.source.source
    manifest = service.policy.drawing_baseline_for(project) if baseline and baseline.study_sha256 else None
    return check_delivery(inventory, baseline, revision, study_baseline=manifest)


def drawing_delivery(session, models, revision=None):
    baseline = session.policy.delivery_for(session.project)
    assemblies = [m for m in models.values() if m.kind == "assembly"]
    if not baseline and not any(i.source.source.startswith("file:") for a in assemblies for i in a.resolved.instances):
        return None

    problems = defaultdict(list)
    drawings = defaultdict(list)
    bound = baseline and baseline.study_sha256
    sheet_specs = defaultdict(dict)
    # Only accept provenance recorded by the BOM property writer, never an
    # arbitrary change to an imported model between validation and publication.
    transitions = defaultdict(dict)
    for drawing in models.values():
        if drawing.kind != "drawing":
            continue
        owner = drawing.spec.model
        drawings[owner].append(drawing.name)
        if bound:
            sheet_specs[owner][drawing.name] = spec_digest(drawing.spec.planning_payload())
        if not _current(drawing) or owner not in drawing.deps:
            problems[owner].append("invalid_drawing")
            continue
        for change in drawing.extra.get("workspace_bom_properties", ()):
            transitions[change["file"]][change["after_sha256"]] = change["before_sha256"]

    inventory = {}
    files = {}
    for model in models.values():
        if model.kind not in {"assembly", "part"}:
            continue
        name = model.name
        assembly = model.kind == "assembly"
        key = ("asm:" if assembly else "part:") + name
        if not _current(model):
            problems[name].append("invalid_model")
        if model.extra.get("placeholder_instances"):
            problems[name].append("placeholder_instances")
        row = inventory[key] = _model_row(model.spec, drawings[name], problems[name])
        if bound:
            row["drawing_spec_sha256"] = sheet_specs[name]
        if not assembly:
            continue
        row["instances"] = {}
        for occurrence in model.resolved.instances:
            info = occurrence.source
            source = info.source
            if occurrence.id in row["instances"]:
                problems[name].append("duplicate_instance")
            row["instances"][occurrence.id] = source
            if source.startswith(("asm:", "part:")):
                continue
            item = dict(part_no=info.part_no, title=info.title, configuration=info.native_configuration)
            if source.startswith("file:"):
                path = (session.work / source[5:]).resolve()
                if info.kind == "assembly" or info.native_members:
                    # A saved subassembly isn't a leaf. Never grant a purchase
                    # exemption for all its children from the parent alone.
                    item.update(problems=["unregistered_subassembly"],
                                members=[m["name"] for m in info.native_members if not m["suppressed"]])
                if not path.is_relative_to(session.work.resolve()) or not path.is_file():
                    item.setdefault("problems", []).append("file_unavailable")
                else:
                    relative = path.relative_to(session.work).as_posix()
                    if relative not in files:
                        files[relative] = _sha256(path)
                    digest = files[relative]
                    lineage = [digest]
                    changes = transitions[relative]
                    while digest in changes and changes[digest] not in lineage:
                        digest = changes[digest]
                        lineage.append(digest)
                    item.update(sha256=files[relative], verified_hashes=lineage)
            else:
                item["role"] = "buy"
            if inventory.setdefault(source, item) != item:
                problems[name].append("inconsistent_component")
    manifest = session.policy.drawing_baseline_for(session.project) if bound else None
    result = check_delivery(inventory, baseline, revision, study_baseline=manifest)
    result["file_sha256"] = files
    return result


def _current(model):
    return (model.file.is_file() and not model.needs_rebuild and not model.edited_outside_spec
            and model.regen["status"] != "errors" and rules.summarize(model.findings)["passed"]
            and (not model.spec_basis_sha256 or _sha256(model.file) == model.spec_basis_sha256))
