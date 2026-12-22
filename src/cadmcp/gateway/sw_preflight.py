"""Compile self-contained drawing queues without starting a CAD target."""
from collections import Counter
import math
from pathlib import Path

from .. import general_tolerances
from ..adapters.solidworks.compile import compile_assembly, compile_model_drawing, compile_part
from ..detailing import check_drawing, plan_assembly_drawing, plan_part_drawing
from ..errors import CadError, SPEC_INVALID
from ..ir.assembly_resolve import check_bom_numbers, resolve_assembly
from ..ir.resolve import resolve_part
from ..ir.sheet_metal_mass import window_plan
from ..nominal_mounting import nominal_mounting
from ..rules import angle_edge_review, check_part
from ..section import counterbore_column_section, section_scope
from ..drill_walls import drill_wall_plan
from ..slot_walls import slot_wall_plan
from .drawing_delivery import planned_delivery
from .project_mounting import schedule_report
from .service import Model


def _section_option(spec, part, filename, frame):
    """Compile a separate alternative without changing the submitted drawing or its findings."""
    try:
        patch = {"sections": "auto"}
        trial = spec.model_copy(deep=True, update=patch)
        candidate = plan_part_drawing(trial, part, frame_left_mm=frame)
        if not candidate.sections:
            return dict(status="manual_review", reason="no_automatic_section")
        types = [view.type for view in candidate.views]
        if ("views" not in spec.model_fields_set and "right" in types and "left" not in types
                and any(s.kind == "local" for s in candidate.sections) and counterbore_column_section(part)):
            # Add the axial cut without losing the right-hand profile and its leaders.
            types.insert(types.index("right") + 1, "left")
            patch["views"] = [dict(type=t) for t in types]
            trial = type(spec).model_validate({**spec.planning_payload(), **patch})
            candidate = plan_part_drawing(trial, part, frame_left_mm=frame)
            if not any(s.counterbore_column for s in candidate.sections):
                return dict(status="manual_review", reason="no_axial_section")
        candidate.name = trial.name or f"{trial.model}_DRW"
        findings = check_drawing(candidate)
        ops = compile_model_drawing(candidate, filename, part, {}, "cut")
        cuts = [op for op in ops if op.op in {"section_cut", "broken_out_section"}]
        if len(cuts) != len(candidate.sections) or any(f["severity"] == "error" for f in findings):
            return dict(status="manual_review", reason="section_plan_incomplete", findings=findings)
        scope = section_scope(part, candidate.sections)
        if any(s.counterbore_column for s in candidate.sections) and not any(
                cut["axial_counterbores"] for cut in scope["cuts"]):
            return dict(status="manual_review", reason="missing_counterbore_shoulders", **scope)
        return dict(status="candidate", drawing_patch=patch, findings=findings, native_executed=False, **scope)
    except (CadError, ValueError) as exc:
        return dict(status="manual_review", reason=str(exc))


def preflight(service, jobs, assembly, assembly_drawing, frame, required=None, *,
              delivery_project=None, delivery_revision=None, quantity_per_assembly=False, stations=None):
    if stations is not None and (not stations or assembly or assembly_drawing or required is not None):
        raise CadError(SPEC_INVALID, "supply nonempty stations instead of a single assembly and schedule")
    if quantity_per_assembly and assembly is None and not stations:
        raise CadError(SPEC_INVALID, "quantity_per_assembly requires an assembly")
    if delivery_project is None and delivery_revision is not None:
        raise CadError(SPEC_INVALID, "delivery_revision requires delivery_project")
    for label in (delivery_project, delivery_revision):
        if label is not None and (not label.strip() or label != label.strip()):
            raise CadError(SPEC_INVALID, "expected a project or revision without surrounding whitespace")
    groups = [(s.assembly, s.drawing, schedule_report(s.assembly, s.required_mounting_sites))
              for s in stations or ()]
    if stations is None:
        schedule = schedule_report(assembly, required)
        if assembly:
            groups.append((assembly, assembly_drawing, schedule))
    if not jobs or (assembly is None) != (assembly_drawing is None):
        raise CadError(SPEC_INVALID, "supply jobs and optionally both assembly and assembly_drawing")
    if not math.isfinite(frame) or frame < 0:
        raise CadError(SPEC_INVALID, "expected a nonnegative drawing frame margin")
    specs = [spec for job in jobs for spec in (job.part, job.drawing)]
    numbers = [("part:" + job.part.name, job.part.part_no) for job in jobs]
    sources = set()
    for owner, drawing, _ in groups:
        if drawing.model != owner.name:
            raise CadError(SPEC_INVALID, "assembly drawing references the wrong model")
        sources.update(c.source for c in owner.components)
        specs.extend([owner, drawing])
        numbers.append(("asm:" + owner.name, owner.part_no))
    if groups and sources != {"part:" + job.part.name for job in jobs}:
        raise CadError(SPEC_INVALID, "preflight requires exactly the submitted part sources")
    names = [service._name_of(s).casefold() for s in specs]
    check_bom_numbers(numbers)
    if len(set(names)) != len(names):
        raise CadError(SPEC_INVALID, "duplicate document name or part number")

    models, documents = {}, []
    compiled = []

    def record(spec, ops, findings, **extra):
        documents.append(dict(name=service._name_of(spec), kind=spec.kind,
                              operations=dict(Counter(op.op for op in ops)), findings=findings, **extra))

    def sheet(spec, model, filename, planner):
        spec = spec.for_ai()
        plan = planner(spec, model, frame_left_mm=frame)
        plan.name = service._name_of(spec)
        # Check source grades as well as the text that survived planning.
        findings = (check_drawing(plan) + general_tolerances.spec_findings(spec)
                    + general_tolerances.review_findings(general_tolerances.review(spec)))
        ops = compile_model_drawing(plan, filename, model, {}, "cut")
        saves = [op.args for op in ops if op.op == "save_as"]
        if saves != [dict(name=plan.name, ext=".SLDDRW")]:
            raise CadError(SPEC_INVALID, f"unexpected SW drawing save target for {plan.name}")
        pilots = [item for op in ops if op.op == "export"
                  for item in op.args.get("reverse_counterbores", ()) if item.get("pilot")]
        slots = [item for op in ops if op.op == "export"
                 for item in op.args.get("reverse_counterbores", ()) if "slot_angle_deg" in item]
        extra = dict(save_target=plan.name + ".SLDDRW")
        if plan.model_kind == "part" and spec.sections == "none" and any(f["rule"] == "D015" for f in findings):
            extra["section_option"] = _section_option(spec, model, filename, frame)
        if plan.model_kind == "part" and plan.sections:
            extra["section_scope"] = section_scope(model, plan.sections)
        record(spec, ops, findings, designer=spec.title_block["designer"], model=spec.model,
               dimensions=len(plan.dims), views=len(plan.views), **extra,
               **({"saved_pilot_notes": pilots} if pilots else {}),
               **({"saved_slot_notes": slots} if slots else {}),
               **({"technical_notes": plan.notes} if any("[[=" in line for line in spec.notes) else {}))

    for job in jobs:
        part = resolve_part(job.part)
        findings = check_part(part)
        slots = slot_wall_plan(part)
        drills = drill_wall_plan(part)
        windows = window_plan(part)
        angle = angle_edge_review(part)
        record(job.part, compile_part(job.part, part), findings,
               **({"angle_edge_review": angle} if angle else {}),
               **({"window_plate": dict(through_cuts=len(part.pockets), upright_rounds=len(windows["rounds"]),
                                        volume_mm3=windows["volume"], mass_kg=part.mass_kg,
                                        countersinks=sum(len(h.instances) for h in part.holes if h.csink),
                                        native_verified=False)} if windows else {}),
               **({"saved_drill_wall_plan": drills} if drills else {}),
               **({"saved_slot_wall_plan": slots} if slots else {}))
        filename = Path(part.name + ".SLDPRT")
        if groups:
            models[part.name] = Model(part.name, "part", job.part, part, filename, set(), {}, findings)
        sheet(job.drawing, part, filename, plan_part_drawing)

    def source(key):
        if key.startswith("lib:"):  # BOM-only extras. Components are checked above.
            return service._source_info(key, models)
        if not key.startswith("part:") or key[5:] not in models:
            raise CadError(SPEC_INVALID, "preflight does not resolve external sources")
        return service._source_info(key, models)

    by_name = {doc["name"]: doc for doc in documents}
    quantities_to_check = {"part:" + j.part.name: j for j in jobs
                           if quantity_per_assembly or j.prints_single_assembly_quantity()}
    for assembly, assembly_drawing, schedule in groups:
        resolved = resolve_assembly(assembly, source)
        compiled.append((assembly, assembly_drawing, resolved))
        if quantities_to_check:
            for row in resolved.bom():
                job = quantities_to_check.get(row["source"])
                if job is None:
                    continue
                expected = row["qty"]
                entries = job.quantity_entry()
                doc = by_name[service._name_of(job.drawing)]
                check = dict(expected=expected, supplied=entries, print_verified=False)
                if stations:
                    doc.setdefault("station_quantities", {})[assembly.name] = check
                else:
                    doc["quantity_check"] = check
                if entries != {"Quantity": str(expected)}:
                    doc["findings"].append(dict(rule="quantity_per_assembly", severity="error",
                                                target="title_block.Quantity",
                                                message=f"{assembly.name} 单台明细用量为 {expected}，请核对数量属性和单位"))
        paths = {c.id: str(models[c.source[5:]].file) for c in assembly.components}
        mounting = nominal_mounting(assembly.mounting_sites, resolved,
                                    {c.source: models[c.source[5:]].resolved for c in assembly.components})
        issues = [dict(rule="mounting_site", severity="error", target=f"mounting_sites[{row['index']}]",
                       message=", ".join(row["issues"])) for row in mounting["sites"] if row["issues"]]
        mounting["schedule"] = schedule
        for notch in mounting["edge_notches"]:
            if notch["status"] != "clear":
                issues.append(dict(rule="mounting_notch", severity="error",
                                   target=f"{notch['tap']}/{notch['notch']}/{notch['plate']}",
                                   message=("安装缺口未满足指定最小间隙，复核成品边界及安装偏移"
                                            if notch["status"] == "insufficient" else
                                            "安装缺口包络未确认正间隙，复核两侧边界及成品实体"),
                                   **notch))
        if schedule and schedule["issues"]:
            issues.append(dict(rule="mounting_schedule", severity="error", target=assembly.name,
                               message="declared sites differ from the independent schedule"))
        if missing := mounting["discovery"]["unregistered"]:
            issues.append(dict(rule="mounting_candidate", severity="warning", target=assembly.name,
                               message=f"{missing} aligned bore pairs need review"))
        record(assembly, compile_assembly(assembly, resolved, paths), issues, instances=len(resolved.instances),
               nominal_mounting=mounting)
        sheet(assembly_drawing, resolved, assembly.name + ".SLDASM", plan_assembly_drawing)

    if stations:
        check_bom_numbers(numbers, (extra for _, _, a in compiled for extra, _, _ in a.extras))
    errors = sum(row["severity"] == "error" for doc in documents for row in doc["findings"])
    scope = {}
    if delivery_project is not None:
        delivery = planned_delivery(service, delivery_project, delivery_revision, jobs, compiled)
        scope["drawing_delivery"] = delivery
        errors += len(delivery["issues"])
    return dict(status="hold" if errors else "compiled", errors=errors, documents=documents, **scope,
                frame_left_mm=frame, holes_via="cut", native_executed=False, production_release=False)
