"""Stage both imported trial components and publish only a verified pair to the active workspace."""
from pathlib import Path
from tempfile import TemporaryDirectory

from ..changeset import _sha256
from ..errors import CadError, CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, SPEC_INVALID
from ..hex_trial import hex_trial, review_hex_import
from ..learn.step_pair import _read
from ..learn.step_shoulders import _LIMIT
from .station_input import _bytes, _check, ring_plate
from .thread_review import _source_path


def prepare(service, request):
    session = service._session()
    target = service._target(session.target_id)
    adapter = target.adapter
    if not callable(getattr(adapter, "import_step_part", None)):
        raise CadError(CAPABILITY_UNSUPPORTED, "this target cannot import standalone STEP trial parts")
    if not request.step_models:
        raise CadError(SPEC_INVALID, "STEP samples required")
    result = ring_plate(service.policy, request)
    try:
        plan = hex_trial(request, result)
    except ValueError as exc:
        raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc
    with target.lock, TemporaryDirectory(dir=session.root, prefix=".hex-") as folder:
        _check(service._session() is session, "change session switched")
        paths = {key: session.work/(item["name"]+".SLDPRT") for key, item in plan["sources"].items()}
        names = {p.name.casefold() for p in session.work.iterdir()}
        _check(all(p.name.casefold() not in names and not p.is_symlink() for p in paths.values()),
               "trial file exists; use a new change session")
        for role, item in plan["sources"].items():
            ref = request.step_models[item["key"]]
            data = _bytes(_source_path(service.policy, ref.file, (".step", ".stp")), _LIMIT, ref.sha256)
            dest = Path(folder)/paths[role].name
            step = dest.with_suffix(".step")
            step.write_bytes(data)
            props = dict(PartNo=item["part_no"], Description=item["title"], Material=request.gauge_material,
                         CADMCP_BOM_KIND="standard", CADMCP_SourceSHA256=ref.sha256, DrawnBy="AI")
            service.drawing_pool.require_document_headroom(adapter, operation="build")
            adapter.import_step_part(step, dest, props)
            digest = _sha256(dest)
            service.drawing_pool.require_document_headroom(adapter)
            info = adapter.read_component_source(dest, "file:"+dest.name)
            _check((info.kind, info.part_no, info.title, info.material) ==
                   ("standard", item["part_no"], item["title"], request.gauge_material), "trial BOM metadata mismatch")
            back = dest.with_suffix(".reopened.step")
            service.drawing_pool.require_document_headroom(adapter)
            adapter.export_contact_step(dest, info.native_configuration, back)
            comparison = review_hex_import(_read(data), _read(back.read_bytes()), item.get("flat_requirement"))
            if not comparison["matched"]:
                raise CadError(CHECKS_NOT_PASSED, "reopened STEP equivalence not established",
                               details=dict(role=role, step_sha256=ref.sha256, comparison=comparison))
            _check(_sha256(dest) == digest, "reopened native file changed")
            item.update(file=dest.name, native_sha256=digest, step_sha256=ref.sha256,
                        configuration=info.native_configuration, comparison=comparison)
        created = []
        try:
            for role, path in paths.items():
                with path.open("xb") as stream:
                    created.append(path)
                    stream.write((Path(folder)/path.name).read_bytes())
                _check(_sha256(path) == plan["sources"][role]["native_sha256"], "trial copy changed")
            session.log("prepare_catalog_assembly", {"selected": result["selected"]}, plan["sources"])
        except Exception:
            for path in created:
                path.unlink(missing_ok=True)
            raise
    return dict(ok=True, **plan)


def verify(service, request, capture, interference):
    import json
    from ..hex_trial import compare_trial
    from ..through_fastening import plate_solids
    from .station_input import _mate_capture

    try:
        result = ring_plate(service.policy, request)
        plan = hex_trial(request, result)
        observed = _mate_capture(service.policy, capture, gauges=True)
        path = _source_path(service.policy, interference.file, (".json",))
        clash = json.loads(_bytes(path, 8 << 20, interference.sha256))
        assembly = _source_path(service.policy, clash["file"], (".sldasm",))
        _check(_sha256(assembly) == capture.assembly_sha256, "interference assembly changed")
        expected = plate_solids(request, dict(result["pair"], trial=result["trial"]))
        for role, item in plan["sources"].items():
            ref = request.step_models[item["key"]]
            expected[role] = _read(_bytes(_source_path(service.policy, ref.file, (".step", ".stp")), _LIMIT, ref.sha256))
        return dict(ok=True, **compare_trial(plan, capture, observed, clash, expected))
    except OSError as exc:
        raise CadError(CHECKS_NOT_PASSED, "unavailable native trial evidence") from exc
    except (ValueError, KeyError, IndexError, TypeError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc
