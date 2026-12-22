"""Bind independent mounting requirements to a drawing run before any CAD write."""
import hashlib
import json
from pathlib import Path

from ..errors import CHECKS_NOT_PASSED, SPEC_INVALID, CadError
from ..ir.assembly import MountingSite
from ..ir.assembly_resolve import resolve_assembly
from ..ir.resolve import resolve_part
from ..nominal_mounting import compare_schedule, nominal_mounting
from ..site_evidence import site_mismatch


def schedule_report(assembly, required):
    if required is None:
        return None
    if assembly is None:
        raise CadError(SPEC_INVALID, "required_mounting_sites requires an assembly")
    try:
        return compare_schedule([MountingSite.model_validate(s) for s in required], assembly.mounting_sites)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def verify_geometry(service, jobs, assembly, *, notches_only=False):
    """Recompute declared spans from this run's part inputs and registered dependencies."""
    from .service import Model

    # BOM-only entries have no transform and cannot change any joint axis.
    sources = {c.source for c in assembly.components}
    if any(not key.startswith("part:") for key in sources):
        raise CadError(SPEC_INVALID, "scheduled nominal verification requires part sources")
    models = {name: model for name, model in service._models().items() if "part:" + name in sources}
    for job in jobs:
        p = resolve_part(job.part)
        models[p.name] = Model(p.name, "part", job.part, p, Path(p.name + ".SLDPRT"), set(), {}, [])
    placement = assembly.model_copy(update={"bom_extras": []})
    resolved = resolve_assembly(placement, lambda key: service._source_info(key, models))
    return verify_resolved_geometry(assembly, resolved, models, notches_only=notches_only)


def verify_resolved_geometry(assembly, resolved, models, *, notches_only=False):
    if any(not c.source.startswith("part:") for c in assembly.components):
        raise CadError(SPEC_INVALID, "scheduled nominal verification requires part sources")
    report = nominal_mounting(assembly.mounting_sites, resolved,
                              {"part:" + name: m.resolved for name, m in models.items()})
    if (not notches_only or any(site.notch_fit for site in assembly.mounting_sites)) and report["matched"] != report["total"]:
        raise CadError(CHECKS_NOT_PASSED, "mounting schedule does not match resolved geometry",
                       details={"nominal_mounting": report})
    if report["notch_hold"]:
        raise CadError(CHECKS_NOT_PASSED, "mounting notch needs clearance review",
                       details={"nominal_mounting": report})
    return dict(matched=report["matched"], unregistered=report["discovery"]["unregistered"],
                edge_notches=report["edge_notches"])


def project_baseline(session, assembly):
    """Match only this assembly. Other project assemblies can be drawn in separate batches."""
    if assembly is None:
        return None
    for baseline in session.policy.mounting_for(session.project):
        if baseline.assembly.casefold() != assembly.name.casefold():
            continue
        if (baseline.assembly, baseline.part_no) != (assembly.name, assembly.part_no):
            raise CadError(CHECKS_NOT_PASSED, "assembly identity differs from project mounting baseline")
        report = schedule_report(assembly, baseline.required)
        if report["issues"]:
            raise CadError(CHECKS_NOT_PASSED, "assembly differs from project mounting baseline",
                           details={"mounting_schedule": report})
        return baseline
    return None


def baseline_digest(baseline):
    data = baseline.model_dump(mode="json")
    data["required"].sort(key=lambda s: (s["tap"], s["plate"], s["entry_mm"]))
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def verify_configurations(baseline, proof):
    occurrences = proof.get("occurrences") or {}
    actual = {key: value.get("configuration") for key, value in occurrences.items()}
    if actual != baseline.configurations:
        raise CadError(CHECKS_NOT_PASSED, "mounting configurations differ from project baseline",
                       details={"expected": baseline.configurations, "actual": actual})


def verify_baseline_review(baseline, evidence):
    """Require the independent measured coverage produced by prepare_review."""
    row = evidence.get("mounting_coverage", {}).get(baseline.assembly, {})
    n = len(baseline.required)
    if (row.get("passed") is not True or row.get("baseline") != baseline.model_dump(mode="json")
            or any(row.get(key) != n for key in ("total", "declared", "matched", "measured", "measured_matched"))
            or row.get("unexpected_declarations") != [] or len(row.get("sites", [])) != n
            or any(site.get("issues") != [] for site in row["sites"])):
        raise CadError(CHECKS_NOT_PASSED, "missing or failed independent project mounting review",
                       details={"assembly": baseline.assembly, "revision": baseline.revision})
    expected = [s.model_dump(mode="json") for s in baseline.required]
    measured = [site.get("measured") for site in row["sites"]]
    indices = [site.get("declared_indices") for site in row["sites"]]
    if (row.get("assembly") != baseline.assembly
            or [site.get("required") for site in row["sites"]] != expected
            or row.get("requirements_sha256") != hashlib.sha256(json.dumps(expected, sort_keys=True).encode()).hexdigest()
            or any(not isinstance(i, list) or len(i) != 1 or type(i[0]) is not int for i in indices)
            or sorted(i[0] for i in indices) != list(range(n))
            or site_mismatch("mounting", baseline.required, {"sites": measured})):
        raise CadError(CHECKS_NOT_PASSED, "inconsistent measured mounting sites in project review")
    verify_configurations(baseline, row)
    return dict(assembly=baseline.assembly, revision=baseline.revision, source=baseline.source,
                sha256=baseline_digest(baseline), measured_matched=n, configurations=baseline.configurations)
