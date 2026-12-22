"""Plan an isolated import and cold-check its local SW models, sheets and reprints."""
from contextlib import contextmanager
import json
from pathlib import Path

from ..changeset import _sha256
from ..drawing_views import compare_positions, view_plan
from ..errors import CadError, CHECKS_NOT_PASSED
from ..review_copy import ReviewCopy, assembly_evidence, copy_plan
from .drawing_set import check_drawing_set
from .drawing_views import _compare, _read, _workspace_files
from .station_input import _bytes, _check
from .thread_review import _source_path


@contextmanager
def _checked():
    try:
        yield
    except (KeyError, IndexError, AttributeError, ValueError, TypeError, OSError, OverflowError) as exc:
        raise CadError(CHECKS_NOT_PASSED, f"review copy mismatch: {exc}") from exc


def _load(policy, ref):
    path = _source_path(policy, ref.file, (".json",))
    return path.parent, json.loads(_bytes(path, 32 << 20, ref.sha256))


def _verify(policy, path, digest):
    actual = _source_path(policy, str(path), (".sldprt", ".sldasm", ".slddrw", ".pdf"))
    _check(actual == path and _sha256(actual) == digest, f"changed or redirected copy: {path.name}")


def prepare_copy(policy, structure, interference, drawings):
    with _checked():
        _, pose = _load(policy, structure)
        _, check = _load(policy, interference)
        report = None
        native = {Path(f).name: h for f, h in pose["native_sha256"].items()}
        if drawings:
            _check(drawings.structure == structure, "different structure for drawing set")
            report, pose = check_drawing_set(policy, drawings, for_views=True)
            native, sheets = view_plan(report, pose)
            _check(len(sheets) == len(drawings.parts)+1, "include exactly the linked part sheets")
        receipt = ReviewCopy(format="sw-review-copy-1", status="hold", production_release=False,
                             structure=pose, interference=check, drawings=report, native_sha256=native)
        plan = copy_plan(receipt)
        for path, digest in pose["native_sha256"].items():
            _verify(policy, Path(path), digest)
        return dict(manifest=receipt.model_dump(mode="json"), status="hold", production_release=False,
                    files={**native, **plan["pdfs"]}, purchase_authorized=False)


def _active(service, session, adapter, receipt, plan, prepared, reprint):
    work = session.work
    sources = {Path(f).name: f for f in prepared["sources"]}
    _check(session.source_paths == sources and session.reference_map == prepared["reference_map"],
           "use only the prepared sources and reference map in a fresh change")
    original = receipt.native_sha256
    files = _workspace_files(service, session, original)
    for name, digest in original.items():
        _check(_sha256(session.src / name) == digest, f"staged source changed: {name}")
    assembly = plan["assembly"]
    models = {k: h for k, h in files.items() if Path(k).suffix.lower() != ".slddrw"}
    components = {work / name for name in models if name != assembly}
    expected = {str(work / name): h for name, h in models.items()}

    def ready():
        _check(service._session() is session, "review session changed")
        adapter.require_idle_readback()
        service.drawing_pool.require_document_headroom(adapter, assembly=True)
        adapter.require_idle_readback()

    ready()
    inputs = service._prepare_native_readback(session, adapter, work / assembly)
    _check(not inputs.external.digests and inputs.native_sha256 == models
           and inputs.references[work / assembly] == components, "external or incomplete assembly graph")
    actual = service.read_assembly_structure(assembly)
    _check(actual["native_sha256"] == expected, "loaded another assembly")
    count = compare_positions(receipt.structure, actual, work)
    ready()
    check = service.interference(file=assembly)
    _, before = assembly_evidence(receipt.structure, receipt.interference)
    _, after = assembly_evidence(actual, check)
    _check(before == after, "changed interference pair, volume, centroid or bounds")
    result = dict(assembly=assembly, occurrences=count, interference_count=check["count"],
                  interferences=check["interferences"], interference_regions_matched=True,
                  native_sha256=files, saved_external_references=False, view_count=0, sheets=[])
    if receipt.drawings is not None:
        report = receipt.drawings
        views = dict(ok=True, **_read(service, session, adapter, report, receipt.structure))
        _check(not views["saved_reference_review_required"], "external drawing reference")
        folder, evidence = _load(service.policy, reprint)
        _check(evidence["change_id"] == session.id and
               all(Path(d["file"]).parent == work for d in evidence["drawings"]), "reprint from another workspace")
        prints = _compare(report, receipt.structure, views, folder, evidence,
                          lambda path, digest: _verify(service.policy, path, digest))
        result.update(views=views, view_count=views["view_count"], **prints)
    adapter.require_idle_readback()
    _check(service._session() is session and _workspace_files(service, session, original) == files,
           "workspace changed during cold read")
    return result


def check_copy(service, manifest, verify_loaded, reprint):
    with _checked():
        folder, data = _load(service.policy, manifest)
        receipt = ReviewCopy.model_validate(data)
        plan = copy_plan(receipt)
        files = {**receipt.native_sha256, **plan["pdfs"]}
        for name, digest in files.items():
            _verify(service.policy, folder / name, digest)
        prepared = dict(sources=[str(folder / name) for name in receipt.native_sha256],
                        reference_map={old: str(folder / name) for old, name in plan["aliases"].items()})
        result = dict(status="hold", production_release=False, purchase_authorized=False, motion_authorized=False,
                      manifest_sha256=manifest.sha256, change_begin=prepared, cold_checked=False)
        if not verify_loaded:
            _check(reprint is None, "reprint requires a cold verification")
            return result
        _check((receipt.drawings is not None) == (reprint is not None), "supply a reprint only for drawing sets")
        if receipt.drawings:
            report = receipt.drawings
            for sheet in [report["assembly"], *(r["matches"][0] for r in report["coverage"] if r["status"] == "linked")]:
                sheet["reviewed_pdf"] = str(folder / (Path(sheet["native_drawing"]).stem+".pdf"))
        session = service._session()
        target = service._target(session.target_id)
        adapter = target.adapter
        _check(adapter.cad == "solidworks", "require a SolidWorks target")
        with target.lock, adapter.single_project() as pid, adapter.project_memory(pid):
            try:
                result.update(_active(service, session, adapter, receipt, plan, prepared, reprint))
            finally:
                adapter.release_project_references(pid)
        for name, digest in files.items():
            _verify(service.policy, folder / name, digest)
        return dict(result, cold_checked=True)
