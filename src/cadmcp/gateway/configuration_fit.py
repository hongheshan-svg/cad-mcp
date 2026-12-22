"""Collect isolated part geometry and compare only registered top-level occurrences."""
from pathlib import Path
from tempfile import TemporaryDirectory

from ..changeset import _sha256
from ..configuration_fit import FitState, compare
from ..drawing_scope import spec_digest
from ..errors import CadError, CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, SPEC_INVALID
from .station_input import _check
from .step_change import _load

_MAX_BYTES = 128 << 20


def _compare(q, states, shapes, sha, native):
    try:
        result = compare(states, q.parts, shapes, assembly_sha256=sha, native=native)
        return dict(ok=True, input_sha256=spec_digest(q.model_dump(mode="json")), **result)
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def replay(policy, q):
    shapes, size = {}, 0
    for key, part in q.parts.items():
        shapes[key] = _load(policy, part)
        size += len(shapes[key])
        _check(size <= _MAX_BYTES, "split the STEP input set")
    return _compare(q, q.states, shapes, q.assembly_sha256, False)


def _select(report, name, sources):
    _check(report["configuration"] == name and name in report["configurations"], "wrong saved configuration")
    members, unknown, excluded = [], [], []
    selected_files = {p for p, _ in sources}
    basenames = {p.name.casefold() for p in selected_files}
    for row in report["occurrences"]:
        file = Path(row["file"]) if row["file"] else None
        source = file, row["configuration"]
        active = not row["suppressed"]
        if source not in sources:
            if active:
                _check(file and file not in selected_files and file.name.casefold() not in basenames,
                       f"{row['instance']}: unexpected reference")
                excluded.append(row["instance"])
            elif not all(source):
                unknown.append(row["instance"])
            continue
        if active and not row["resolved"]:
            raise CadError(CHECKS_NOT_PASSED, f"{name}: unresolved active component {row['instance']}",
                           details=dict(configuration=name, instance=row["instance"], suppression=row["suppression"]))
        members.append(dict(instance=row["instance"], model=sources[source], pose=row["matrix_mm"],
                            suppressed=row["suppressed"]))
    digest = spec_digest(report)
    state = FitState(name=name, configuration=name, origin="recorded", basis=digest, members=members)
    return state, dict(configuration=name, capture_sha256=digest, top_level=len(report["occurrences"]),
                       outside_active=excluded, unidentified_suppressed=unknown)


def _read(svc, session, adapter, q):
    adapter.require_idle_readback("configuration fit")
    root = svc._native_assembly_source(session, adapter, None, q.assembly.file)
    _check(_sha256(root) == q.assembly.sha256, "saved assembly changed")
    svc.drawing_pool.require_document_headroom(adapter, assembly=True)
    inputs = svc._prepare_native_readback(session, adapter, root)
    allowed = svc._reference_closure(root, inputs.references)
    operation = "reading configuration fit"
    digests = svc._verify_working_native_inputs(adapter, inputs, operation, session=session)
    _check(digests.get(root) == q.assembly.sha256, "assembly changed before readback")
    sources = {}
    for key, part in q.parts.items():
        path = svc._work_file(part.file, session=session)
        ref = path, part.configuration
        _check(ref not in sources and path in allowed and path.suffix.lower() == ".sldprt"
               and path.resolve() == path and digests.get(path) == part.sha256,
               f"{key}: duplicate, unregistered or changed workspace part")
        sources[ref] = key
    names, states, inventory = None, [], []
    for cfg in q.configurations:
        svc.drawing_pool.require_document_headroom(adapter, assembly=True)
        adapter.require_idle_readback(operation)
        report = adapter.read_saved_configuration(root, allowed, configuration=cfg)
        adapter.require_idle_readback(operation)
        if names is None:
            names = sorted(report["configurations"])
        _check(names == sorted(report["configurations"]) and set(q.configurations) <= set(names),
               "saved configuration inventory changed or incomplete")
        state, detail = _select(report, cfg, sources)
        states.append(state)
        inventory.append(detail)
    identified = {m.model for state in states for m in state.members}
    _check(identified == q.parts.keys(), "registered part not identified at the top level in any requested state")
    used = {m.model for state in states for m in state.members if not m.suppressed}
    shapes, size = {}, 0
    with TemporaryDirectory(dir=session.root, prefix=".configuration-") as td:
        for (file, cfg), key in sources.items():
            if key not in used:
                continue
            adapter.require_idle_readback(operation)
            svc.drawing_pool.require_document_headroom(adapter)
            _check(not adapter.saved_model_links(file), f"{key}: dependent part requires separate review")
            target = Path(td)/f"part-{len(shapes)}.step"
            adapter.export_contact_step(file, cfg, target)
            adapter.require_idle_readback(operation)
            _check(target.is_file() and not target.is_symlink() and target.resolve() == target
                   and 0 < target.stat().st_size <= min(32 << 20, _MAX_BYTES-size), f"{key}: invalid STEP export")
            shapes[key] = target.read_bytes()
            size += len(shapes[key])
    svc._verify_working_native_inputs(adapter, inputs, operation, session=session)
    return states, shapes, inventory, names, inputs


def capture(svc, q):
    session = svc._session()
    target = svc._target(session.target_id)
    with target.lock:
        adapter = target.adapter
        _check(session is svc._session() and not session.committed and q.change_id == session.id,
               "expected the active uncommitted change")
        if adapter.cad != "solidworks" or not hasattr(adapter, "read_saved_configuration"):
            raise CadError(CAPABILITY_UNSUPPORTED, "saved SolidWorks configurations required")
        try:
            with adapter.single_project() as pid, adapter.project_memory(pid):
                _check(q.pid == pid, "SolidWorks host changed")
                states, shapes, inventory, names, inputs = _read(svc, session, adapter, q)
            result = _compare(q, states, shapes, q.assembly.sha256, True)
            svc._verify_working_native_inputs(adapter, inputs, "checking configuration fit", session=session)
        except (OSError, ValueError, RuntimeError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"unverified saved configuration: {exc}") from exc
        result.update(pid=pid, change_id=session.id, inventory=inventory, available_configurations=names,
                      registered_parts={k: dict(sha256=v.sha256, configuration=v.configuration)
                                        for k, v in q.parts.items()},
                      readings=[dict(configuration=r["configuration"], origin="saved",
                                     assembly_sha256=q.assembly.sha256, active=r["active_counts"],
                                     evidence=r["basis"]) for r in result["states"]])
        return result
