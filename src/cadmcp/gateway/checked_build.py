"""Ordered, checked creation of project documents in one change checkpoint."""
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Annotated

from pydantic import Field, WithJsonSchema, model_validator

from .. import thumbnails
from ..adapters.base import BuildResult
from ..changeset import _sha256
from ..drawing_delivery import Label
from ..errors import CadError, CHECKS_NOT_PASSED, NATIVE_ERROR, SPEC_INVALID
from .resume import records_state
from ..ir import AssemblySpec, DrawingSpec, PartSpec
from ..ir.common import Strict
from ..step_change import NativeStepChange
from ..ring_plate import RingFile
from .build_delta import METRICS, build_identity, build_report, library_digest, metric, readback

Positive = Annotated[float, Field(gt=0, strict=True, allow_inf_nan=False)]
Tolerance = Annotated[float, Field(ge=0, strict=True, allow_inf_nan=False)]


class BuildExpectation(Strict):
    volume_mm3: Positive | None = None
    volume_tol_mm3: Tolerance = 0.
    mass_kg: Positive | None = None
    mass_tol_kg: Tolerance = 0.
    bbox_mm: tuple[Positive, Positive, Positive] | None = None
    bbox_tol_mm: Tolerance = 0.
    pdf_pages: int | None = Field(default=None, strict=True, gt=0)

    @model_validator(mode="after")
    def check_targets(self):
        for key, tol in METRICS:
            if getattr(self, key) is None and tol in self.model_fields_set:
                raise ValueError(f"{tol} requires {key}")
        if not self.pdf_pages and not any(getattr(self, k) is not None for k, _ in METRICS):
            raise ValueError("empty build expectation")
        return self


class CheckedStep(Strict):
    # Reuse the full build validators without advertising three duplicate schemas on every tools/list.
    spec: Annotated[PartSpec | AssemblySpec | DrawingSpec, Field(discriminator="kind"), WithJsonSchema({
        "type": "object", "required": ["kind"],
        "properties": {"kind": {"type": "string", "enum": ["part", "assembly", "drawing"]}},
        "description": "完整 cad_build_part、cad_build_assembly 或 cad_build_drawing 的 spec，加 kind 判别字段",
    })]
    expect: BuildExpectation | None = None
    step_change: NativeStepChange | None = None
    require_no_penetration: bool = Field(default=False, strict=True,
        description="仅限整套绑定 STEP 的工作区零件。计划位置发现实体交叠或检查不完整时在调用 CAD 前拒绝。贴合仍待复核。")
    workspace_steps: dict[Label, RingFile] = Field(default_factory=dict, max_length=128,
        description="装配中每个 file: 零件引用到独立 STEP 路径及摘要。另须在组件提供 expected_native。")
    socket_trials: dict[Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")], Label] = Field(
        default_factory=dict, max_length=16, description="装配步骤选填，内六角库件编码到试装材料。SW 按公称实体导入并复开，不用占位块")
    socket_sources: dict[str, RingFile] = Field(default_factory=dict, max_length=16,
        description="选填，按 socket_trials 编码绑定已授权样件 STEP 的绝对路径和 SHA-256。槽形和实体必须相符")

    @model_validator(mode="after")
    def check_kind(self):
        if self.require_no_penetration and not self.workspace_steps:
            raise ValueError("require_no_penetration requires workspace_steps")
        if self.workspace_steps and self.spec.kind != "assembly":
            raise ValueError("workspace_steps require an assembly")
        if self.socket_sources.keys() - self.socket_trials.keys():
            raise ValueError("socket_sources must refer to requested socket_trials")
        if self.socket_trials and self.spec.kind != "assembly":
            raise ValueError("socket_trials require an assembly")
        if self.step_change and self.spec.kind != "part":
            raise ValueError("step_change requires a part")
        if self.expect:
            geometry = any(getattr(self.expect, k) is not None for k, _ in METRICS)
            if ((self.spec.kind == "drawing" and geometry)
                    or (self.spec.kind != "drawing" and self.expect.pdf_pages)):
                raise ValueError("use PDF expectations on drawings and geometry expectations on models")
        return self


class CheckedBuild(Strict):
    change_id: Label
    steps: list[CheckedStep] = Field(min_length=1, max_length=64)
    dry_run: bool = True
    rehearse: bool = Field(default=False, strict=True,
        description="显式设 dry_run=false 后实际试建，成功也恢复检查点。只保留报告及审计记录")

    @model_validator(mode="after")
    def check_mode(self):
        if self.rehearse and self.dry_run:
            raise ValueError("rehearsal executes CAD operations and requires dry_run=false")
        return self


def _files(root):
    return {p.relative_to(root).as_posix(): _sha256(p) for p in root.rglob("*") if p.is_file()}


def _pages(result):
    preview = result.get("build_preview") or {}
    pages = preview.get("pages") or []
    if (preview.get("status") != "build_snapshot" or not pages
            or Path(result["file"]).is_symlink()
            or preview.get("native_sha256") != _sha256(Path(result["file"]))):
        return None
    verified = {}
    for index, page in enumerate(pages, 1):
        if page.get("page") != index or page.get("name") != result["name"]:
            return None
        for path, digest in (("pdf", "pdf_sha256"), ("file", "sha256")):
            f = Path(page[path])
            if f not in verified:
                if f.is_symlink():
                    return None
                verified[f] = _sha256(f)
            if verified[f] != page[digest]:
                return None
    return len(pages)


def _verify_completed(row, artifact, working_pdf, expect, inputs, adapter, library, policy):
    """Recheck the files after all native unloads, while previews are still private."""
    def reject(reason):
        row.pop("pdf_pages", None)
        row.pop("readback", None)
        if expect:
            row["expectation"] = evaluate(expect, {"measured": {}})
        raise CadError(CHECKS_NOT_PASSED, f"{row['name']}: {reason}")

    for code, digest in library.items():
        try:
            if library_digest(adapter, policy, code) == digest:
                continue
        except (OSError, ValueError, CadError):
            pass
        reject(f"library input {code} changed during checked build")
    for name, path, digest in inputs:
        try:
            if (not path.is_symlink() and adapter.current_document(path) == path
                    and _sha256(path) == digest):
                continue
        except OSError:
            pass
        reject(f"input {name} changed during checked build")
    reason = "document changed during checked build"
    try:
        if working_pdf is None:
            native = Path(artifact["file"])
            if not native.is_symlink() and _sha256(native) == artifact["sha256"]:
                return
        else:
            reason = "drawing or print snapshot changed during checked build"
            pages = _pages(dict(artifact, name=row["name"]))
            if (pages and pages == row["pdf_pages"] and not working_pdf.is_symlink()
                    and _sha256(working_pdf) == artifact["build_preview"]["pages"][0]["pdf_sha256"]):
                return
    except OSError:
        pass  # Missing or unreadable output also invalidates the earlier measurement.
    reject(reason)


def evaluate(expect, result):
    """Only measured evidence can discharge an expectation, never a planned or estimated value."""
    actual = result["measured"]
    mismatch, delta, measured = [], {}, {}
    if expect.pdf_pages:
        measured["pdf_pages"] = _pages(result)
        if measured["pdf_pages"] is not None:
            delta["pdf_pages"] = measured["pdf_pages"] - expect.pdf_pages
        if measured["pdf_pages"] != expect.pdf_pages:
            mismatch.append("pdf_pages")
    for key, tol in METRICS:
        goal = getattr(expect, key)
        if goal is None:
            continue
        raw = metric(actual, key) if actual.get("source") == "cad" else None
        if raw is None:
            mismatch.append(key)
            measured[key] = None
            continue
        measured[key] = raw
        vector = key == "bbox_mm"
        values = raw if vector else [raw]
        targets = goal if vector else [goal]
        diff = [a-b for a, b in zip(values, targets, strict=True)]
        delta[key] = diff if vector else diff[0]
        if any(abs(d) > getattr(expect, tol) for d in diff):
            mismatch.append(key)
    return dict(ok=not mismatch, expected=expect.model_dump(exclude_none=True), measured=measured,
                source=actual.get("source") if not expect.pdf_pages else "build_snapshot",
                delta=delta, mismatch=mismatch)


def _plan(svc, session, target, request, sockets, workspace):
    staged = svc.models[session.id].copy()
    taken = {n.casefold() for n in (*staged, *session.restored_native_models)}
    files = {p.name.casefold() for p in session.work.iterdir()}
    plan = []
    for index, step in enumerate(request.steps, 1):
        spec = step.spec
        name = svc._name_of(spec)
        path = session.work / (name+target.adapter.ext[spec.kind])
        try:
            if name.casefold() in taken or any(f.startswith(name.casefold()+".") for f in files):
                raise CadError(SPEC_INVALID, f"checked builds require a new document name: {name}")
            taken.add(name.casefold())
            if spec.kind == "part" and spec.casting:
                raise CadError(SPEC_INVALID, "use cad_build_part for coupled casting blanks")
            svc._check_naming(session, spec)
            planned, refs = {}, {}
            if spec.kind == "assembly":
                planned, refs = workspace.plan(spec, step.workspace_steps)
            if step.socket_trials:
                trials = sockets.plan(spec, step.socket_trials, taken, files, step.socket_sources)
            if spec.kind == "drawing":
                spec, _ = svc._learned_drawing_defaults(spec.for_ai())
            else:
                svc._project_links(staged, {}, replacement=spec)
            missing = svc._spec_dependencies(spec)-staged.keys()
            if missing:
                raise CadError(SPEC_INVALID, f"place dependencies before {name}: {sorted(missing)}")
            if spec.kind == "drawing" and (owner := staged.get(spec.model)) and owner.kind == "assembly":
                svc.require_assembly_steps(spec, [i.id for i in owner.resolved.instances])
            draft = BuildResult(path, dict(status="planned", errors=[], warnings=[]))
            result = svc._build_model(session, target, staged, spec, restored=draft, planned_files=planned)
            svc._check_rebuild(result)
            if step.step_change:
                from .step_change import preflight
                planned_change = preflight(svc.policy, target.adapter, step.step_change)
        except CadError as exc:
            raise CadError(exc.code, exc.message, hint=exc.hint,
                           details=dict(phase="preflight", step=index, name=name, cause=exc.details)) from exc
        row = dict(step=index, name=name, kind=spec.kind, warnings=result["rules"]["warnings"],
                   depends_on=sorted(staged[name].deps), expectation_pending=step.expect is not None)
        warnings = [f for f in result["rules"]["findings"] if f["severity"] == "warning"]
        if warnings:
            row["planned_warnings"] = warnings[:256]
            row["planned_warnings_omitted"] = len(warnings)-len(row["planned_warnings"])
        if refs:
            row["workspace_parts"] = refs
            proof = workspace.contacts(staged[name].resolved, refs, warnings)
            row["workspace_contacts"] = proof
            if step.require_no_penetration and not proof["no_overlap_detected"]:
                raise CadError(CHECKS_NOT_PASSED, f"{name}: workspace penetration or incomplete STEP coverage",
                               details=dict(phase="preflight", step=index, name=name, workspace_contacts=proof))
        if step.socket_trials:
            row["socket_trials"] = trials
        if spec.kind == "drawing":
            row.update(sheet=result["sheet"], views=result["views"], dimensions=result["dimensions"])
        else:
            resolved = staged[name].resolved
            row["estimate"] = dict(mass_kg=resolved.mass_kg, bbox_mm=list(resolved.bbox.size))
            if spec.kind == "part":
                row["estimate"]["volume_mm3"] = resolved.volume_mm3
        if step.step_change:
            row["step_change"] = planned_change
        plan.append((spec, path, row))
    return plan


@records_state
def build_checked(svc, request, *, expected_pid=None, verify_step=None, verify_sources=None):
    session = svc._session()
    target = svc._target(session.target_id)
    adapter = target.adapter
    with target.lock:
        if svc._session() is not session or session.id != request.change_id or session.committed:
            raise CadError(SPEC_INVALID, "expected the active uncommitted change ID")
        from .checked_workspace import WorkspaceParts
        from .socket_trials import SocketTrials

        from ..design import approval as design_approval

        # 来自设计项目的步骤：签署仍有效、规格未改、试算与正式标记未互换
        design_approval.verify_specs(design_approval.service_root(svc), [step.spec for step in request.steps])
        sockets = SocketTrials(svc, session, adapter)
        workspace = WorkspaceParts(svc, session, adapter)
        plan = _plan(svc, session, target, request, sockets, workspace)
        header = dict(change_id=session.id, target=target.id, dry_run=request.dry_run, production_release=False)
        if request.dry_run:
            return dict(header, ok=True, steps=[r for _, _, r in plan], check_level="specification")
        try:
            identity = build_identity(plan, request, svc.models[session.id], session.work, adapter, svc.policy)
            inputs = identity["input_digests"]
            for digests in inputs.values():
                for name, path, digest in digests:
                    model = svc.models[session.id][name]
                    model.require_current()
                    if (adapter.current_document(path) != path or model.edited_outside_spec
                            or path == model.file and adapter.tracks_native_specs and digest != model.spec_basis_sha256):
                        raise CadError(CHECKS_NOT_PASSED, f"rebuild {name} before using it in a checked build")
        except (OSError, ValueError) as exc:
            raise CadError(CHECKS_NOT_PASSED, "cannot verify checked-build inputs") from exc
        checkpoint = svc._checkpoint(session, "before checked build")
        placeholders = session.placeholders.copy()
        restoring = False
        completed, paths, artifacts = [], [], {}
        working_pdfs = {}
        failed = None
        preview_dir = None

        def report(outcome):
            return build_report(plan, artifacts, failed, change_id=session.id, checkpoint=checkpoint,
                                outcome=outcome, rehearse=request.rehearse, identity=identity)

        try:
            with ExitStack() as stack:
                native = stack.enter_context(ExitStack())
                pid = None
                if adapter.cad == "solidworks" and hasattr(adapter, "single_project"):
                    pid = native.enter_context(adapter.single_project())
                    native.enter_context(adapter.project_memory(pid))
                if expected_pid is not None and pid != expected_pid:
                    raise CadError(CHECKS_NOT_PASSED, "checked build host changed")
                for step, (spec, path, row) in zip(request.steps, plan, strict=True):
                    failed = row
                    if step.workspace_steps:
                        workspace.prepare(row["workspace_parts"])
                    if step.socket_trials:
                        spec = sockets.prepare(spec, row["socket_trials"], paths)
                    paths.append(path)
                    result = svc._build(spec, cascade=False, session=session)
                    if step.workspace_steps:
                        workspace.saved(spec, row["workspace_parts"], result["measured"])
                    if step.socket_trials:
                        sockets.verify_assembly(spec, row["socket_trials"], result["measured"])
                    row["regen"] = result["regen"]["status"]
                    row["warnings"] = result["rules"]["warnings"]
                    row["warning_rules"] = sorted({f["rule"] for f in result["rules"]["findings"]
                                                   if f["severity"] == "warning"})
                    if spec.kind != "drawing":
                        row["readback"] = readback(result["measured"])
                    svc._check_rebuild(result)
                    if result["regen"]["status"] not in ("ok", "warnings"):
                        raise CadError(NATIVE_ERROR, "unconfirmed regeneration")
                    if spec.kind == "drawing":
                        row.update(sheet=result["sheet"], views=result["views"], dimensions=result["dimensions"])
                    file = Path(result["file"])
                    paths[-1] = file
                    if spec.kind == "drawing" and result.get("drawing_pdf_inspection"):
                        from ..drawing_review import build_previews
                        if preview_dir is None:
                            session.out.mkdir(exist_ok=True)
                            preview_dir = Path(stack.enter_context(
                                TemporaryDirectory(prefix=".checked-", dir=session.out)))
                        staging = SimpleNamespace(work=session.work, out=preview_dir)
                        result["build_preview"] = build_previews(staging, result)
                        if not step.expect and result["build_preview"]["status"] == "build_snapshot":
                            row["pdf_pages"] = len(result["build_preview"]["pages"])
                    if step.expect:
                        row["expectation"] = evaluate(step.expect, result)
                        if spec.kind == "drawing":
                            row["pdf_pages"] = row["expectation"]["measured"]["pdf_pages"]
                        row["expectation_pending"] = False
                        if not row["expectation"]["ok"]:
                            raise CadError(CHECKS_NOT_PASSED, "build expectation failed")
                    # Never adopt a file overwritten during unload as the measured input.
                    preview = result.get("build_preview") or {}
                    if preview.get("status") == "build_snapshot":
                        working_pdfs[row["name"]] = Path(result["drawing_pdf"])
                        digest = preview["native_sha256"]
                    else:
                        digest = _sha256(file)
                    adapter.unload_generated(list(reversed(paths)) if spec.kind != "part" else [file])
                    if verify_step:
                        verify_step(spec, result, row)
                    if step.step_change:
                        from .step_change import check_saved
                        row["step_change"] = check_saved(svc, session, adapter, pid, step.step_change, file,
                                                        result["measured"])
                        if row["step_change"]["status"] != "matched":
                            raise CadError(CHECKS_NOT_PASSED, "unexpected material change in saved part")
                    artifacts[row["name"]] = dict(file=str(file), sha256=digest,
                        **{k: result[k] for k in ("build_preview", "preview", "preview_pages") if result.get(k)})
                    completed.append(row)
                    failed = None
                native.close()
                sockets.check()
                sockets.check_sources()
                if verify_sources:
                    verify_sources()
                for row, step in zip(completed, request.steps, strict=True):
                    failed = row
                    artifact = artifacts[row["name"]]
                    if step.workspace_steps:
                        workspace.recheck(row["workspace_parts"])
                    _verify_completed(row, artifact, working_pdfs.get(row["name"]), step.expect,
                                      inputs.get(row["step"], ()), adapter,
                                      identity["library_digests"].get(row["step"], {}), svc.policy)
                    failed = None
                # No print from a failed step should appear among completed builds.
                if preview_dir is not None and not request.rehearse:
                    final = session.out / preview_dir.name[1:]
                    for artifact in artifacts.values():
                        for page in artifact.get("build_preview", {}).get("pages", []):
                            for key in ("pdf", "file"):
                                page[key] = str(final / Path(page[key]).relative_to(preview_dir))
                    preview_dir.rename(final)
                if not request.rehearse:
                    # Log success only after publication. Let the temporary directory
                    # remove the previews if the audit write itself fails.
                    try:
                        summary = report("executed")
                        session.log("checked_build", {"checkpoint": checkpoint},
                                    {"steps": completed, "report": summary})
                    except Exception:
                        if preview_dir is not None:
                            final.rename(preview_dir)
                        raise
            if request.rehearse:
                # The native session and transient PDF previews must be closed before restoring.
                restoring = True
                extra = [p for k, p in session.placeholders.items() if placeholders.get(k) != p]
                svc._restore_checkpoint(session, target, checkpoint, [*reversed(paths), *extra])
                session.placeholders = placeholders
                if _files(session.work) != _files(session.root / "snapshots" / str(checkpoint)):
                    raise CadError(CHECKS_NOT_PASSED, "workspace differs from rehearsal checkpoint")
                digests = {name: item["sha256"] for name, item in artifacts.items()}
                summary = report("restored")
                session.log("checked_rehearsal", {"checkpoint": checkpoint},
                            {"steps": completed, "trial_sha256": digests, "report": summary})
                return dict(header, ok=True, rehearse=True, rolled_back=True, applied=False,
                            check_level="executed_and_restored", steps=completed, artifacts={},
                            trial_sha256=digests, restored_checkpoint=checkpoint, report=summary)
        except Exception as exc:
            error = exc if isinstance(exc, CadError) else CadError(NATIVE_ERROR, str(exc))
            details = dict(phase="execution", checkpoint=checkpoint,
                           completed=[row for row in completed if row is not failed], failed=failed,
                           cause=error.details, rolled_back=False, change_id=session.id)
            if request.rehearse:
                details["rehearse"] = True

            def record_failure():
                summary = report("rolled_back" if details["rolled_back"] else "restore_unconfirmed")
                summary.update(error_code=error.code, phase=details["phase"])
                details["report"] = summary
                try:
                    session.log("checked_build_failed", {"checkpoint": checkpoint}, {"report": summary})
                except Exception as log_error:
                    details["log_error"] = str(log_error)

            if restoring:
                details.update(phase="rehearsal_restore", rollback_error=str(error))
                record_failure()
                raise CadError(NATIVE_ERROR, "could not confirm rehearsal restoration",
                               hint="检查检查点和工作区，禁止自动重放", details=details) from exc
            try:
                extra = [p for k, p in session.placeholders.items() if placeholders.get(k) != p]
                svc._restore_checkpoint(session, target, checkpoint, [*reversed(paths), *extra])
                session.placeholders = placeholders
                details["rolled_back"] = True
            except Exception as restore:
                details["rollback_error"] = str(restore)
                record_failure()
                raise CadError(NATIVE_ERROR, f"{error.message}. Checkpoint restoration failed",
                               hint="检查变更工作区与打开文档，禁止自动重放", details=details) from restore
            record_failure()
            raise CadError(error.code, error.message, hint=error.hint, details=details) from exc
        built = {name: m for name, m in svc.models[session.id].items() if name in artifacts}
        shown = thumbnails.products(built)
        return dict(header, ok=True, steps=completed, artifacts=artifacts, rollback_to=checkpoint, report=summary,
                    **({"thumbnails": shown} if shown else {}),
                    **({"show_user": text} if (text := svc.progress_text(session, list(built), shown)) else {}))
