"""Check an explicitly selected set of saved parts in their local coordinate frames."""
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import Field

from ..changeset import _sha256
from ..drawing_delivery import Digest, Label
from ..errors import CadError, CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, SPEC_INVALID
from ..hex_trial import compare_import
from ..ir.common import Strict
from ..learn.step_pair import _read
from ..learn.step_shoulders import _LIMIT
from .station_input import _bytes, _check
from .thread_review import _source_path


class SavedModel(Strict):
    file: Label
    sha256: Digest
    configuration: Label


class StepPair(SavedModel):
    step: Label
    step_sha256: Digest


class NativeStepCheck(Strict):
    parts: list[StepPair] = Field(min_length=1, max_length=64)
    assembly: SavedModel | None = None
    preflight_only: bool = Field(False, strict=True,
        description="仅核对输入摘要和单件 STEP 可读性，不连接 CAD、不验证原生件或装配")


def review_export(policy, request, *, capture=None):
    from ..assembly_step import check_export

    total = 0

    def load(item):
        nonlocal total
        path = _source_path(policy, item.file, (".step", ".stp"))
        data = _bytes(path, _LIMIT, item.sha256)
        total += len(data)
        _check(total <= 4*_LIMIT, "aggregate STEP review inputs exceed 96 MiB")
        return data

    try:
        return dict(ok=True, **check_export(request, load, capture=capture))
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline STEP geometry support") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def _installed(snapshot, root, assembly, parts):
    digests = {Path(k): h for k, h in snapshot["native_sha256"].items()}
    _check(snapshot["configuration"] == assembly.configuration and digests.get(root) == assembly.sha256,
           "assembly configuration or digest differs")
    occurrences = {path: [] for path in parts}
    for row in snapshot["locations"]:
        file, _, config = row["definition"].rpartition("|")
        path = Path(file)
        if path in parts:
            _check(config == parts[path].configuration and digests.get(path) == parts[path].sha256,
                   "installed configuration or digest differs: "+path.name)
            occurrences[path].append(row["path"])
    for path, names in occurrences.items():
        _check(names, "no active occurrence: "+path.name)
    return occurrences, digests


def check(service, request):
    session = service._session()
    target = service._target(session.target_id)
    adapter = target.adapter
    if not request.preflight_only and not callable(getattr(adapter, "export_contact_step", None)):
        raise CadError(CAPABILITY_UNSUPPORTED, "target cannot re-export an idle saved configuration")
    headroom = service.drawing_pool.require_document_headroom

    def model(item, suffix):
        path = service._work_file(item.file, session=session)
        _check(path.suffix.lower() == suffix and _sha256(path) == item.sha256,
               "wrong native type or changed digest: "+path.name)
        return path

    def reference(item):
        return _source_path(service.policy, item.step, (".step", ".stp"))

    try:
        with target.lock, TemporaryDirectory(dir=session.root, prefix=".step-check-") as tmp:
            _check(service._session() is session, "change session switched")
            parts = {model(item, ".sldprt"): item for item in request.parts}
            _check(len(parts) == len(request.parts), "duplicate native part")
            from ..learn.step_reference import inspect_reference

            assembly = request.assembly
            root = model(assembly, ".sldasm") if assembly else None
            references, held = {}, []
            for item in parts.values():
                raw = _bytes(reference(item), _LIMIT, item.step_sha256)
                if item.step_sha256 not in references:
                    references[item.step_sha256] = inspect_reference(raw)
                del raw
                outcome = references[item.step_sha256]
                if not outcome["ready"]:
                    held.append(dict(file=item.file, step_sha256=item.step_sha256, **outcome))
            if request.preflight_only or held:
                _check(service._session() is session, "change session switched")
                for path, item in parts.items():
                    _check(model(item, ".sldprt") == path, "native input switched")
                    _bytes(reference(item), _LIMIT, item.step_sha256)
                if assembly:
                    _check(model(assembly, ".sldasm") == root, "assembly input switched")
                result = dict(ok=not held, check_level="reference_preflight", native_verified=False,
                              assembly_verified=False, production_release=False, purchase_authorized=False,
                              parts_checked=len(parts), distinct_steps=len(references),
                              ready_parts=len(parts)-len(held), held_parts=len(held), holds=held[:10])
                if not request.preflight_only:
                    raise CadError(CHECKS_NOT_PASSED, "unusable single-part STEP references", details=result)
                return result
            report = []
            with adapter.single_project() as pid, adapter.project_memory(pid), ExitStack() as cleanup:
                cleanup.callback(adapter.release_project_references, pid)
                adapter.require_idle_readback()
                if assembly:
                    headroom(adapter, assembly=True)
                    snapshot = service.read_assembly_structure(assembly.file)
                    occurrences, digests = _installed(snapshot, root, assembly, parts)
                    adapter.release_project_references(pid)
                for i, (path, item) in enumerate(parts.items()):
                    _check(service._session() is session and model(item, ".sldprt") == path,
                           "change session or native input switched")
                    dest = Path(tmp)/f"{i}.step"
                    headroom(adapter)
                    adapter.export_contact_step(path, item.configuration, dest)
                    adapter.require_idle_readback()
                    adapter.release_project_references(pid)
                    digest = _sha256(dest)
                    comparison = compare_import(_read(_bytes(reference(item), _LIMIT, item.step_sha256)),
                                                _read(_bytes(dest, _LIMIT, digest)))
                    row = dict(file=item.file, native_sha256=item.sha256, configuration=item.configuration,
                               step_sha256=item.step_sha256, exported_sha256=digest, comparison=comparison,
                               occurrences=occurrences[path] if assembly else None)
                    if not comparison["matched"]:
                        raise CadError(CHECKS_NOT_PASSED, "STEP geometry mismatch: "+path.name, details=row)
                    report.append(row)
            _check(service._session() is session, "change session switched")
            for path, item in parts.items():
                _check(model(item, ".sldprt") == path, "native input switched")
                _bytes(reference(item), _LIMIT, item.step_sha256)
            if assembly:
                _check(model(assembly, ".sldasm") == root and all(_sha256(p) == h for p, h in digests.items()),
                       "assembly or component changed during comparison")
            return dict(ok=True, parts=report, assembly=assembly.model_dump() if assembly else None,
                        production_release=False, purchase_authorized=False)
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline STEP geometry support") from exc
    except OSError as exc:
        raise CadError(CHECKS_NOT_PASSED, "cannot read native or STEP evidence") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc
