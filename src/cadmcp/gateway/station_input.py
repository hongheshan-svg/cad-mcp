"""Resolve authorised local inputs without starting a CAD or Office process."""
import hashlib
import json
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from ..changeset import _sha256
from ..errors import CadError, CHECKS_NOT_PASSED, DOC_NOT_FOUND, SPEC_INVALID
from ..station_input import read_slides
from .thread_review import _source_path


def _check(condition, reason):
    if not condition:
        raise CadError(CHECKS_NOT_PASSED, reason)


def _bytes(file, limit, digest):
    with file.open("rb") as stream:
        data = stream.read(limit + 1)
    _check(0 < len(data) <= limit, "empty or oversized source")
    _check(hashlib.sha256(data).hexdigest() == digest, "source digest changed")
    return data


def _mate_capture(policy, capture, *, gauges=False):
    exports = {"plate": capture.plate, "ring": capture.ring}
    if gauges:
        exports.update(bolt=capture.bolt, nut=capture.nut)
    return _flat_capture(policy, capture, exports, None if gauges else 2)


def _flat_capture(policy, capture, exports, count):
    from ..learn.screw_routes import flat_parts
    from ..learn.step_scene import _StepSources

    record = _source_path(policy, capture.structure, (".json",))
    snapshot = json.loads(_bytes(record, 8 << 20, capture.structure_sha256))
    if not isinstance(snapshot, dict):
        raise ValueError("expected assembly snapshot")
    assembly, parts = flat_parts(snapshot, capture.configuration, capture.assembly_sha256)
    digests = snapshot["native_sha256"]
    identities = {(path, config, digests[path]) for path, config, _ in parts.values()}
    if ((count is not None and len(parts) != count) or len(digests) != len(exports)+1 or len(set(digests.values())) != len(digests)
            or identities != {(e.native, e.configuration, e.native_sha256) for e in exports.values()}):
        raise ValueError("expected distinct native components and matching exports")
    sources = _StepSources()
    solids = {key: sources[_source_path(policy, e.step, (".step", ".stp")), e.sha256]
              for key, e in exports.items()}
    for name, digest in digests.items():
        path = _source_path(policy, name, (".sldasm",) if name == assembly else (".sldprt",))
        _check(_sha256(path) == digest, "native file changed")
    return parts, solids


def _part_export(policy, source):
    part = _source_path(policy, source.native, (".sldprt",))
    _check(_sha256(part) == source.native_sha256, "native file changed")
    return _bytes(_source_path(policy, source.step, (".step", ".stp")), 32 << 20, source.sha256)


def _file_state(path):
    s = path.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def _installed_snapshot(policy, request, *, checked=None, max_files=512):
    record = _source_path(policy, request.structure, (".json",))
    snapshot = json.loads(_bytes(record, 32 << 20, request.structure_sha256))
    digests = snapshot["native_sha256"]
    if not isinstance(digests, dict) or not 1 <= len(digests) <= max_files:
        raise ValueError("invalid file inventory")
    for name, digest in digests.items():
        path = _source_path(policy, name, (".sldasm", ".sldprt"))
        if checked is None:
            actual = _sha256(path)
        else:
            if path not in checked:
                checked[path] = _file_state(path), _sha256(path)
            _, actual = checked[path]
        _check(actual == digest, "installed component changed")
    return snapshot


def file_learning(policy, request):
    from ..learn.file_learning import Findings, plan_files
    from ..learn.records import classify

    if sum(len(u.items) for u in request.candidates) > 4096:
        raise CadError(SPEC_INVALID, "split the batch at 4096 file observations")
    checked, paths, issues = {}, {}, {}
    remaining = 32 << 20

    def load(ref):
        nonlocal remaining
        path = _source_path(policy, ref.file, (".json",))
        data = _bytes(path, remaining, ref.sha256)
        remaining -= len(data)
        return Findings.model_validate_json(data)

    def observe(spec):
        raw = Path(spec.file)
        kind = classify(raw)
        if not kind or raw.name.startswith("~$"):
            raise ValueError("expected a supported CAD or drawing file")
        try:
            path = _source_path(policy, spec.file, (raw.suffix.lower(),))
        except CadError as exc:
            if exc.code != DOC_NOT_FOUND:
                raise
            issues[spec.file] = "missing"
            return
        if classify(path) != kind or path.name.startswith("~$"):
            raise ValueError("inconsistent file type")
        paths[spec.file] = path
        if path not in checked:
            state = _file_state(path)
            if not state[2]:
                issues[path] = "empty"
                return
            checked[path] = state, _sha256(path)

    def identify(spec):
        path = paths.get(spec.file)
        issue = issues.get(spec.file) or issues.get(path)
        kind = classify(Path(spec.file))
        if issue:
            return kind, None, issue
        digest = checked[path][1]
        if spec.sha256 and spec.sha256 != digest:
            return kind, None, "digest_mismatch"
        return kind, digest, None

    try:
        for unit in request.candidates:
            for spec in unit.items.values():
                if spec.file not in paths and spec.file not in issues:
                    try:
                        observe(spec)
                    except OSError:
                        issues[spec.file] = "unreadable"
        rehashed = 0
        for path, (state, digest) in checked.items():
            try:
                current = _file_state(path)
                if current == state:
                    continue
                # A network share may report different creation times for
                # the same file. Require a second stable matching read.
                if current[:-1] == state[:-1]:
                    rehashed += 1
                    if _sha256(path) == digest and _file_state(path) == current:
                        continue
                issues[path] = "changed_during_read"
            except OSError:
                issues[path] = "unreadable"
        result = plan_files(request, identify, load)
        return dict(result, files_checked=len(checked), files_rehashed=rehashed)
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read learning source") from exc
    except (ValueError, RecursionError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def translation_cycle(policy, request):
    from ..translation_cycle import plan_translation_cycle

    checked = {}
    try:
        snapshot = _installed_snapshot(policy, request, checked=checked, max_files=4096)
        result = plan_translation_cycle(request, snapshot, load=lambda ref: _part_export(policy, ref))
        for path, (state, _) in checked.items():
            _check(_file_state(path) == state, "native reference changed during motion screening")
        return dict(result, native_files_checked=len(checked))
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP motion checks require offline geometry support") from exc
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read assembly or native reference") from exc
    except (ValueError, KeyError, AttributeError, IndexError, TypeError, ArithmeticError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def assembly_learning(policy, request):
    from ..learn.assembly_learning import plan_assembly_learning

    checked = {}

    def load(capture):
        return _installed_snapshot(policy, capture, checked=checked, max_files=4096)

    try:
        result = plan_assembly_learning(request, load, load_part=lambda ref: _part_export(policy, ref))
        for path, (state, _) in checked.items():
            _check(_file_state(path) == state, "native reference changed during layout comparison")
        return dict(result, native_files_checked=len(checked))
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read layout or native reference") from exc
    except (ValueError, KeyError, AttributeError, IndexError, TypeError, ArithmeticError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def mounting_seats(policy, source, access=None):
    from ..learn.mounting_seats import measure_mounting_seats
    from ..learn.step_shoulders import _LIMIT

    def load(item):
        return _bytes(_source_path(policy, item.file, (".step", ".stp")), _LIMIT, item.sha256)

    try:
        return measure_mounting_seats(load(source), access=access, load=load)
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline STEP geometry support") from exc
    except (ValueError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def ring_plate(policy, request, *, reopened=None):
    from ..catalogs.fastener import CatalogRequest, plan_catalog, read_catalog
    from ..mate_plate import MateRequest, plan_mate
    from ..through_fastening import FastenRequest, plan_fastening
    from ..ring_plate import plan_ring
    from ..ring_plate import RingFile
    from ..learn.step_shoulders import _LIMIT

    def load(item):
        if item:
            return _bytes(_source_path(policy, item.file, (".step", ".stp")), _LIMIT, item.sha256)

    try:
        if isinstance(request, RingFile):
            from ..learn.fastener_step import measure_fastener
            data = load(request)
            result = measure_fastener(data)
            if reopened:
                from ..hex_trial import review_hex_import
                from ..learn.step_pair import _read

                comparison = review_hex_import(_read(data), _read(load(reopened)))
                result["comparison"] = dict(comparison, reopened_sha256=reopened.sha256)
            return result
        if isinstance(request, (FastenRequest, CatalogRequest)):
            catalog = None
            if isinstance(request, CatalogRequest):
                catalog = read_catalog(request, lambda ref: _bytes(
                    _source_path(policy, ref.file, (".txt",)), 32 << 10, ref.sha256), load_step=load)
            for option in request.options.values():
                if sample := option.bolt_sample:
                    native = _source_path(policy, sample.native, (".sldprt",))
                    _check(_sha256(native) == sample.geometry.sha256.lower(), "bolt sample changed")
            observed = _mate_capture(policy, request.capture, gauges=True) if request.capture else None
            if catalog is not None:
                q = request.pair
                return plan_catalog(request, catalog, load(q.source), built=load(q.built),
                                    pair_observed=_mate_capture(policy, q.capture) if q.capture else None,
                                    observed=observed)
            return plan_fastening(request, ring_plate(policy, request.pair), observed)
        if isinstance(request, MateRequest):
            observed = _mate_capture(policy, request.capture) if request.capture else None
            return plan_mate(request, load(request.source), load(request.built), observed)
        return plan_ring(request, load(request.reference), load(request.built))
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read plate input") from exc
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "plate STEP verification requires offline geometry support") from exc
    except (ValueError, KeyError, IndexError, TypeError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def _screw_study(policy, study, evaluate, candidate=None, *, interference=None):
    from ..learn.screw_routes import registered_parts

    try:
        capture = _source_path(policy, study.structure, (".json",))
        snapshot = json.loads(_bytes(capture, 8 << 20, study.structure_sha256))
        assembly, parts = registered_parts(snapshot, study)
        files = {_source_path(policy, assembly, (".sldasm",)): study.assembly_sha256}
        paths = {}

        def pair(export):
            native = _source_path(policy, export.native, (".sldprt",))
            _check(files.setdefault(native, export.native_sha256) == export.native_sha256,
                   "conflicting native digests")
            step = _source_path(policy, export.step, (".step", ".stp"))
            return step, export.sha256

        for export in study.exports:
            paths[export.native, export.configuration] = pair(export)
        extra = [pair(candidate)] if candidate else []
        if interference:
            file = _source_path(policy, interference.file, (".json",))
            report = json.loads(_bytes(file, 32 << 20, interference.sha256))
            _check(report["file"] == assembly, "interference refers to another assembly")
            extra.append(report)
        _check(all(_sha256(f) == h for f, h in files.items()), "native screw study source changed")
        result = evaluate(study, parts, paths, *extra)
        _check(all(_sha256(f) == h for f, h in files.items()), "source changed during screw review")
        return result
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline STEP geometry support") from exc
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read screw study geometry") from exc
    except (ValueError, RuntimeError, TypeError, AttributeError, OverflowError, KeyError, IndexError) as exc:
        raise CadError(SPEC_INVALID, f"invalid screw study or assembly structure: {exc}") from exc


def product_family(policy, request):
    from ..model_payload import NativePayload
    from ..product_family import plan_family
    from ..errors import CAPABILITY_UNSUPPORTED

    process = _source_path(policy, request.process, (".pptx",))
    paths = [_source_path(policy, v.file, (".step", ".stp")) for v in request.variants]
    exports = {key: _source_path(policy, item.file, (".step", ".stp"))
               for key in ("built_guide", "built_base", "built_gauge", "built_end_plate", "built_pickup_plate")
               if (item := getattr(request, key))}
    try:
        duty = request.pickup_plate and request.pickup_plate.duty
        parts = duty.common_parts if duty else []
        common = [_source_path(policy, part.file, (".step", ".stp")) for part in parts]
        payloads = [*duty.payloads.values(), *(part.payload for part in parts)] if duty else []
        natives = [(_source_path(policy, src.native, (".sldprt",)), src.native_sha256)
                   for src in payloads if isinstance(src, NativePayload)]
        _check(all(_sha256(p) == digest for p, digest in natives), "native payload file changed")
        text, _ = read_slides(_bytes(process, 128 << 20, request.process_sha256), request.pages)
        report = plan_family(paths, text, request, exports=exports, common_paths=common)
        _check(_sha256(process) == request.process_sha256 and
               all(_sha256(p) == part.sha256 for p, part in zip(common, parts, strict=True)) and
               all(_sha256(p) == digest for p, digest in natives) and
               all(_sha256(path) == getattr(request, key).sha256 for key, path in exports.items()) and
               all(_sha256(p) == v.sha256 for p, v in zip(paths, request.variants, strict=True)),
               "product or process changed during planning")
        return report
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline STEP geometry support") from exc
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read product or process source") from exc
    except (ValueError, KeyError, IndexError, RuntimeError, ParseError, BadZipFile, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj
