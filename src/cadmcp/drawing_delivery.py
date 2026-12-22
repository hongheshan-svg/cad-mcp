"""Compare an owner-supplied delivery schedule to the entire registered assembly graph."""
from __future__ import annotations

from graphlib import TopologicalSorter
from typing import Annotated, Literal

from pydantic import Field, ValidationError, model_validator

from .ir.common import Label, Strict, spec_digest
from .mounting_policy import project_key

Digest = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]


class DeliveryModel(Strict):
    part_no: Label
    role: Literal["make", "assembly", "buy", "reference"]
    basis: Label
    drawings: tuple[Label, ...] = ()
    instances: dict[Label, Label] = Field(default_factory=dict)
    configuration: Label | None = None
    sha256: Digest | None = None
    spec_sha256: Digest | None = None
    title: Label | None = None


class StationPaths(Strict):
    """Independent station placement and relative paths, indexed by brief occurrence."""

    station: Label
    revision: Label
    configuration: Label
    root: Label
    station_path: tuple[Label, ...] = ()
    occurrences: dict[Label, tuple[Label, ...]] = Field(min_length=1)


class DeliveryBaseline(Strict):
    project: Label
    revision: Label
    basis: Label
    study_sha256: Digest | None = None
    station_paths: list[StationPaths] | None = Field(default=None, min_length=1)
    models: dict[Label, DeliveryModel] = Field(min_length=1)

    @model_validator(mode="after")
    def check_graph(self):
        if self.project.endswith(".") or not project_key(self.project):
            raise ValueError("invalid delivery project")
        drawings = set()
        graph = {}
        for key, model in self.models.items():
            kind, _, name = key.partition(":")
            if not name.strip() or kind not in {"asm", "part", "file", "lib"}:
                raise ValueError(f"invalid delivery source {key}")
            if (kind == "asm") != (model.role == "assembly") or bool(model.instances) != (kind == "asm"):
                raise ValueError(f"provide exact instances for each registered assembly: {key}")
            if kind == "file" and not (model.configuration and model.sha256 and model.title):
                raise ValueError(f"pin the file configuration, title and sha256 for {key}")
            if kind != "file" and (model.configuration or model.sha256):
                raise ValueError(f"file configuration and sha256 only apply to file: sources: {key}")
            if model.spec_sha256 and kind not in ("part", "asm"):
                raise ValueError(f"spec_sha256 requires a registered model: {key}")
            if kind == "lib" and model.role != "buy":
                raise ValueError("library items require a purchase basis")
            if bool(model.drawings) != (model.role in ("make", "assembly")):
                raise ValueError(f"declare drawings for manufactured parts and assemblies only: {key}")
            for drawing in model.drawings:
                if drawing.casefold() in drawings:
                    raise ValueError(f"duplicate drawing name {drawing}")
                drawings.add(drawing.casefold())
            graph[key] = set(model.instances.values())
            if not graph[key] <= self.models.keys():
                raise ValueError(f"unknown delivery source in {key}")
        list(TopologicalSorter(graph).static_order())
        if self.station_paths is not None and not self.study_sha256:
            raise ValueError("station_paths requires a pinned station study manifest")
        return self


def parse_delivery_baselines(rows):
    if not isinstance(rows, list):
        raise ValueError("drawing_delivery_baselines must be a list")
    result = {}
    for row in rows:
        baseline = DeliveryBaseline.model_validate(row)
        key = project_key(baseline.project)
        if key in result:
            raise ValueError("duplicate project in drawing_delivery_baselines")
        result[key] = baseline
    return result


class _Study(Strict):
    occurrences: list[Label] = Field(min_length=1)
    model: Label
    configuration: Label
    trial: bool
    part_no: Label
    part_sha256: Digest
    drawing_sha256: list[Digest] = Field(min_length=1)


class _Station(Strict):
    station: Label
    revision: Label
    configuration: Label
    brief_sha256: Digest
    proposal_sha256: Digest
    studies: list[_Study]


class _Manifest(Strict):
    version: Literal[2]
    source: Label
    project: Label
    stations: list[_Station] = Field(min_length=1)


def _station_paths(baseline, frozen, issues):
    """Follow named edges only. Repeated subassemblies have distinct full paths."""
    def identity(row):
        return row.station, row.revision, row.configuration

    def follow(source, path):
        for instance in path:
            if source not in baseline.models:
                return None
            source = baseline.models[source].instances.get(instance)
        return source

    roots = set(baseline.models) - {ref for m in baseline.models.values() for ref in m.instances.values()}
    paths = {identity(p): p for p in baseline.station_paths}
    wanted = {identity(s) for s in frozen.stations}
    if len(paths) != len(baseline.station_paths) or len(wanted) != len(frozen.stations) or paths.keys() != wanted:
        issues.append(dict(reason="station_path_scope_mismatch"))
        return
    used = set()
    for station in frozen.stations:
        placement = paths[identity(station)]
        owner = follow(placement.root, placement.station_path)
        if placement.root not in roots or owner not in baseline.models or baseline.models[owner].role != "assembly":
            issues.append(dict(reason="station_assembly_missing", station=station.station))
            continue
        occurrences = [o for study in station.studies for o in study.occurrences]
        if len(set(occurrences)) != len(occurrences) or set(occurrences) != placement.occurrences.keys():
            issues.append(dict(reason="station_occurrence_scope_mismatch", station=station.station))
            continue
        for study in station.studies:
            for name in study.occurrences:
                relative = placement.occurrences[name]
                path = (placement.root, *placement.station_path, *relative)
                part = follow(owner, relative)
                if (path in used or not part or not part.startswith("part:")
                        or baseline.models[part].role != "make" or baseline.models[part].part_no != study.part_no):
                    issues.append(dict(reason="station_occurrence_mismatch", station=station.station,
                                       occurrence=name, path=list(path), expected_part_no=study.part_no, actual=part))
                used.add(path)


def _study_bindings(baseline, manifest, issues):
    """Join the independently frozen v2 studies to registered manufactured parts.

    A station's model identifier may differ from a rebuilt part's document name.
    Resolve its drawing number exactly once, then verify content including names.
    """
    if manifest is None:
        issues.append(dict(reason="study_baseline_missing"))
        return {}
    try:
        frozen = _Manifest.model_validate(manifest, strict=True)
        actual = spec_digest(manifest)
    except (ValidationError, TypeError, ValueError):
        issues.append(dict(reason="invalid_study_baseline"))
        return {}
    if actual != baseline.study_sha256 or frozen.project != baseline.project:
        issues.append(dict(reason="study_baseline_mismatch", expected=baseline.study_sha256, actual=actual))
        return {}
    if baseline.station_paths is not None:
        _station_paths(baseline, frozen, issues)
    parts = {}
    for key, model in baseline.models.items():
        if key.startswith("part:") and model.role == "make":
            parts.setdefault(model.part_no.casefold(), []).append(key)
    bindings = {}
    for station in frozen.stations:
        for study in station.studies:
            keys = parts.get(study.part_no.casefold(), [])
            if len(keys) != 1 or baseline.models[keys[0]].part_no != study.part_no:
                issues.append(dict(reason="study_part_unresolved", station=station.station, part_no=study.part_no))
                continue
            key, = keys
            prior = bindings.setdefault(key, study)
            # Reused parts may have different occurrence paths in each station.
            if prior.model_dump(exclude={"occurrences"}) != study.model_dump(exclude={"occurrences"}):
                issues.append(dict(reason="conflicting_studies", station=station.station, source=key))
    if not bindings and not issues:
        issues.append(dict(reason="empty_study_baseline"))
    return bindings


def check_delivery(inventory: dict, baseline: DeliveryBaseline | None, revision: str | None = None,
                   *, study_baseline: dict | None = None) -> dict:
    """Each assembly owns a full set of direct edges, including repeated occurrences.

    The independently supplied graph includes children as separate nodes. Comparing
    *all* direct edges preserves paths through reused subassemblies without expanding
    a repeated subtree at each use. No result here asserts native or PDF quality.
    """
    issues, rows, pending = [], [], []
    expected = baseline.models if baseline else {}
    bound = baseline and baseline.study_sha256
    studies = _study_bindings(baseline, study_baseline, issues) if bound else {}
    if not baseline:
        issues.append(dict(reason="independent_baseline_missing"))
    elif revision is not None and revision != baseline.revision:
        issues.append(dict(reason="wrong_revision", expected=baseline.revision, actual=revision))
    for key in sorted(inventory.keys() | expected.keys()):
        required = expected.get(key)
        observed = inventory.get(key)
        errors = []
        if observed is None:
            errors.append(dict(reason="missing_model"))
        elif required is None:
            if baseline or key.startswith("file:"):
                errors.append(dict(reason="unexpected_model" if baseline else "unclassified_file"))
        else:
            for field in ("part_no", "configuration", "title", "spec_sha256"):
                target = getattr(required, field)
                if target is not None and target != observed.get(field):
                    errors.append(dict(reason=field + "_mismatch", expected=target, actual=observed.get(field)))
            if required.sha256 and required.sha256 not in observed.get("verified_hashes", ()):
                errors.append(dict(reason="source_changed", expected=required.sha256, actual=observed.get("sha256")))
            if observed.get("role") and observed["role"] != required.role:
                errors.append(dict(reason="role_mismatch", expected=required.role, actual=observed["role"]))
            found = observed.get("instances", {})
            for instance in sorted(found.keys() | required.instances.keys()):
                want, seen = required.instances.get(instance), found.get(instance)
                if want != seen:
                    errors.append(dict(reason="instance_mismatch", instance=instance, expected=want, actual=seen))
            actual = set(observed.get("drawings", ()))
            for drawing in sorted(set(required.drawings) - actual):
                errors.append(dict(reason="missing_drawing", drawing=drawing))
            for drawing in sorted(actual - set(required.drawings)):
                errors.append(dict(reason="unexpected_drawing", drawing=drawing))
            if study := studies.get(key):
                if observed.get("spec_sha256") != study.part_sha256:
                    errors.append(dict(reason="study_part_mismatch", expected=study.part_sha256,
                                       actual=observed.get("spec_sha256")))
                if len(required.drawings) != len(study.drawing_sha256):
                    errors.append(dict(reason="study_sheet_count_mismatch", expected=len(study.drawing_sha256),
                                       actual=len(required.drawings)))
                # The owner declares main sheet first, then supplements in study order.
                for drawing, digest in zip(required.drawings, study.drawing_sha256):
                    seen = observed.get("drawing_spec_sha256", {}).get(drawing)
                    if digest != seen:
                        errors.append(dict(reason="study_drawing_mismatch", drawing=drawing,
                                           expected=digest, actual=seen))
        if observed:
            errors.extend(dict(reason=reason) for reason in observed.get("problems", ()))
        issues.extend(dict(source=key, **error) for error in errors)
        rows.append(dict(source=key, required=required.model_dump(mode="json") if required else None,
                         observed=observed, matched=bool(required and not errors)))
        # A purchased item's title conflict blocks delivery separately from
        # manufacturing drawings. A substituted file loses its exemption.
        made = (required and required.role == "make") or (observed and observed.get("role") == "make")
        unknown_file = key.startswith("file:") and any(
            e["reason"] not in {"title_mismatch", "part_no_mismatch"} for e in errors)
        if errors and (made or unknown_file):
            pending.append(key)
    return dict(passed=not issues, production_release=False,
                station_paths_required=bool(baseline and baseline.station_paths is not None),
                basis=baseline.basis if baseline else None, pending_part_sources=pending,
                **(dict(study_sha256=bound, study_parts=sorted(studies),
                        trial_parts=sorted(k for k, s in studies.items() if s.trial)) if bound else {}),
                revision=baseline.revision if baseline else None, models=rows, issues=issues)
