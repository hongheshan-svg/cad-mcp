"""One local handoff from four service poses to two checked native trial drawings."""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from ..changeset import _sha256
from ..drive_project import DriveProject, POSES
from ..errors import CadError, CAPABILITY_UNSUPPORTED, SPEC_INVALID
from ..ir.resolve import resolve_part
from .checked_build import CheckedBuild, build_checked
from .drawing_pool import DrawingJob
from .drive_summary import face_summary, register_summary
from .station_input import _bytes, _check
from .step_change import _load
from .sw_preflight import preflight
from .thread_review import _source_path


def _json(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON field in drive project")
    return obj


def _request(service, file, digest):
    path = _source_path(service.policy, file, (".json",))
    data = _bytes(path, 2 << 20, digest)
    try:
        return DriveProject.model_validate(json.loads(data, object_pairs_hook=_unique))
    except (ValueError, RecursionError) as exc:
        raise CadError(SPEC_INVALID, f"invalid drive project: {str(exc)[:500]}") from exc


def _verify_inputs(service, file, digest, q):
    _request(service, file, digest)
    reg = q.drive.mechanism
    for ref in (reg.guide, reg.frame, reg.slide, reg.block, reg.pin, q.drive.rod, q.drive.nut,
                *q.surrounding.values()):
        _load(service.policy, ref.part)


def _jobs(data):
    for job in (data["drive"]["job"], data["states"]["zero"]["access"]["job"]):
        yield DrawingJob(part=job["part"], drawing=job["drawing"])


def _queue(service, data, digest):
    jobs = list(_jobs(data))
    report = preflight(service, jobs, None, None, 25.)
    _check(report["status"] == "compiled" and not report["errors"], "SW queue rejected trial geometry")
    drawings = [d for d in report["documents"] if d["kind"] == "drawing"]
    _check(len(drawings) == 2 and all(d["operations"].get("verify_plate_identity") == 1
                                     and d["operations"].get("export") == 1 for d in drawings),
           "missing native verification for a drive review drawing")
    steps = []
    for job in jobs:
        part = resolve_part(job.part)
        size = list(part.bbox.size)
        steps.append(dict(spec=job.part.model_dump(mode="json"),
                          expect=dict(volume_mm3=part.volume_mm3, volume_tol_mm3=.001,
                                      bbox_mm=size, bbox_tol_mm=.001)))
        steps.append(dict(spec=job.drawing.for_ai().model_dump(mode="json"), expect=dict(pdf_pages=1)))
    payload = dict(input_sha256=digest, steps=steps, preflight=report)
    return payload, sha256(_json(payload)).hexdigest()


def _summary(data):
    states = {}
    for key, state in data["states"].items():
        tool = state["access"]
        seat = state.get("pin_seat")
        probes = [probe for path in (tool["side"] or {}).get("paths", []) for probe in path["probes"]]
        states[key] = dict(issues=tool["issues"], angle_deg=tool["slot"]["angle_deg"],
                           preserved=len(state.get("delta", {}).get("preserved", [])),
                           added=len(state.get("delta", {}).get("added", [])),
                           pin_outside_mm3=seat["outside_mm3"] if seat else None,
                           hits=state.get("hits", []),
                           side_obstructions=sorted({k for p in probes for k in p["check"]["blocked"]}))
        if tool["issues"]:
            states[key]["diagnostic"] = face_summary(tool)
    drive = data["drive"]
    return dict(ok=True, status="hold", production_release=False, purchase_authorized=False,
                native_executed=False, assembly_release=False, motion_authorized=False, thread_verified=False,
                issues=data["issues"], states=states, drive=register_summary(drive),
                pending=sorted({v for x in data["states"].values() for v in x["access"]["pending"]}))


def _run(service, file, digest, q, emit):
    from ..learn.drive_project import analyse

    try:
        data = analyse(q, lambda ref: _load(service.policy, ref), emit)
        _verify_inputs(service, file, digest, q)
        result = _summary(data)
        if result["issues"]:
            return result, None
        _check(tuple(data["states"]) == POSES, "incomplete drive review")
        queue, token = _queue(service, data, digest)
        emit("review.json", _json(data))
        emit("queue.json", _json(queue))
        result.update(plan_sha256=token, documents=[d["name"] for d in queue["preflight"]["documents"]],
                      findings=[f for d in queue["preflight"]["documents"] for f in d["findings"]],
                      next_tool="cad_build_drive_project")
        return result, queue
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "offline STEP support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def plan(service, file, digest):
    q = _request(service, file, digest)
    root = service.policy.workspace_root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    destination = root/("drive-review-"+uuid4().hex)
    with TemporaryDirectory(dir=root, prefix=".drive-") as folder:
        stage = Path(folder)
        hashes = {}

        def emit(label, content):
            with (stage/label).open("xb") as stream:
                stream.write(content)
            hashes[label] = sha256(content).hexdigest()

        result, queue = _run(service, file, digest, q, emit)
        if queue:
            _check(hashes["queue.json"] == result["plan_sha256"], "queue changed before publication")
            emit("manifest.json", _json(dict(summary=result, files=hashes)))
            # Compare against the generated bytes, never adopt a replacement
            # discovered by hashing the staging directory for the first time.
            _verify_inputs(service, file, digest, q)
            _check({f.name for f in stage.iterdir()} == hashes.keys()
                   and all(not (stage/name).is_symlink() and (stage/name).is_file()
                           and _sha256(stage/name) == expected for name, expected in hashes.items()),
                   "drive review files changed before publication")
            stage.rename(destination)
            result["folder"] = str(destination)
    return result


def _host(adapter, pid):
    from ..adapters.solidworks.memory import cad_processes
    from ..adapters.solidworks.parallel import _desktop_lock_state
    from ..versioning import sw_version_from_revision

    _check(adapter.cad == "solidworks" and adapter.version == "2024" and adapter.sw is not None
           and pid > 0 and cad_processes() == {pid: "sldworks.exe"}
           and _desktop_lock_state(pid) == "unlocked", "expected a single unlocked, connected SW 2024 host")
    identity = adapter.project_host_identity()
    _check(identity["pid"] == pid and sw_version_from_revision(identity["revision"]) == "2024",
           "native host or revision mismatch")
    return identity


def _matched_labels(labels, printed, count):
    if len(labels) != count or len(printed) != count:
        return False
    # Distinct plan references cannot share a saved dimension in the same view.
    if len({(item.get("view"), item.get("name")) for item in labels}) != count:
        return False
    by_ref = {item["ref"]: item for item in labels}
    if len(by_ref) != count or set(by_ref) != {item["ref"] for item in printed}:
        return False
    for item in printed:
        source = by_ref[item["ref"]]
        if (not source.get("name") or not source.get("text") or not source.get("view")
                or source.get("page") != 1 or item.get("status") != "verified"
                or source["text"] != item.get("printed")
                or any(item.get(k) != source[k] for k in ("name", "view", "page", "anchor_mm"))):
            return False
    return True


def _printed(spec, result, row):
    if spec.kind == "part":
        file = Path(result["file"])
        actual = result["measured"]
        _check(actual.get("source") == "cad" and not file.is_symlink()
               and actual.get("saved_part_sha256") == _sha256(file),
               "missing or stale saved part measurement")
        return
    if spec.kind != "drawing":
        return
    inspection = result.get("drawing_pdf_inspection") or {}
    saved = inspection.get("saved_hole_dimensions") or {}
    if spec.model == "TrialThrustShim":
        diameters = inspection.get("row_diameter_print_checks", [])
        thickness = inspection.get("pitch_print_checks", [])
        _check(len(diameters) == 2 and len(thickness) == 1
               and _matched_labels(saved.get("pitch_labels", []), diameters+thickness, 3),
               "missing saved or printed annular measurements")
        row["annular_dimensions"] = 3
    else:
        _check(spec.model == "FaceSlotGauge" and saved.get("notch")
               and _matched_labels(saved.get("ordinate_labels", []), inspection.get("ordinate_print_checks", []), 5),
               "missing saved or printed notch measurements")
        row["notch"] = saved["notch"]


def _verify_saved_pairs(service, session, adapter, request):
    """While rollback is possible, bind each saved drawing to its measured master."""
    for step in request.steps:
        if step.spec.kind != "part":
            continue
        name = step.spec.name
        drawings = [s.spec for s in request.steps if s.spec.kind == "drawing" and s.spec.model == name]
        _check(len(drawings) == 1, f"{name}: expected one trial drawing")
        part = session.work / (name + adapter.ext["part"])
        drawing_name = service._name_of(drawings[0])
        drawing = session.work / (drawing_name + adapter.ext["drawing"])
        models = service.models[session.id]
        for key, path in ((name, part), (drawing_name, drawing)):
            record = models.get(key)
            _check(record is not None and record.file == path and not record.edited_outside_spec
                   and not record.needs_rebuild and not path.is_symlink() and path.is_file()
                   and record.spec_basis_sha256 == _sha256(path),
                   f"{key}: registered native file changed before publication")
        _check(models[name].measured.get("saved_part_sha256") == models[name].spec_basis_sha256,
               f"{name}: registered part does not match its saved measurement")
        # A search can resolve a stale saved dependency to a same-named peer.
        # Query the unloaded file without SOLIDWORKS search or redirection.
        _check(adapter.saved_reference_paths(drawing, drawing.parent) == {part},
               f"{drawing_name}: saved drawing does not reference exactly its trial part")


def build(service, file, digest, plan_sha256, change_id, pid, rehearse):
    from ..adapters.solidworks.adapter import saved_part_measurements

    session = service._session()
    target = service._target(session.target_id)
    adapter = target.adapter
    with target.lock:
        _check(session is service._session() and session.id == change_id and not session.committed,
               "expected the registered open change")
        host = _host(adapter, pid)
        q = _request(service, file, digest)
        # Never execute a previously saved or edited queue. Recompute from the bound inputs.
        brief, queue = _run(service, file, digest, q, lambda name, data: None)
        _check(queue is not None and brief["plan_sha256"] == plan_sha256, "drive plan changed or withheld")
        request = CheckedBuild(change_id=change_id, steps=queue["steps"], dry_run=False, rehearse=rehearse)

        def check_host():
            _check(target.adapter is adapter and _host(adapter, pid) == host, "drive review host changed")

        def confirm():
            check_host()
            _verify_saved_pairs(service, session, adapter, request)
            _verify_inputs(service, file, digest, q)
            check_host()

        _verify_inputs(service, file, digest, q)
        check_host()
        service.drawing_pool.require_document_headroom(adapter, operation="build")
        with saved_part_measurements(adapter, check_host):
            result = build_checked(service, request, expected_pid=pid, verify_step=_printed, verify_sources=confirm)
        return dict(result, plan_sha256=plan_sha256, production_release=False, purchase_authorized=False,
                    motion_authorized=False, assembly_release=False)
