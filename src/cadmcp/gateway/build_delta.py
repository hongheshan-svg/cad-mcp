"""Document-level audit of a checked build. Hashes inputs without invoking CAD."""
import math
from pathlib import Path

from ..changeset import _sha256
from ..drawing_scope import spec_digest
from ..errors import CadError


METRICS = (("volume_mm3", "volume_tol_mm3"), ("mass_kg", "mass_tol_kg"), ("bbox_mm", "bbox_tol_mm"))


def _workspace_components(model, work, hashes, consumed):
    """file: parts, including saved subassembly members, aren't registered models."""
    sources = {}
    if model.kind != "assembly":
        return sources
    for instance in model.resolved.instances:
        item = instance.source
        if not item.source.startswith("file:") or item.source in sources:
            continue
        ref = Path(item.source.removeprefix("file:"))
        if ref.anchor:
            raise ValueError("expected a relative workspace component")
        paths = {work / ref, *map(Path, item.native_reference_sha256)}
        paths.update(Path(row["file"]) for row in item.native_members if not row["suppressed"])
        files = {}
        for path in sorted(paths):
            if not path.is_relative_to(work) or path.resolve() != path or not path.is_file():
                raise ValueError("missing or redirected workspace component")
            if path not in hashes:
                hashes[path] = _sha256(path)
                consumed.append((model.name, path, hashes[path]))
            files[path.relative_to(work).as_posix()] = hashes[path]
        sources[item.source] = dict(configuration=item.native_configuration, files=files)
    return sources


def library_digest(adapter, policy, code):
    """Bind the configured native source, including the template for a parameterized copy."""
    source = adapter.library_path(code)
    if source is None:
        # Some adapters supply native parts without exposing their location.
        # Distinguish that case from an explicit request for a placeholder.
        return None if adapter.has_library_item(code) else "placeholder"
    source = source.resolve(strict=True)
    try:
        policy.check_read(source)
    except CadError as exc:
        raise CadError(exc.code, f"cannot read configured library input {code}", hint=exc.hint) from exc
    return spec_digest(dict(path=str(source), sha256=_sha256(source)))


def build_identity(plan, request, models, work, adapter, policy):
    """Bind all planned steps, including those skipped after an early failure."""
    specs, checks, inputs, first_use, files = [], [], {}, {}, {}
    library, library_use = {}, {}
    for (spec, _, row), step in zip(plan, request.steps, strict=True):
        payload = spec.planning_payload() if spec.kind == "drawing" else spec.model_dump(mode="json")
        if spec.kind == "assembly":
            for component in spec.components:
                kind, _, ref = component.source.partition(":")
                code = ref.partition("?")[0]
                # Explicit trials import their own verified screw instead.
                if kind == "lib" and ref not in step.socket_trials and code not in library:
                    library[code] = library_digest(adapter, policy, code)
                    library_use.setdefault(row["step"], {})[code] = library[code]
        if step.workspace_steps:
            payload["workspace_steps"] = {key: ref.sha256 for key, ref in step.workspace_steps.items()}
        if step.socket_trials:
            payload["socket_trials"] = step.socket_trials
            if step.socket_sources:
                payload["socket_sources"] = {code: ref.sha256 for code, ref in step.socket_sources.items()}
        specs.append(payload)
        check = {}
        if step.require_no_penetration:
            check["require_no_penetration"] = True
        if step.expect:
            expected = step.expect.model_dump(mode="json", exclude_none=True)
            for key, tol in METRICS:
                if key not in expected:
                    expected.pop(tol)
            check["expect"] = expected
        if step.step_change:
            check["step_change_sha256"] = spec_digest(step.step_change.model_dump(mode="json"))
        checks.append(check)
        pending = list(row["depends_on"])
        while pending:
            name = pending.pop()
            if name in models and name not in inputs:
                model = models[name]
                if model.file.is_symlink():
                    raise ValueError("linked checked-build input")
                digest = _sha256(model.file)
                # Keep the original digest for publication, attributed to the
                # first step that consumes this model (possibly via an assembly).
                consumed = first_use.setdefault(row["step"], [])
                consumed.append((name, model.file, digest))
                # Native files may omit design intent, such as hole locations
                # or drawing-only tolerances. Bind both sources of information.
                inputs[name] = dict(native_sha256=digest, spec_sha256=spec_digest(model.spec.model_dump(mode="json")),
                                    workspace=_workspace_components(model, work, files, consumed))
                pending.extend(model.deps)
    design = dict(specs=specs, inputs=inputs)
    if bindings := {key: digest for key, digest in library.items() if digest is not None}:
        design["library"] = bindings
    return dict(design_sha256=spec_digest(design), checks=checks,
                input_digests=first_use, library_digests=library_use)


def _finite(v):
    try:
        return type(v) in (int, float) and math.isfinite(v)
    except OverflowError:
        return False


def metric(data, key):
    """Reject invalid numeric evidence before it reaches expectations or JSON logs."""
    value = data.get(key)
    if key == "bbox_mm":
        if (isinstance(value, (list, tuple)) and len(value) == 3
                and all(_finite(v) and v > 0 for v in value)):
            return list(value)
        return None
    if key == "mass_kg" and data.get("override_mass", False) is not False:
        return None
    return value if _finite(value) and value > 0 else None


def readback(data):
    result = {key: metric(data, key) for key, _ in METRICS if key in data}
    if isinstance(data.get("source"), str):
        result["source"] = data["source"]
    if "override_mass" in data:
        result["override_mass"] = data["override_mass"]
    bounds = data.get("bbox_bounds_mm")
    if (isinstance(bounds, (tuple, list)) and len(bounds) == 6 and all(map(_finite, bounds))
            and all(bounds[i] < bounds[i+1] for i in (0, 2, 4))):
        result["bbox_bounds_mm"] = list(bounds)
    return result


def _measurements(row):
    if row["kind"] == "drawing":
        pages = row.get("pdf_pages")
        if not pages:
            return dict(unverified=["pdf_pages"])
        snapshot = dict(pdf_pages=pages)
        if proof := row.get("snapshot_bom"):
            snapshot["bom"] = {k: proof[k] for k in ("row_count", "instance_count", "balloon_count", "print")}
        return dict(build_snapshot=snapshot)

    data = row.get("readback", {})
    cad, estimate, delta = {}, {}, {}
    for key, _ in METRICS:
        planned = metric(row["estimate"], key)
        if planned is not None:
            estimate[key] = planned
        value = metric(data, key)
        if value is None or data.get("source") != "cad":
            continue
        cad[key] = value
        if planned is not None:
            delta[key] = ([a-b for a, b in zip(value, planned, strict=True)]
                          if key == "bbox_mm" else value-planned)
    if data.get("source") == "cad" and "bbox_bounds_mm" in data:
        cad["bbox_bounds_mm"] = data["bbox_bounds_mm"]
    missing = [key for key, _ in METRICS if key not in cad]
    return {k: v for k, v in dict(cad=cad, estimate=estimate, delta_from_estimate=delta,
                                  unverified=missing).items() if v}


def build_report(plan, artifacts, failed, *, change_id, checkpoint, outcome, rehearse, identity):
    """Dependencies are topologically ordered by preflight. Impact is local to this batch."""
    steps = []
    blocked = set()
    for (_, _, row), check_input in zip(plan, identity["checks"], strict=True):
        name = row["name"]
        if row is failed:
            status = "failed"
            blocked.add(name)
        elif name in artifacts:
            status = "completed"
        elif blocked.intersection(row["depends_on"]):
            status = "blocked"
        else:
            status = "not_run"
        item = dict(step=row["step"], name=name, kind=row["kind"], status=status,
                    depends_on=row["depends_on"], **check_input)
        if blocked.intersection(row["depends_on"]):
            item["affected_by"] = failed["step"]
            blocked.add(name)
        if status in ("completed", "failed"):
            item.update(_measurements(row))
            if name in artifacts:
                item["sha256"] = artifacts[name]["sha256"]
            for key in ("regen", "warning_rules", "socket_trials"):
                if row.get(key):
                    item[key] = row[key]
            if check := row.get("expectation"):
                item.update(mismatch=check["mismatch"], delta_from_expected=check["delta"])
            elif row["expectation_pending"]:
                item["expectation_pending"] = True
            if change := row.get("step_change"):
                item["step_change"] = {key: change[key] for key in (
                    "status", "configuration", "original_sha256", "native_sha256", "added_mm3", "removed_mm3",
                    "total_volume_delta_mm3", "issues") if key in change}
        steps.append(item)
    return dict(change_id=change_id, checkpoint=checkpoint, rehearse=rehearse, outcome=outcome,
                design_sha256=identity["design_sha256"],
                failed_step=failed["step"] if failed else None, steps=steps)
