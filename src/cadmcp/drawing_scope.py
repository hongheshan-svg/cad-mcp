"""Match frozen station scopes to candidate part studies before starting CAD."""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from .ir import DrawingSpec, PartSpec
from .ir.common import spec_digest
from .pneumatic_screen import Source
from .station import StationBrief, StationProposal, plan_station


class PartStudy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    occurrences: list[Source] = Field(min_length=1)
    model: Source
    configuration: Source
    part: PartSpec
    drawings: list[DrawingSpec] = Field(min_length=1)
    trial: bool = Field(False, strict=True)


class StationStudies(BaseModel):
    model_config = ConfigDict(extra="forbid", revalidate_instances="always")
    baseline: StationBrief
    # Captured when the studies were generated, not recomputed from today's baseline.
    brief_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # Current engineering inputs and the digest retained at study generation.
    # Legacy scopes have neither. They do not establish a proposal match.
    proposal: StationProposal | None = None
    proposal_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    studies: list[PartStudy]


def _manifest(scopes: list[StationStudies], source: str) -> dict:
    if not isinstance(source, str) or not source.strip():
        raise ValueError("expected an independent drawing baseline source")
    rows = []
    for scope in scopes:
        brief = scope.baseline
        studies = []
        for item in scope.studies:
            studies.append(dict(occurrences=sorted(item.occurrences), model=item.model,
                                configuration=item.configuration, trial=item.trial, part_no=item.part.part_no,
                                part_sha256=spec_digest(item.part.model_dump(mode="json")),
                                # The first drawing is the main sheet. Preserve sheet order.
                                drawing_sha256=[spec_digest(d.planning_payload()) for d in item.drawings]))
        row = dict(station=brief.station, revision=brief.revision, configuration=brief.configuration,
                   brief_sha256=scope.brief_sha256, studies=sorted(studies, key=lambda s: s["occurrences"]))
        if scope.proposal is not None:
            row["proposal_sha256"] = scope.proposal_sha256
        rows.append(row)
    rows.sort(key=lambda r: (r["station"], r["revision"], r["configuration"]))
    version = 2 if scopes[0].proposal is not None else 1
    return dict(version=version, project=scopes[0].baseline.project, source=source.strip(), stations=rows)


def freeze_drawing_studies(stations: list[StationStudies], *, source: str) -> dict:
    """Snapshot a separately reviewed reference for storage outside the candidate jobs.

    This records content only. The caller controls custody and revision of the
    reference. A snapshot cannot authorize manufacturing or promote trial parts.
    """
    scopes = _scopes(stations)
    result = _compile(scopes)
    if any(row["reason"] == "missing_study" for row in result["pending"]):
        raise ValueError("cannot freeze a drawing baseline with missing studies")
    return _manifest(scopes, source)


def _scopes(stations: list[StationStudies]) -> list[StationStudies]:
    if not stations:
        raise ValueError("expected station baselines")
    scopes = [StationStudies.model_validate(raw) for raw in stations]
    for scope in scopes:
        if (scope.proposal is None) != (scope.proposal_sha256 is None):
            raise ValueError(f"{scope.baseline.station}: provide proposal and proposal_sha256 together")
    if len({scope.proposal is None for scope in scopes}) > 1:
        raise ValueError("cannot mix legacy and proposal-bound station studies")
    return scopes


def compile_drawing_studies(stations: list[StationStudies], *, baseline: dict | None = None) -> dict:
    """Compile review jobs, optionally pinned to a separately supplied trusted manifest.

    The station payload cannot supply the trusted baseline. Missing references
    leave the comparison unverified. A mismatch stops scheduling before CAD.
    """
    scopes = _scopes(stations)
    result = _compile(scopes)
    check = dict(status="unverified", reason="independent_baseline_missing")
    if baseline is not None:
        if not isinstance(baseline, dict):
            raise ValueError("expected a separate drawing baseline manifest")
        candidate = _manifest(scopes, baseline.get("source"))
        if spec_digest(candidate) != spec_digest(baseline):
            if baseline.get("version") == 2 and isinstance(baseline.get("stations"), list):
                # Both manifests are ordered by station, revision and configuration.
                for row, old in zip(candidate["stations"], baseline["stations"]):
                    if (isinstance(old, dict)
                            and all(old.get(k) == row[k] for k in ("station", "revision", "configuration"))
                            and old.get("proposal_sha256") != row.get("proposal_sha256")):
                        raise ValueError(f"drawing baseline mismatch: {row['station']} proposal changed or missing")
            raise ValueError("drawing baseline mismatch: check stations, briefs, proposals, trials, parts and sheets")
        check = dict(status="matched", source=candidate["source"], sha256=spec_digest(candidate))
    result["baseline_check"] = check
    return result


def _compile(scopes: list[StationStudies]) -> dict:
    """Emit one main job per distinct part and keep supplements and omissions visible."""
    project = scopes[0].baseline.project
    reserved = {}
    for scope in scopes:
        for component in scope.baseline.components:
            if component.role not in ("part", "assembly") or not component.part_no:
                continue
            number = component.part_no.casefold()
            identity = component.model, component.role
            if reserved.setdefault(number, identity) != identity:
                raise ValueError(f"conflicting baseline identities for {number}")
    seen, numbers, names = set(), {}, set()
    jobs, supplements, pending, reports = [], [], [], []
    for scope in scopes:
        brief = scope.baseline
        key = (brief.station, brief.revision, brief.configuration)
        if project != brief.project or key in seen:
            raise ValueError("mixed projects or duplicate station scope")
        seen.add(key)
        report = plan_station(brief, scope.proposal if scope.proposal is not None else {})
        if scope.brief_sha256 != report["brief_sha256"]:
            raise ValueError(f"{brief.station}: stale study scope")
        if scope.proposal is not None and scope.proposal_sha256 != report["proposal_sha256"]:
            raise ValueError(f"{brief.station}: stale study proposal")
        tasks = report["drawing_tasks"]
        if not tasks or not brief.actions:
            raise ValueError("expected station actions and drawing tasks")
        expected = {tuple(sorted(t["occurrences"])): t for t in tasks if t["role"] == "part"}
        context = dict(station=brief.station, revision=brief.revision, configuration=brief.configuration,
                       brief_sha256=scope.brief_sha256)
        links = []
        for study in scope.studies:
            task = expected.pop(tuple(sorted(study.occurrences)), None)
            if not task or (study.model, study.configuration) != (task["model"], task["configuration"]):
                raise ValueError(f"{brief.station}: unexpected, duplicate or incomplete study binding")
            part = study.part
            number = part.part_no.strip()
            if not number or not task["part_no"] or part.category in ("purchased", "standard"):
                raise ValueError("expected a numbered manufactured part")
            if study.trial:
                if number.casefold() in reserved:
                    raise ValueError("trial must have a separate number")
                pending.append(dict(**context, task=task, reason="trial_only"))
            elif part.part_no != task["part_no"]:
                raise ValueError(f"wrong part number for {study.model}")
            if any(d.model != part.name for d in study.drawings):
                raise ValueError(f"wrong drawing reference for {number}")
            identity = (study.model, study.configuration, task["part_no"], study.trial,
                        part, [d.planning_payload() for d in study.drawings])
            prior = numbers.get(number.casefold())
            if prior is not None:
                index, previous = prior
                if previous != identity:
                    raise ValueError(f"conflicting studies for {number}")
            else:
                for name in [part.name, *(d.name or f"{d.model}_DRW" for d in study.drawings)]:
                    if not name.strip() or name.strip().casefold() in names:
                        raise ValueError(f"invalid or duplicate document name {name}")
                    names.add(name.strip().casefold())
                index = len(jobs)
                numbers[number.casefold()] = index, identity
                main, *extra = study.drawings
                jobs.append(dict(part=part.model_dump(mode="json"), drawing=main.planning_payload()))
                supplements.extend(d.planning_payload() for d in extra)
            links.append(dict(task=task, job_index=index, trial=study.trial))
        for task in tasks:
            if task["role"] == "assembly" or tuple(sorted(task["occurrences"])) in expected:
                reason = "assembly_pending" if task["role"] == "assembly" else "missing_study"
                pending.append(dict(**context, task=task, reason=reason))
        review = dict(status="unverified", reason="proposal_missing")
        if scope.proposal is not None:
            review = dict(status=report["status"], proposal_sha256=report["proposal_sha256"],
                          issues=report["issues"])
        reports.append(dict(**context, links=links, unresolved=brief.unresolved, proposal_review=review))
    return dict(project=project, status="hold", production_release=False, stations=reports,
                jobs=jobs, supplemental_drawings=supplements, pending=pending)
