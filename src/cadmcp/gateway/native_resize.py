"""Checked, copy-only SolidWorks resizing in one change and one host."""
from contextlib import ExitStack
import hashlib
import math
import ntpath
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory

from ..changeset import _sha256
from ..errors import CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, NATIVE_ERROR, SPEC_INVALID, CadError
from ..learn.step_shoulders import _LIMIT
from ..native_resize import FeatureDrive, drive_plan, screen_drives, verify_controls
from ..step_change import NativeStepChange, StepChange
from .station_input import _bytes, _check
from .step_change import _compare, _load, measured_report


def learn_driver(policy, request):
    """Test the geometry of each member before using its dimension observations."""
    data = _load(policy, request.original.step)
    lengths = []
    i = "XYZ".index(request.axis)
    for member in request.variants:
        change = StepChange(basis=request.basis, original=request.original.step,
                            resizes=member.resizes, edits=[])
        report = _compare(change, data, _load(policy, member.step))
        if not report["matched"]:
            raise CadError(CHECKS_NOT_PASSED, "variant differs beyond the declared resize",
                           details=dict(step_sha256=member.step.sha256, residual=report["residual"]))
        for key in (("after",) if lengths else ("before", "after")):
            low, high = report[key]["bounds_mm"]
            lengths.append(high[i]-low[i])
    return dict(ok=True, **screen_drives(request, lengths))


def plan_resize(request, data):
    from ..learn.step_change import _read, _replay
    from ..learn.step_pair import _bounds

    try:
        if hashlib.sha256(data).hexdigest() != request.original.sha256:
            raise ValueError("original STEP digest changed")
        body = _read(data)
        changed, history = _replay(body, [], request.resizes)
        bounds = _bounds(changed)
        if request.material_edits:
            final, changes = _replay(changed, request.material_edits)
            if any(math.dist(a, b) > 1e-5 for a, b in zip(bounds, _bounds(final), strict=True)):
                raise ValueError("local feature removal changed the resized envelope")
            history.extend(changes)
        return dict(drives=drive_plan(request, _bounds(body), bounds), replay=history)
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def _capture(svc, session, adapter, pid, request, data, drives, path, digest, *, revised):
    svc.drawing_pool.require_document_headroom(adapter)
    adapter.require_idle_readback()
    _check(_sha256(path) == digest, "part changed before measurement")
    with TemporaryDirectory(dir=session.root, prefix=".resize-") as tmp:
        out = Path(tmp)/"saved.step"
        measured = adapter.capture_resize_part(path, request.configuration, out)
        adapter.require_idle_readback()
        adapter.release_project_references(pid)
        shape = _bytes(out, _LIMIT, _sha256(out))
    _check(_sha256(path) == digest, "part changed during measurement")
    try:
        verify_controls(measured, request.configuration, drives, revised=revised)
    except ValueError as exc:
        raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc
    change = NativeStepChange(configuration=request.configuration,
                              **request.change(baseline=not revised).model_dump())
    report = _compare(change, data, shape)
    row = measured_report(change, report, digest, measured)
    if row["issues"]:
        raise CadError(CHECKS_NOT_PASSED, f"unexpected geometry in {path.name}", details=row)
    row.update(file=path.relative_to(session.work).as_posix(), material=measured.get("material"))
    if request.panel_k_factor is not None:
        from ..return_panel import ReturnPanel
        from ..learn.return_panel import develop

        panel = ReturnPanel(source=dict(file="saved.step", sha256=row["revised_sha256"]),
                            basis=request.basis, k_factor=request.panel_k_factor)
        try:
            flat = develop(shape, panel)
        except (ValueError, RuntimeError, ArithmeticError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"panel development failed: {exc}") from exc
        row["formed_step_development"] = dict(metrics=flat["metrics"], bends=flat["bends"],
                                               native_flat_verified=False, production_release=False)
    return row


def _paths(svc, session, request):
    source = svc._work_file(request.source.file, session=session)
    name = request.save_as
    win = PureWindowsPath(name)
    reserved = ntpath.isreserved(name) if hasattr(ntpath, "isreserved") else win.is_reserved()
    if (source.suffix.casefold() != ".sldprt" or win.name != name or win.suffix.casefold() != ".sldprt"
            or reserved or any(c in '<>:"/\\|?*' or ord(c) < 32 for c in name)):
        raise CadError(SPEC_INVALID, "expected a source SLDPRT and a new SLDPRT basename")
    output = session.work/name
    _check(not output.is_symlink() and not output.exists() and output.resolve().parent == session.work.resolve()
           and not any(f.name.casefold() == name.casefold() for f in session.work.rglob("*")),
           "new native part name must be unused")
    _check(_sha256(source) == request.source.sha256, "native source digest changed")
    return source, output


def verify_resize_save(request, drives, regen, proof, native_sha256):
    """Check a saved-edit receipt before accepting the copy or reviewing it offline."""
    _check(isinstance(regen, dict) and regen.get("status") in ("ok", "warnings")
           and regen.get("errors", []) == [], "unconfirmed native resize regeneration")
    _check(isinstance(proof, dict) and proof.get("configuration") == request.configuration
           and proof.get("sha256") == native_sha256 != request.source.sha256, "unverified saved copy")
    commands = proof.get("commands")
    controls = [*request.drives, *request.feature_drives]
    _check(isinstance(commands, list) and len(commands) == len(drives) == len(controls),
           "missing saved dimension readings")
    for command, drive, control in zip(commands, drives, controls, strict=True):
        _check(all(type(drive.get(k)) in (int, float) and math.isfinite(drive[k]) for k in ("from_mm", "to_mm")),
               "invalid saved dimension plan")
        if isinstance(control, FeatureDrive):
            _check(drive["axis"] is None and drive["from_mm"] == control.from_mm
                   and drive["to_mm"] == control.to_mm, "local dimension plan differs from request")
        else:
            _check(drive["axis"] == control.axis, "span axis differs from request")
        _check(isinstance(command, dict) and command.get("op") == "set_dimension"
               and command.get("name") == drive["name"] == control.name
               and type(command.get("expected")) in (int, float) and command["expected"] == drive["to_mm"]
               and type(command.get("actual")) in (int, float)
               and math.isclose(command["actual"], drive["to_mm"], rel_tol=0, abs_tol=1e-6),
               "saved dimension reading differs from plan")


def trial_resize(svc, request):
    session = svc._session()
    target = svc._target(session.target_id)
    adapter = target.adapter
    with target.lock:
        if svc._session() is not session or request.change_id != session.id or session.committed:
            raise CadError(SPEC_INVALID, "expected the active uncommitted change ID")
        if adapter.cad != "solidworks" or not callable(getattr(adapter, "capture_resize_part", None)):
            raise CadError(CAPABILITY_UNSUPPORTED, "requires SolidWorks standalone part capture")
        source, output = _paths(svc, session, request)
        data = _load(svc.policy, request.original)
        plan = plan_resize(request, data)
        edits = [dict(op="set_dimension", name=d["name"], value=d["to_mm"]) for d in plan["drives"]]
        result = dict(ok=True, change_id=session.id, dry_run=request.dry_run, applied=False,
                      save_as=request.save_as, basis=request.basis, **plan, production_release=False,
                      assembly_verified=False, pending_native_revision=True)
        checkpoint = None
        try:
            with adapter.single_project() as pid, adapter.project_memory(pid), ExitStack() as cleanup:
                cleanup.callback(adapter.release_project_references, pid)
                result["before"] = _capture(svc, session, adapter, pid, request, data, plan["drives"],
                                            source, request.source.sha256, revised=False)
                svc.drawing_pool.require_document_headroom(adapter)
                preview = svc.edit_existing(request.source.file, edits, dry_run=True, save_as=request.save_as)
                if not preview["ok"]:
                    raise CadError(CHECKS_NOT_PASSED, "driver preflight failed", details=preview)
                result["findings"] = preview["findings"]
                adapter.require_idle_readback()
                _check(_paths(svc, session, request) == (source, output), "source or output changed")
                if not request.dry_run:
                    svc.drawing_pool.require_document_headroom(adapter)
                    # Reuse edit_existing's checkpoint and saved-edit receipts, including on rollback.
                    edit = svc.edit_existing(request.source.file, edits, save_as=request.save_as)
                    _check(edit.get("applied") and edit.get("ok"), "native copy was not saved")
                    checkpoint = edit["rollback_to"]
                    proof = edit.get("saved_edit_verification") or {}
                    _check(edit.get("saved_as") == request.save_as and not edit["refreshed"]
                           and edit.get("edits") == edits, "unexpected native resize operations")
                    verify_resize_save(request, plan["drives"], edit.get("regen"), proof, _sha256(output))
                    result["after"] = _capture(svc, session, adapter, pid, request, data, plan["drives"],
                                               output, proof["sha256"], revised=True)
                    _check(result["before"]["material"] == result["after"]["material"],
                           "material changed during resize")
                    result.update(applied=True, pending_native_revision=False, rollback_to=checkpoint,
                                  regen=edit["regen"], saved_edit_verification=proof)
            _check(_sha256(source) == request.source.sha256, "source changed during trial")
            _load(svc.policy, request.original)
            if result["applied"]:
                _check(_sha256(output) == result["after"]["native_sha256"], "trial changed after capture")
                session.log("trial_native_resize", {"checkpoint": checkpoint}, result)
            return result
        except Exception as exc:
            if checkpoint is None:
                raise
            error = exc if isinstance(exc, CadError) else CadError(NATIVE_ERROR, str(exc))
            details = dict(checkpoint=checkpoint, cause=error.details, rolled_back=False)
            try:
                svc._restore_checkpoint(session, target, checkpoint, [output, source])
                details["rolled_back"] = True
            except Exception as restore:
                details["rollback_error"] = str(restore)
                raise CadError(NATIVE_ERROR, "could not restore native resize", details=details,
                               hint="检查工作区和打开的文档，禁止自动重放") from restore
            raise CadError(error.code, error.message, hint=error.hint, details=details) from exc
