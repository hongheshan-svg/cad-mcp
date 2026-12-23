"""Prepare and measure a fixed handoff witness in a single change session."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from ..changeset import _sha256
from ..errors import CadError, CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED
from ..handoff_trial import check_pose, measure_pose_gaps, plan_handoff
from ..handoff_pick import evaluate_pick, pick_witness, same_pick_route
from ..handoff_sweep import check_index_witness, index_witness
from ..hex_trial import compare_import
from ..learn.step_pair import _read
from ..learn.step_shoulders import _LIMIT
from .station_input import _bytes, _check, process_line
from .thread_review import _source_path


def _source_bytes(policy, item):
    path = _source_path(policy, item["step"], (".stp", ".step"))
    return _bytes(path, _LIMIT, item["step_sha256"])


def read_socket_catalog(policy, request):
    from ..catalogs.socket import screen_socket_catalog

    path = _source_path(policy, request.file, (".txt",))
    raw = _bytes(path, 128 << 10, request.sha256)
    try:
        return screen_socket_catalog(request, raw)
    except ValueError as exc:
        raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc


def plan(policy, request, trial):
    sockets = None
    if request.board and request.board.receiver_bank and not trial.parallel:
        raise CadError(CHECKS_NOT_PASSED, "receiver bank requires an independent parallel trial")
    if trial.parallel and trial.parallel.catalog:
        catalog = trial.parallel.catalog
        data = _bytes(_source_path(policy, catalog.document, (".pdf",)), 64 << 20, catalog.document_sha256)
        _check(data.startswith(b"%PDF-"), "receiver catalog is not a PDF")
        if catalog.bridge and (mount := catalog.bridge.tray_mount) and mount.catalog:
            from ..catalogs.socket import bind_sockets

            sockets = read_socket_catalog(policy, mount.catalog)
            try:
                bind_sockets(sockets, mount.screws)
            except ValueError as exc:
                raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc
    report = process_line(policy, request)
    try:
        result = plan_handoff(request, trial, report)
        if trial.parallel:
            from ..parallel_cells import plan_cells

            cache = {}

            def load(item):
                key = item["step_sha256"]
                if key not in cache:
                    cache[key] = _read(_source_bytes(policy, item))
                return cache[key]

            selected_rows = []
            planned = plan_cells(request, trial, report, result, load, selected_rows=selected_rows)
            config = trial.parallel.catalog
            if config and config.bridge and config.bridge.capture and "bridge_trial" in planned:
                from ..receiver_bridge import check_bridge

                cap = config.bridge.capture
                bridge = planned["bridge_trial"]
                record = _source_path(policy, cap.structure, (".json",))
                snapshot = json.loads(_bytes(record, 8 << 20, cap.structure_sha256))
                expected = {j["part"]["name"] for j in bridge["jobs"]}
                expected.update(s["name"] for s in bridge.get("standard_parts", []))
                if not isinstance(snapshot, dict) or set(cap.parts) != expected:
                    raise ValueError("invalid bridge capture")
                sources = [(record, cap.structure_sha256)]
                interference = None
                if bool(cap.interference) != bool(bridge.get("standard_parts")):
                    raise ValueError("supply an interference report only and always for a solid screw trial")
                if cap.interference:
                    path = _source_path(policy, cap.interference.file, (".json",))
                    interference = json.loads(_bytes(path, 8 << 20, cap.interference.sha256))
                    sources.append((path, cap.interference.sha256))
                shapes, stock = {}, {}
                for key, part in cap.parts.items():
                    path = _source_path(policy, part.file, (".stp", ".step"))
                    raw = _bytes(path, _LIMIT, part.sha256)
                    shapes[key] = _read(raw)
                    if (key == "BridgeArm" or (config.bridge.tray_mount and key == "StationRest")
                            or (config.bridge.post_screws and key in ("BridgePost", "BridgeShoe"))):
                        stock[key] = raw
                    sources.append((path, part.sha256))
                try:
                    cells = planned["parallel_cells"]
                    from ..bridge_stock import selected_bridge

                    option = cells["options"][cells["selected"]]
                    effective = selected_bridge(config.bridge, option)
                    layout = option["receiver_bank"]["bridge"]
                    stack = None
                    if config.bridge.post_screws:
                        stack = (stock, effective, layout["post_screws"]["selected"])
                    installed = {}
                    check = check_bridge(bridge, cap, snapshot, shapes, load(result["sources"]["Rest"]),
                                         tool_radius_mm=config.bridge.tool_radius_mm, post_stack=stack,
                                         interference=interference, stock_search=config.bridge.stock_search,
                                         tray_mount=layout.get("tray_mount"), installed=installed)
                    if check["matched"] and cap.socket_review:
                        from ..catalogs.socket import review_socket

                        path = _source_path(policy, cap.socket_review.file, (".json",))
                        evidence = json.loads(_bytes(path, 16 << 20, cap.socket_review.sha256))
                        sources.append((path, cap.socket_review.sha256))
                        part, = [p for p in bridge["standard_parts"] if p["name"] == "TrayScrew"]
                        audit = review_socket(sockets, evidence, snapshot["native_sha256"], cap.configuration,
                                              part, check["solids"]["TrayScrew"]["source_mm3"])
                        sources.append((_source_path(policy, audit["drawing"], (".slddrw",)), audit["drawing_sha256"]))
                        check["socket_review"] = audit
                    if check["matched"] and effective.tray_mount and effective.tray_mount.plane_clearance:
                        from ..bridge_path import screen_bridge_path

                        route = screen_bridge_path(installed, selected_rows, load, effective, option)
                        check["installed_path"] = route
                        if route["status"] != "screened":
                            check["issues"].append("installed_path")
                            check["matched"] = False
                    if check["matched"] and config.bridge.flexure:
                        from ..arm_flexure import audit_sections

                        check["sections"] = audit_sections(stock["BridgeArm"], shapes["BridgeArm"],
                                                           effective.flexure, layout)
                except (KeyError, TypeError, IndexError, AttributeError) as exc:
                    raise ValueError("malformed bridge observations") from exc
                for file, digest in snapshot["native_sha256"].items():
                    sources.append((_source_path(policy, file, (".sldasm", ".sldprt")), digest))
                _check(all(_sha256(f) == digest for f, digest in sources), "bridge source changed")
                planned["bridge_check"] = check
                if not check["matched"]:
                    planned.pop("bridge_trial")
                    planned.pop("parallel_drawing")
                    planned["poses"] = {}
                    planned["parallel_cells"]["status"] = "unresolved"
                    planned["parallel_cells"]["issues"].append("bridge_capture")
                    for option in planned["parallel_cells"]["options"]:
                        if bank := option.get("receiver_bank"):
                            bank["eligible"] = []
                            if pair := bank["bridge"].get("post_screws"):
                                pair["selected"] = None
                                pair["issues"].append("bridge_capture")
                            if mount := bank["bridge"].get("tray_mount"):
                                mount["selected"] = None
                                mount["issues"].append("bridge_capture")
                                if mount.get("play", {}).get("selected_process"):
                                    mount["play"] = dict(mount["play"], selected_process=None, status="unresolved",
                                                         issues=[*mount["play"]["issues"], "bridge_capture"])
                            if "selected_stock" in option:
                                option["selected_stock"] = None
                            if "selected_arm" in option:
                                option["selected_arm"] = None
                            bank["issues"].append("bridge_capture")
                            option["issues"].append("bridge_capture")
            if array := trial.parallel.bridge_array:
                from ..bridge_array import plan_array

                if not config or not config.bridge or not config.bridge.capture or not config.bridge.tray_mount:
                    raise ValueError("bridge array requires a captured bridge with mounted rest")
                if planned.get("bridge_check", {}).get("matched"):
                    planned["bridge_array"] = plan_array(array, report, planned, request.board.receiver_bank,
                                                         config.bridge.capture)
                    if array.capture:
                        from ..bridge_array import verify_array

                        observed = array.capture
                        path = _source_path(policy, observed.structure, (".json",))
                        tree = json.loads(_bytes(path, 8 << 20, observed.structure_sha256))
                        build_path = _source_path(policy, observed.build, (".json",))
                        build = json.loads(_bytes(build_path, 8 << 20, observed.build_sha256))
                        sources.append((build_path, observed.build_sha256))
                        try:
                            verification = verify_array(planned["bridge_array"], observed, tree, build,
                                                        config.bridge.capture, snapshot)
                            for file, digest in tree["native_sha256"].items():
                                sources.append((_source_path(policy, file, (".sldasm", ".sldprt")), digest))
                        except (KeyError, TypeError, IndexError, AttributeError) as exc:
                            raise ValueError("malformed receiver array evidence") from exc
                        sources.append((path, observed.structure_sha256))
                        _check(all(_sha256(f) == digest for f, digest in sources), "receiver array source changed")
                        planned["bridge_array"]["verification"] = verification
            if sockets:
                path = _source_path(policy, catalog.bridge.tray_mount.catalog.file, (".txt",))
                _check(_sha256(path) == sockets["sha256"], "socket catalog changed during study")
                if "bridge_trial" in planned:
                    part, = [s for s in planned["bridge_trial"]["standard_parts"] if s["name"] == "TrayScrew"]
                    from ..catalogs.socket import catalog_lot

                    sockets["trial_code"] = part["part_no"]
                    cells = planned["parallel_cells"]
                    bank = cells["options"][cells["selected"]]["receiver_bank"]
                    selected = bank["bridge"]["tray_mount"]["selected"]
                    audit = planned.get("bridge_check", {}).get("socket_review", {})
                    count = len(selected_rows)*request.board.receiver_bank.cells
                    sockets["lot"] = catalog_lot(sockets, selected, part["part_no"], count,
                                                 audit.get("quantity", 2), cad_g=audit.get("cad_g"))
                planned["socket_catalog"] = sockets
            return dict(ok=True, **planned)
        if trial.pick:
            pick_witness(result, lambda item: _read(_source_bytes(policy, item)))
        if trial.trace_index:
            index_witness(result, lambda item: _read(_source_bytes(policy, item)))
        return dict(ok=True, **result)
    except ValueError as exc:
        raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc


def prepare(service, request, trial):
    session = service._session()
    target = service._target(session.target_id)
    adapter = target.adapter
    if not callable(getattr(adapter, "import_step_part", None)):
        raise CadError(CAPABILITY_UNSUPPORTED, "target requires standalone STEP import")
    result = plan(service.policy, request, trial)
    if "parallel_cells" in result and result["parallel_cells"]["status"] != "screened":
        raise CadError(CHECKS_NOT_PASSED, "unresolved parallel cell study", details=result["parallel_cells"])
    if "pick_sweep" in result and result["pick_sweep"]["status"] != "screened":
        raise CadError(CHECKS_NOT_PASSED, "unresolved pickup or receiver path", details=result["pick_sweep"])
    if result.get("index_sweep", {}).get("status", "separated") != "separated":
        raise CadError(CHECKS_NOT_PASSED, "unresolved or insufficient index clearance", details=result["index_sweep"])
    headroom = service.drawing_pool.require_document_headroom
    manifest = session.root / "handoff-witness.json"
    with target.lock, TemporaryDirectory(dir=session.root, prefix=".handoff-") as tmp:
        _check(service._session() is session, "change session switched")
        _check(not manifest.exists() and not manifest.is_symlink(), "already prepared a witness in this change")
        existing = {f.name.casefold() for f in session.work.iterdir()}
        for item in result["sources"].values():
            path = session.work/item["file"]
            if item["reuse_sha256"]:
                _check(path.is_file() and not path.is_symlink() and path.resolve().parent == session.work.resolve()
                       and _sha256(path) == item["reuse_sha256"], "native reuse mismatch: "+path.name)
            else:
                _check(path.name.casefold() not in existing, "trial name in use: "+path.name)
        for role, item in result["sources"].items():
            path = session.work/item["file"]
            raw = _source_bytes(service.policy, item)
            dest = path if item["reuse_sha256"] else Path(tmp)/path.name
            if not item["reuse_sha256"]:
                step = dest.with_suffix(".step")
                step.write_bytes(raw)
                props = dict(PartNo=item["part_no"], Description=item["title"], Material=trial.trial_material,
                             CADMCP_SourceSHA256=item["step_sha256"], DrawnBy="AI")
                headroom(adapter, operation="build")
                adapter.import_step_part(step, dest, props)
            digest = _sha256(dest)
            headroom(adapter)
            info = adapter.read_component_source(dest, "file:"+dest.name)
            if not item["reuse_sha256"]:
                _check((info.part_no, info.title, info.material) ==
                       (item["part_no"], item["title"], trial.trial_material), "import metadata mismatch")
            back = Path(tmp)/(role+".reopened.step")
            headroom(adapter)
            adapter.export_contact_step(dest, info.native_configuration, back)
            comparison = compare_import(_read(raw), _read(back.read_bytes()))
            if not comparison["matched"]:
                raise CadError(CHECKS_NOT_PASSED, "witness solid differs after reopening: "+role, details=comparison)
            _check(_sha256(dest) == digest and (not item["reuse_sha256"] or digest == item["reuse_sha256"]),
                   "native model changed during verification")
            item.update(native_sha256=digest, configuration=info.native_configuration, comparison=comparison,
                        part_no=info.part_no, title=info.title, material=info.material)
        created = []
        try:
            _check(service._session() is session, "change session switched")
            for item in result["sources"].values():
                path = session.work/item["file"]
                if not item["reuse_sha256"]:
                    with path.open("xb") as stream:
                        created.append(path)
                        stream.write((Path(tmp)/path.name).read_bytes())
                _check(_sha256(path) == item["native_sha256"], "witness component changed")
            with manifest.open("x", encoding="utf8") as stream:
                created.append(manifest)
                json.dump(result, stream, ensure_ascii=False, allow_nan=False)
            result["manifest_sha256"] = _sha256(manifest)
            session.log("prepare_handoff_assembly", {"active": trial.station},
                        {"manifest_sha256": result["manifest_sha256"]})
        except Exception:
            for file in created:
                file.unlink(missing_ok=True)
            raise
    return result


def verify(service, phase, manifest_sha256):
    session = service._session()
    target = service._target(session.target_id)
    with target.lock:
        _check(service._session() is session, "change session switched")
        manifest = session.root / "handoff-witness.json"
        _check(manifest.is_file() and not manifest.is_symlink(), "no prepared handoff")
        trial = json.loads(_bytes(manifest, 8 << 20, manifest_sha256))
        _check(phase in trial["poses"], "requested pose was not prepared")
        assembly = trial["poses"][phase]
        file = assembly["name"]+".SLDASM"
        model = service._get(assembly["name"])
        _check(model.kind == "assembly" and model.spec.model_dump(mode="json") == assembly,
               "build the corresponding prepared assembly first")
        headroom = service.drawing_pool.require_document_headroom
        headroom(target.adapter, assembly=True)
        snapshot = service.read_assembly_structure(file)
        headroom(target.adapter, assembly=True)
        clash = service.interference(file=file)
        try:
            result = check_pose(assembly, trial["sources"], snapshot, clash, session.work/file)
            if result["matched"]:
                def load(item):
                    return _read(_source_bytes(service.policy, item))

                if phase == "parallel":
                    from ..parallel_cells import verify_cells

                    result["parallel_cells"] = verify_cells(trial, snapshot, result["occurrences"], load)
                    if not result["parallel_cells"]["matched"]:
                        result["matched"] = False
                        result["issues"].append("parallel_cells")
                else:
                    result["gaps"] = measure_pose_gaps(trial, phase, snapshot, result["occurrences"], load)
                if phase in ("released", "withdrawn"):
                    locations = {v["path"][0]: v["matrix_mm"] for v in snapshot["locations"]}
                    measured = {k: locations[v] for k, v in result["occurrences"].items()}
                    if phase == "withdrawn":
                        from ..handoff_pick import release_frames
                        measured = release_frames(trial, measured)
                    replay = result["pick_sweep"] = evaluate_pick(trial, load, measured)
                    replay["matched"] = same_pick_route(trial["pick_sweep"], replay)
                    if not replay["matched"]:
                        result["matched"] = False
                        result["issues"].append("pick_sweep")
                if phase == "nearest":
                    result["index_sweep"] = check_index_witness(trial, snapshot, result["occurrences"], load)
                    if not result["index_sweep"]["matched"]:
                        result["matched"] = False
                        result["issues"].append("index_sweep")
        except (TypeError, KeyError, ValueError) as exc:
            raise CadError(CHECKS_NOT_PASSED, "invalid witness readback: "+str(exc)) from exc
        return dict(ok=True, phase=phase, **result, structure=snapshot, interference=clash)
