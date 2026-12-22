"""Rehearse or build a checked fixed assembly in a change containing the native trial parts."""
from pathlib import Path
from tempfile import TemporaryDirectory

from ..changeset import _sha256
from ..errors import CadError, CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, NATIVE_ERROR, SPEC_INVALID
from ..ir.assembly import NativeVersion
from ..snapshot_project import documents
from .checked_build import CheckedBuild, _files as workspace_digests, build_checked
from .station_input import _check
from .step_change import _load


def review(svc, q):
    try:
        from ..learn.snapshot_project import plan_project

        return dict(ok=True, **plan_project(q, lambda ref: _load(svc.policy, ref)))
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def _sources(svc, q):
    for item in q.parts.values():
        _load(svc.policy, item.step)
    for state in q.states:
        _load(svc.policy, state.snapshot)


def _files(s, q):
    occupied = {p.stem.casefold() for p in s.work.iterdir()}
    for state in q.states:
        for name in (state.name, state.name+"_DRW"):
            _check(name.casefold() not in occupied, f"snapshot job requires a new name: {name}")
    for key, item in q.parts.items():
        if item.origin == "sample":
            _check(key.casefold() not in occupied, f"sample requires a new file: {key}")
            continue
        path = s.work/(key+".SLDPRT")
        _check(item.version and path.is_file() and not path.is_symlink() and path.resolve() == path
               and _sha256(path) == item.version.sha256, f"{key}: missing or changed registered native part")


def _prepare(svc, session, adapter, key, item, paths):
    file = key+".SLDPRT"
    dest = session.work/file
    if item.origin == "sample":
        with TemporaryDirectory(dir=session.root, prefix=".sample-") as tmp:
            native = Path(tmp)/file
            source = native.with_suffix(".step")
            source.write_bytes(_load(svc.policy, item.step))
            props = dict(PartNo=item.part_no, Description=item.title, Material=item.material,
                         CADMCP_BOM_KIND="standard", CADMCP_REVIEW="hold",
                         CADMCP_SourceSHA256=item.step.sha256, DrawnBy="AI")
            svc.drawing_pool.require_document_headroom(adapter, operation="build")
            adapter.import_step_part(source, native, props)
            _check(native.is_file() and not native.is_symlink() and native.resolve() == native,
                   f"{key}: missing trial sample")
            with dest.open("xb") as stream:
                paths.append(dest)
                stream.write(native.read_bytes())
    _check(dest.is_file() and not dest.is_symlink() and dest.resolve() == dest, f"{key}: redirected native file")
    digest = _sha256(dest)
    if item.version:
        _check(digest == item.version.sha256, f"{key}: changed native version")
    svc.drawing_pool.require_document_headroom(adapter)
    adapter.require_cold_external_references({dest})
    _check(not adapter.saved_model_links(dest), f"{key}: dependent source part")
    info = adapter.read_component_source(dest, "file:"+file)
    kind = "standard" if item.origin == "sample" else "part"
    _check((info.kind, info.part_no, info.title, info.material) == (kind, item.part_no, item.title, item.material)
           and info.native_configuration and info.mass_kg > 0, f"{key}: incompatible BOM, mass or configuration")
    datum = info.references.get("CS_Origin")
    _check(datum and not any((*datum.origin, *datum.rotate)), f"{key}: shifted component origin")
    version = NativeVersion(sha256=digest, configuration=info.native_configuration)
    _check(_sha256(dest) == digest and (not item.version or item.version == version),
           f"{key}: changed part or active configuration")
    return version


def _batch(q, versions, change_id, rehearse):
    steps = []
    for state in q.states:
        assembly, drawing, refs = documents(q, state, versions)
        steps.extend([dict(spec=assembly, workspace_steps=refs),
                      dict(spec=drawing, expect=dict(pdf_pages=1))])
    return CheckedBuild(steps=steps, change_id=change_id, dry_run=False, rehearse=rehearse)


def _verify(svc, session, adapter, q, spec, result, row):
    if spec.kind == "drawing":
        from ..snapshot_bom import verify_drawing
        from ..snapshot_print import verify_print

        assembly = svc._models()[spec.model]
        drawing = svc._models()[spec.name]
        plan = drawing.resolved
        saved = assembly.measured["saved_workspace_occurrences"]
        inspection = result["drawing_pdf_inspection"]
        configuration = inspection.get("assembly_configuration")
        _check(isinstance(configuration, str) and configuration.strip(),
               f"{spec.name}: missing printed assembly configuration")
        svc.drawing_pool.require_document_headroom(adapter)
        files = {drawing.file, assembly.file}
        files.update(session.work / (key + ".SLDPRT") for key in q.parts)
        adapter.require_cold_external_references(files)
        rows = adapter.read_snapshot_bom(drawing.file, assembly.file, configuration=configuration)
        adapter.require_cold_external_references(files)
        try:
            proof = verify_drawing(rows, plan.bom, saved["occurrences"], balloons=plan.balloons,
                                   versions=saved["verified_versions"], workspace=session.work)
            proof["print"] = verify_print(proof, inspection)
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"{spec.name}: saved drawing BOM check failed: {exc}") from exc
        row["snapshot_bom"] = proof
        return
    state = next(s for s in q.states if s.name == spec.name)
    saved = result["measured"].get("saved_workspace_occurrences", {})
    _check(saved.get("complete_fixed_count") == len(state.members)
           and saved.get("occurrences", {}).keys() == state.members.keys(),
           f"{state.name}: incomplete saved assembly membership")
    rows = svc._models()[state.name].resolved.bom()
    actual = {row["part_no"]: (row["title"], row["material"], sorted(row["instances"])) for row in rows}
    expected = {p.part_no: (p.title, p.material, sorted(k for k, v in state.members.items() if v.model == model))
                for model, p in q.parts.items() if any(v.model == model for v in state.members.values())}
    _check(len(rows) == len(expected) and actual == expected, f"{state.name}: native BOM identity changed")


def _restore(svc, session, target, checkpoint, paths):
    svc._restore_checkpoint(session, target, checkpoint, list(reversed(paths)))
    if workspace_digests(session.work) != workspace_digests(session.root / "snapshots" / str(checkpoint)):
        raise CadError(CHECKS_NOT_PASSED, "workspace differs from pre-import checkpoint")


def build(svc, q, change_id, input_sha256, pid, rehearse):
    session = svc._session()
    target = svc._target(session.target_id)
    adapter = target.adapter
    with target.lock:
        _check(session is svc._session() and session.id == change_id and not session.committed,
               "expected an open change with the registered native files")
        _check(adapter.cad == "solidworks" and pid > 0, "a pinned SolidWorks process is required")
        plan = review(svc, q)
        _check(input_sha256 == plan["input_sha256"] and plan["ready_for_checked_trial"],
               "resolve snapshot differences or missing native versions and refresh the plan")
        _files(session, q)
        checkpoint = svc._checkpoint(session, "before snapshot sample imports")
        paths = []
        try:
            with adapter.single_project() as host, adapter.project_memory(host):
                _check(host == pid, "SolidWorks process changed")
                versions = {k: _prepare(svc, session, adapter, k, p, paths) for k, p in q.parts.items()}
            request = _batch(q, versions, change_id, rehearse)
            _sources(svc, q)
            result = build_checked(svc, request, expected_pid=pid,
                                   verify_step=lambda spec, data, row: _verify(svc, session, adapter, q, spec, data, row),
                                   verify_sources=lambda: _sources(svc, q))
        except Exception as exc:
            # A failed inner rollback can leave unknown live documents. Do not
            # replay or unlink any part while that state remains uncertain.
            if isinstance(exc, CadError) and (exc.details or {}).get("rolled_back") is False:
                raise
            try:
                _restore(svc, session, target, checkpoint, paths)
            except Exception as failure:
                raise CadError(NATIVE_ERROR, "snapshot restore unconfirmed", details=dict(
                    rolled_back=False, checkpoint=checkpoint, error=str(exc), restore=str(failure))) from failure
            code = exc.code if isinstance(exc, CadError) else NATIVE_ERROR
            raise CadError(code, str(exc), details=dict(rolled_back=True, checkpoint=checkpoint,
                           cause=getattr(exc, "details", None))) from exc
        if rehearse:
            try:
                _restore(svc, session, target, checkpoint, paths)
            except Exception as failure:
                raise CadError(NATIVE_ERROR, "snapshot rehearsal restore unconfirmed", details=dict(
                    rolled_back=False, checkpoint=checkpoint, restore=str(failure))) from failure
            result["restored_checkpoint"] = checkpoint
        else:
            result["rollback_to"] = checkpoint
        return dict(result, input_sha256=input_sha256, purchase_authorized=False,
                    snapshot_review=plan["installed_bom"], service_verified=False)
