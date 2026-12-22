"""Read a checked drawing set in the active workspace, one saved drawing at a time."""
import json
from pathlib import Path

from ..changeset import _sha256
from ..drawing_views import check_sheet, compare_positions, view_plan
from ..drawing_review import pending_native_drawings
from ..errors import CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, CadError
from ..pdf_delivery import compare_drawing_pdf
from .drawing_set import check_drawing_set
from .station_input import _bytes, _check
from .thread_review import _source_path


def check_drawing_views(service, request):
    session = service._session()
    target = service._target(session.target_id)
    adapter = target.adapter
    if not callable(getattr(adapter, "read_drawing_views", None)):
        raise CadError(CAPABILITY_UNSUPPORTED, f"{adapter.cad} cannot read native drawing configurations")
    from ..drawing_tree import DrawingTree

    tree = isinstance(request, DrawingTree)
    if tree:
        _check(request.reprint is not None, "expected a complete tree reprint in the active workspace")
        report = check_drawing_set(service.policy, request, for_views=True)
    else:
        report, structure = check_drawing_set(service.policy, request, for_views=True)
    with target.lock:
        try:
            with adapter.single_project() as pid, adapter.project_memory(pid):
                try:
                    if tree:
                        return _read_tree(service, session, adapter, report, request)
                    return _read(service, session, adapter, report, structure)
                finally:
                    adapter.release_project_references(pid)
        except (KeyError, IndexError, AttributeError, OSError, ValueError, TypeError, OverflowError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"drawing view evidence mismatch: {exc}") from exc


def _check_dependencies(inputs, path, model, expected, reviewed):
    # SW can resolve a copied drawing locally but retain the absolute original in its saved records.
    # Keep this distinct from what the opened views actually load.
    external = inputs.external.digests
    _check(inputs.native_sha256 == expected and all(
        reviewed.get(file) == digest == expected.get(file.name) for file, digest in external.items()
    ), f"{path.name}: unexpected native dependencies")
    direct = inputs.references[path]
    _check(model in direct and all(ref in external and ref.name == model.name for ref in direct - {model}),
           f"{path.name}: drawing points to a different model")
    return sorted(map(str, external))


def _workspace_files(service, session, reviewed):
    actual = {}
    for name, digest in reviewed.items():
        path = service._work_file(name, session=session)
        _check(path == session.work / name, f"unexpected workspace path: {name}")
        current = _sha256(path)
        if current != digest:
            _check(path.suffix.lower() in (".sldasm", ".slddrw") and session.reference_map
                   and session.initial_rebindings.get(name) == (digest, current)
                   and _sha256(session.src / name) == digest, f"workspace file changed: {name}")
        actual[name] = current
    return actual


def _read(service, session, adapter, report, structure):
    original, plan = view_plan(report, structure)
    files = _workspace_files(service, session, original)
    rebound = {name: digest for name, digest in original.items() if files[name] != digest}
    work = session.work
    sheets = []
    parts = {work / Path(r["model"]).name for r in report["coverage"]}
    for i, item in enumerate(plan):
        assembly = i == 0
        path = work / item["drawing"]
        model = work / item["model"]
        adapter.require_idle_readback()
        service.drawing_pool.require_document_headroom(adapter, assembly=assembly)
        adapter.require_idle_readback()
        inputs = service._prepare_native_readback(session, adapter, path)
        components = parts if assembly else set()
        expected = {p.name: files[p.name] for p in {path, model} | components}
        reviewed = ({Path(f): h for f, h in structure["native_sha256"].items()} if assembly
                    else {Path(item["reviewed_model"]): files[model.name]})
        saved = _check_dependencies(inputs, path, model, expected, reviewed)
        _check(not (rebound and saved), f"{path.name}: external references remain after rebinding")
        operation = f"checking view configurations in {path.name}"
        service._verify_working_native_inputs(adapter, inputs, operation, session=session)
        if assembly:
            # A drawing can mark its referenced assembly dirty in memory. Require a separate,
            # clean cold open and compare BOTH sets of poses to the reviewed assembly.
            cold = adapter.read_assembly_structure(model, components)
            occurrences = compare_positions(structure, cold, work)
            service._verify_working_native_inputs(adapter, inputs, operation, session=session)
            service.drawing_pool.require_document_headroom(adapter, assembly=True)
        result = adapter.read_drawing_views(path, model, components)
        service._verify_working_native_inputs(adapter, inputs, operation, session=session)
        sheets.append(dict(check_sheet(item, result, work), saved_external_references=saved,
                           drawing_save_flag=result["drawing_save_flag"]))
        if assembly:
            compare_positions(structure, result["structure"], work)
    _check(_workspace_files(service, session, original) == files, "drawing set changed during view check")
    return dict(status="hold", basis=report["basis"], production_release=False, purchase_authorized=False,
                assembly_view_configuration_verified=True, configuration_on_part_sheet_verified=len(plan) > 1,
                saved_reference_review_required=any(s["saved_external_references"] for s in sheets),
                rebound_from_sha256=rebound, new_print_review_required=bool(rebound),
                save_flag_review_required=any(s["drawing_save_flag"] or any(v["model_save_flag"] for v in s["views"])
                                              for s in sheets),
                occurrences=occurrences, sheets=sheets, view_count=sum(len(s["views"]) for s in sheets),
                native_sha256=files, scope_review=[r["part_no"] for r in report["coverage"]
                                                   if r["status"] == "scope_review"])


def _read_tree(service, session, adapter, report, request):
    from ..drawing_tree import check_loaded_tree, tree_view_plan

    work = session.work
    structures = {}
    for name, ref in request.reprint.structures.items():
        path = _source_path(service.policy, ref.file, (".json",))
        structures[name] = json.loads(_bytes(path, 32 << 20, ref.sha256))
    plan = tree_view_plan(report, work)
    checked, files = [], {}
    for item in plan:
        model = work / item["model"]
        path = work / item["drawing"]
        structure = structures.get(model.name)
        refs = (structure["native_sha256"] if structure else {str(model): item["model_sha256"]})
        expected = {Path(f).name: h for f, h in refs.items()}
        expected[path.name] = item["drawing_sha256"]
        _check(all(Path(f).parent == work for f in refs) and len(expected) == len(refs)+1
               and expected[model.name] == item["model_sha256"], "unexpected native drawing graph")
        files.update(expected)
        service.drawing_pool.require_document_headroom(adapter, assembly=bool(structure))
        adapter.require_idle_readback()
        inputs = service._prepare_native_readback(session, adapter, path)
        _check(not _check_dependencies(inputs, path, model, expected, {}), "external references remain")
        operation = f"checking nested drawing views in {path.name}"
        service._verify_working_native_inputs(adapter, inputs, operation, session=session)
        components = {Path(f) for f in refs} - {model}
        if structure:
            cold = adapter.read_assembly_structure(model, components)
            check_loaded_tree(structure, cold)
            service._verify_working_native_inputs(adapter, inputs, operation, session=session)
            service.drawing_pool.require_document_headroom(adapter, assembly=True)
        result = adapter.read_drawing_views(path, model, components)
        service._verify_working_native_inputs(adapter, inputs, operation, session=session)
        checked.append(dict(check_sheet(item, result, work), drawing_save_flag=result["drawing_save_flag"]))
        if structure:
            check_loaded_tree(structure, result["structure"])
            checked[-1]["subassembly_save_flags"] = result["structure"].get("subassembly_save_flags", [])
    _check(_workspace_files(service, session, files) == files, "tree files changed during view checks")
    report.update(sheets=checked, view_count=sum(len(s["views"]) for s in checked),
                  assembly_view_configuration_verified=True,
                  configuration_on_part_sheet_verified=len(checked) > len(structures),
                  save_flag_review_required=any(s["drawing_save_flag"] or s.get("subassembly_save_flags")
                                                or any(v["model_save_flag"] for v in s["views"]) for s in checked))
    return report


def check_rebound_prints(policy, request, views, reprint):
    def load(record):
        path = _source_path(policy, record.file, (".json",))
        return path.parent, json.loads(_bytes(path, 32 << 20, record.sha256))

    def verify(path, digest):
        file = _source_path(policy, str(path), (".sldprt", ".sldasm", ".slddrw", ".pdf"))
        _check(file == path and _sha256(file) == digest, f"changed review input: {path.name}")

    report, structure = check_drawing_set(policy, request, for_views=True)
    try:
        _, capture = load(views)
        folder, evidence = load(reprint)
        return _compare(report, structure, capture, folder, evidence, verify)
    except (KeyError, IndexError, AttributeError, OSError, ValueError, TypeError, OverflowError) as exc:
        raise CadError(CHECKS_NOT_PASSED, f"rebound PDF evidence mismatch: {exc}") from exc


def _compare(report, structure, capture, folder, evidence, verify):
    original, plan = view_plan(report, structure)
    files = capture["native_sha256"]
    changed = {k: v for k, v in original.items() if files[k] != v}
    _check(capture["ok"] is True and capture["assembly_view_configuration_verified"] is True
           and capture["view_count"] == sum(len(s["views"]) for s in plan)
           and capture["occurrences"] == len(structure["locations"])
           and capture["configuration_on_part_sheet_verified"] is (len(plan) > 1)
           and capture["saved_reference_review_required"] is False and original.keys() == files.keys()
           and changed and changed == capture["rebound_from_sha256"]
           and all(Path(k).suffix.lower() in (".sldasm", ".slddrw") for k in changed),
           "expected a complete rebound view readback with no external references")
    drawings = evidence["drawings"]
    pending = set(pending_native_drawings(drawings)) | set(evidence["pending_native_drawings"])
    workspace, = {Path(d["file"]).parent for d in drawings}
    by_file = {Path(d["file"]).name: d for d in drawings}
    _check(len(by_file) == len(drawings) == len(plan), "reprint must cover exactly the selected sheets")
    for name, digest in files.items():
        verify(workspace / name, digest)
    originals = {report["assembly"]["native_drawing"]: report["assembly"]["reviewed_pdf"]}
    originals.update({r["matches"][0]["native_drawing"]: r["matches"][0]["reviewed_pdf"]
                      for r in report["coverage"] if r["status"] == "linked"})
    parts = {Path(r["model"]).name for r in report["coverage"]}
    result = []
    for i, (item, saved) in enumerate(zip(plan, capture["sheets"], strict=True)):
        name, model = item["drawing"], item["model"]
        _check(not saved["saved_external_references"] and all(saved[k] == v for k, v in item.items() if k != "views"),
               f"{name}: view readback belongs to a different drawing")
        check_sheet(item, saved, workspace)
        record = by_file[name]
        native, pdf = record["native"], record["pdf"]
        digests = {str(workspace / f): files[f] for f in ({name, model} | (parts if i == 0 else set()))}
        graph = {str(workspace / name): [str(workspace / model)]}
        if i == 0:
            graph[str(workspace / model)] = sorted(str(workspace / part) for part in parts)
        _check(native["status"] == pdf["status"] == "verified" and native["dangling_annotations"] == []
               and native["dangling"] == 0 and pdf["drawing_file"] == record["file"]
               and pdf["native_sheet_layout_verified"] is True and pdf["native_page_count_verified"] is True
               and native["native_sha256"] == pdf["native_sha256"] == digests
               and native["external_native_sha256"] == pdf["external_native_sha256"] == {}
               and pdf["loaded_native_references"] == graph and pdf["page_count"] == 1,
               f"{name}: reprinted drawing or loaded references changed")
        old = Path(originals[name])
        new = folder / pdf["file"]
        _check(new.parent == folder and new.name == pdf["file"] and new.suffix.lower() == ".pdf",
               f"{name}: expected a sibling PDF")
        verify(new, pdf["sha256"])
        comparison = compare_drawing_pdf(old, new, solidworks_replay=True)
        verify(old, item["reviewed_pdf_sha256"])
        verify(new, pdf["sha256"])
        result.append(dict(drawing=name, before_sha256=item["reviewed_pdf_sha256"], after_sha256=pdf["sha256"],
                           pending=item["pending"], pending_native_review=record["file"] in pending,
                           leader_conflicts=[issue for page in pdf.get("balloon_frame_print_checks", [])
                                             for issue in page.get("leader_conflicts", [])], **comparison))
    return dict(status="hold", production_release=False, purchase_authorized=False, sheets=result,
                pending_native_drawings=sorted(pending),
                save_flag_review_required=capture["save_flag_review_required"],
                scope_review=[r["part_no"] for r in report["coverage"] if r["status"] == "scope_review"])
