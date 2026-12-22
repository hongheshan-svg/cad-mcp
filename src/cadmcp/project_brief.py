"""Bind linear requirements to trial part drawings and an optional flat assembly."""
from __future__ import annotations

import math
from collections import Counter
from typing import Annotated

from pydantic import Field, StringConstraints, field_validator

from .drawing_scope import spec_digest
from .expr import evaluate, names_in, resolve_parameters
from .ir import AssemblySpec, DrawingSpec, PartSpec
from .ir.assembly_resolve import SourceInfo, resolve_assembly
from .ir.common import Strict
from .ir.resolve import resolve_part
from .parameter_links import expand_updates
from .rules import check_part

Text = Annotated[str, StringConstraints(min_length=1, pattern=r"^\S(?:.*\S)?$")]
Number = Annotated[float, Field(strict=True, allow_inf_nan=False)]
# The offline resolver materializes a transform and a bounding box per instance.
_MAX_PREVIEW_INSTANCES = 100_000


class DimensionInput(Strict):
    value_mm: Number
    source: Text


class PartDemand(Strict):
    function: Text
    part_no: Text
    basis: Text
    # For each driving dimension in mm, a weighted sum of named input lengths.
    drivers_mm: dict[Text, dict[Text, Number]] = Field(min_length=1)
    checks: list[Text] = Field(min_length=1)


class AssemblyDemand(PartDemand):
    model: Text
    quantities: dict[Text, Annotated[int, Field(strict=True, gt=0)]] = Field(min_length=1)


class AssemblyTemplate(Strict):
    assembly: AssemblySpec
    drawing: DrawingSpec

    @field_validator("assembly", mode="before")
    @classmethod
    def _no_boolean_counts(cls, raw):
        # Num accepts floats. Reject JSON booleans before they can become 0 or 1.
        if isinstance(raw, dict):
            params = raw.get("parameters")
            if isinstance(params, dict) and any(isinstance(v, bool) for v in params.values()):
                raise ValueError("expected numeric assembly parameters or expressions")
            components = raw.get("components")
            if isinstance(components, (list, tuple)):
                for component in components:
                    array = component.get("array") if isinstance(component, dict) else None
                    if isinstance(array, dict) and isinstance(array.get("count"), bool):
                        raise ValueError("expected an integer array count or expression")
        return raw


class ProjectBrief(Strict):
    project: Text
    revision: Text
    inputs: dict[Text, DimensionInput] = Field(min_length=1)
    parts: dict[Text, PartDemand] = Field(min_length=1)
    assembly: AssemblyDemand | None = None


def _drive(part, demand, inputs):
    params = part.parameters.copy()
    used = set()
    for key, weights in demand.drivers_mm.items():
        if key not in params or isinstance(params[key], str):
            raise ValueError(f"{part.name}.{key}: expected an existing numeric driver")
        if not weights or not all(weights.values()):
            raise ValueError(f"{part.name}.{key}: expected nonzero coefficients")
        if unknown := weights.keys() - inputs.keys():
            raise ValueError(f"{part.name}.{key}: missing inputs {sorted(unknown)}")
        value = math.fsum(inputs[k].value_mm * weight for k, weight in weights.items())
        if not math.isfinite(value):
            raise ValueError(f"{part.name}.{key}: nonfinite dimension")
        params[key] = value
        used.update(weights)
    return part.model_copy(update={"parameters": params}), used


def _check_placements(spec, demand, parts, parameters):
    """Check units and quantities before the general resolver rounds and expands arrays."""
    params = resolve_parameters(spec.parameters)
    if not all(isinstance(v, (float, int)) and math.isfinite(v) for v in params.values()):
        raise ValueError(f"{spec.name}: nonfinite parameter")
    expand_updates(parameters, {}, spec.parameter_links)
    linked = {(link.target.model, link.target.parameter): link.inputs.values()
              for link in spec.parameter_links}
    drivers = {(model, key) for model, part in parts.items() for key in part.drivers_mm}
    drivers.update((spec.name, key) for key in demand.drivers_mm)

    def reads(values):
        # Follow local formulas and validated cross-model links, including aliases.
        pending = [(spec.name, k) for v in values if isinstance(v, str) for k in names_in(v)]
        seen = set()
        while pending:
            ref = pending.pop()
            if ref in seen:
                continue
            seen.add(ref)
            model, key = ref
            if isinstance(raw := parameters[model].get(key), str):
                pending.extend((model, k) for k in names_in(raw))
            pending.extend((r.model, r.parameter) for r in linked.get(ref, ()))
        return seen & drivers

    lengths, quantities = set(), Counter()
    if spec.bom_extras:
        raise ValueError(f"{spec.name}: BOM extras outside project parts")
    for c in spec.components:
        if not c.source.startswith("part:") or c.source[5:] not in parts:
            raise ValueError(f"{c.id}: expected a project part, got {c.source!r}")
        count = 1
        if c.array:
            if reads([c.array.count]):
                raise ValueError(f"{c.id}: length cannot drive array count")
            count = evaluate(c.array.count, params)
            if not isinstance(count, float) or not count.is_integer() or count <= 0:
                raise ValueError(f"{c.id}: expected a positive integer array count")
            if count > 1:
                lengths.update(reads(c.array.step))
        quantities[c.source[5:]] += int(count)
        if c.place:
            if reads(c.place.rotate):
                raise ValueError(f"{c.id}: length cannot drive rotation")
            lengths.update(reads(c.place.offset))
    if quantities != demand.quantities or quantities.keys() != parts.keys():
        raise ValueError(f"{spec.name}: quantities must cover all parts and match {dict(quantities)}")
    if sum(quantities.values()) > _MAX_PREVIEW_INSTANCES:
        raise ValueError(f"{spec.name}: offline preview memory guard exceeds {_MAX_PREVIEW_INSTANCES} "
                         "total instances, split the preview into smaller assemblies")
    if unused := {k for k in demand.drivers_mm if (spec.name, k) not in lengths}:
        raise ValueError(f"{spec.name}: unresolved drivers {sorted(unused)}")


def _compile_assembly(brief, template, sources, parameters, trace):
    demand = brief.assembly
    spec, sheet = template.assembly, template.drawing
    if spec.name != demand.model or spec.part_no != demand.part_no:
        raise ValueError(f"{spec.name}: mismatched assembly model or part number")
    driven, keys = _drive(spec, demand, brief.inputs)
    # Revalidate parameter-dependent site declarations after applying the brief.
    driven = AssemblySpec.model_validate(driven.model_dump())
    parameters[spec.name] = driven.parameters
    _check_placements(driven, demand, brief.parts, parameters)
    resolved = resolve_assembly(driven, sources.__getitem__)
    ids = [i.id.casefold() for i in resolved.instances]
    if len(ids) != len(set(ids)) or any(not key.strip() for key in ids):
        raise ValueError(f"{spec.name}: empty or duplicate expanded instance id")
    if not all(math.isfinite(v) for i in resolved.instances for row in i.transform for v in row):
        raise ValueError(f"{spec.name}: nonfinite placement")
    size = list(resolved.bbox.size)
    if not all(math.isfinite(v) for v in size):
        raise ValueError(f"{spec.name}: nonfinite size")
    job = dict(assembly=driven.model_dump(mode="json"), assembly_drawing=sheet.model_dump(mode="json"))
    basis = dict(project=brief.project, revision=brief.revision,
                 inputs={k: brief.inputs[k].model_dump(mode="json") for k in sorted(keys)},
                 demand=demand.model_dump(mode="json"), job_sha256=spec_digest(job),
                 upstream_basis_sha256={name: record["basis_sha256"] for name, record in trace.items()})
    job["assembly_review"] = dict(**basis, basis_sha256=spec_digest(basis), bom=resolved.bom(),
                                  size_mm=size, instances=len(ids),
                                  changed_parameters=[k for k in demand.drivers_mm
                                                      if spec.parameters[k] != driven.parameters[k]])
    return job, keys


def compile_brief(brief: ProjectBrief, templates: list[tuple[PartSpec, DrawingSpec]],
                  assembly_template: AssemblyTemplate | None = None) -> dict:
    """Compile all or none. Keep the per-model basis independent of unrelated inputs."""
    brief = ProjectBrief.model_validate(brief.model_dump())
    if (brief.assembly is None) != (assembly_template is None):
        raise ValueError("supply both an assembly demand and an assembly template")
    models = {}
    filenames, numbers = set(), set()

    def register(part, sheet):
        if sheet.model != part.name:
            raise ValueError(f"{part.name}: drawing references a different model")
        if sheet.title_block.get("Project", brief.project) != brief.project:
            raise ValueError(f"{part.name}: different drawing project")
        for name in (part.name, sheet.name or part.name + "_DRW"):
            if name.casefold() in filenames:
                raise ValueError(f"duplicate document {name}")
            filenames.add(name.casefold())
        if part.part_no.casefold() in numbers:
            raise ValueError(f"duplicate part number {part.part_no}")
        numbers.add(part.part_no.casefold())

    if assembly_template is not None:
        assembly_template = AssemblyTemplate.model_validate(assembly_template.model_dump())
        register(assembly_template.assembly, assembly_template.drawing)
    for part, sheet in templates:
        register(part, sheet)
        models[part.name] = (part, sheet)
    if mismatch := brief.parts.keys() ^ models.keys():
        raise ValueError(f"missing or unexpected templates {sorted(mismatch)}")
    used, jobs, trace = set(), [], {}
    sources, parameters = {}, {}
    for name, demand in brief.parts.items():
        part, sheet = models[name]
        if part.part_no != demand.part_no:
            raise ValueError(f"{name}: mismatched part number")
        driven, keys = _drive(part, demand, brief.inputs)
        used.update(keys)
        reads = set()
        p = resolve_part(driven, parameter_reads=reads)
        findings = check_part(p)
        if unused := demand.drivers_mm.keys() - reads:
            raise ValueError(f"{name}: unresolved drivers {sorted(unused)}")
        if errors := [f for f in findings if f["severity"] == "error"]:
            raise ValueError(f"{name}: part checks failed {errors}")
        if assembly_template is not None:
            source = "part:" + name
            sources[source] = SourceInfo(source, "part", p.part_no, p.title, p.material, p.mass_kg,
                                         p.bbox, p.references, properties={"surface_treatment": p.surface_treatment or ""})
            parameters[name] = driven.parameters
        job = dict(part=driven.model_dump(mode="json"), drawing=sheet.model_dump(mode="json"))
        inputs = {key: brief.inputs[key].model_dump(mode="json") for key in sorted(keys)}
        basis = dict(project=brief.project, revision=brief.revision, inputs=inputs,
                     demand=demand.model_dump(mode="json"), job_sha256=spec_digest(job))
        trace[name] = dict(**basis, basis_sha256=spec_digest(basis), findings=findings,
                           changed_parameters=[k for k in demand.drivers_mm
                                               if part.parameters[k] != driven.parameters[k]])
        jobs.append(job)
    assembly = {}
    if assembly_template is not None:
        assembly, keys = _compile_assembly(brief, assembly_template, sources, parameters, trace)
        used.update(keys)
    if unused := brief.inputs.keys() - used:
        raise ValueError(f"unassigned inputs {sorted(unused)}")
    return dict(status="hold", production_release=False, jobs=jobs, trace=trace,
                brief_sha256=spec_digest(brief.model_dump(mode="json", exclude_none=True)), **assembly)
