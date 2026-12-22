import json
import math
import shutil
from pathlib import Path, PureWindowsPath

import anyio
import httpx
import pytest
from PIL import Image, ImageDraw

from cadmcp.authoring import author_submission
from cadmcp.bom_export import write_xlsx
from cadmcp.changeset import _sha256
from cadmcp.commercial_evidence import (PROJECT_PARAMETERS, archive_file_hashes, capture_restored_work, collect_portable_evidence,
                                        copy_project_parameter_files, copy_verified_project_parameter_files, main,
                                        verify_portable_evidence, verify_portable_replay)
from cadmcp.errors import CadError
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.ir.plate_revision import HoleMove, move_plate_holes
from cadmcp.ir.resolve import resolve_part
from cadmcp.pdf_delivery import inspect_drawing_pdf
from cadmcp.release import _reachable_documents, assembly_bom_filename
from fake_pdf import drawing_pdf_bytes, drawing_pdf_views
from scripts.win.accept_commercial import (ROOT, fixture, hollow_shaft_fixture, read_authored_submission, read_submission,
                                           verify_submitted_build)
from scripts.win.replay_portable_delivery import replay


def _write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return _sha256(path)


def _plate_pdf(path, right_y):
    scale = 144 / 25.4
    page = Image.new("RGB", (round(210 * scale), round(297 * scale)), "white")
    draw = ImageDraw.Draw(page)

    def at(x, y):
        return round((105 + x) * scale), round((297 - 170 - y) * scale)

    draw.rectangle((*at(-40, 25), *at(40, -25)), outline="black", width=2)
    for x, y in ((-25, 0), (25, right_y)):
        draw.ellipse((*at(x - 3.5, y + 3.5), *at(x + 3.5, y - 3.5)), outline="black", width=2)
    page.save(path, format="PDF", resolution=144)


def _specs():
    plate, pad, assembly = fixture("offline")
    shaft = hollow_shaft_fixture("offline")
    plate["parameters"]["Thickness"] = 12
    assembly["parameters"]["Seat"] = -6
    shaft["parameters"]["SeatLength"] = 22
    models = [PartSpec.model_validate(raw) for raw in (plate, pad, shaft)] + [AssemblySpec.model_validate(assembly)]
    return {**{spec.name: spec for spec in models}, **{f"{spec.name}_DRW": DrawingSpec(model=spec.name) for spec in models}}


def _archive(source, revision, cad, specs, a_delivery, fault):
    source.mkdir(parents=True)
    index = "ABC".index(revision) + 1
    entries = [{"rev": label, "date": "2026-11-30", "description": label, "by": "QA"} for label in "ABC"[:index]]
    suffixes = ({"part": ".SLDPRT", "assembly": ".SLDASM", "drawing": ".SLDDRW"} if cad == "solidworks"
                else {"part": f".prt.{index}", "assembly": f".asm.{index}", "drawing": f".drw.{index}"})
    published = {name: name + suffixes[spec.kind] for name, spec in specs.items()}
    spec_hashes, digests, refs, native_files, native_readback = {}, {}, {}, [], {}
    plate = next(name for name, spec in specs.items() if getattr(spec, "part_no", None) == "ACP-01")
    pad = next(name for name, spec in specs.items() if getattr(spec, "part_no", None) == "ACP-02")
    assembly = next(name for name, spec in specs.items() if spec.kind == "assembly")
    windows = PureWindowsPath(f"D:/acceptance/releases/Offline/{revision}")
    for name, spec in specs.items():
        file = published[name]
        record = {"name": name, "kind": spec.kind, "path": str(windows / file)}
        (source / file).write_text(f"{name} {revision}", encoding="utf-8")
        digests[file] = record["sha256"] = _sha256(source / file)
        attributes = {}
        children = []
        if spec.kind == "assembly":
            children = [published[plate], published[pad]]
        elif spec.kind == "drawing":
            title = dict(spec.title_block, revision=revision)
            if not title.get("designer"):
                title["designer"] = "QA"
            spec = spec.model_copy(update={"title_block": title, "revisions": entries})
            children = [published[spec.model]]
            view = {"type": "top", "origin_on_sheet": [105, 170], "size_mm": [80, 50], "scale": 1}
            record.update(sheet_size_mm=[210, 297], planned_views=[view])
            attributes = {"revision": revision, "view_count": 1}
        specfile = f"{name}.spec.json"
        spec_hashes[specfile] = _write_json(source / specfile, spec.model_dump(mode="json"))
        native_files.append(record)
        native_readback[name] = {"file": record["path"], "kind": spec.kind, "source": "cad", "unresolved_references": [],
                                 "references": [str(windows / child) for child in children], **attributes}
        refs[file] = {"internal": sorted(children), "external": []}

    graph = {file: row["internal"] for file, row in refs.items()}
    pdfs = {}
    precision_drawings = []
    for record in native_files:
        if record["kind"] != "drawing":
            continue
        name = record["name"]
        pdfs[name] = f"{name}.pdf"
        path = source / pdfs[name]
        if specs[name].model == plate:
            right_y = {"A": 0, "B": 5, "C": -5}[revision] if fault != "old_print" else {"A": 0, "B": 0, "C": 5}[revision]
            _plate_pdf(path, right_y)
        else:
            path.write_bytes(drawing_pdf_views(record["sheet_size_mm"], record["planned_views"]))
        drawing = published[name]
        proof = {"file": path.name, "sha256": _sha256(path)}
        projection = "third_angle" if fault == "projection_metadata" and revision == "B" else specs[name].projection
        refs[drawing].update(drawing_pdf=proof, drawing_pdf_inspection={"page_count": 1, "planned_size_mm": record["sheet_size_mm"],
                               "planned_projection": projection,
                               "printed_views": [{"view": "top"}], "planned_views": record["planned_views"]},
                             archived_pdf_verification={"rendered_pages_match": True, "archived_pdf_sha256": proof["sha256"],
                               "native_drawing_sha256": digests[drawing], "page_count": 1},
                             drawing_regeneration_verification={"native_content_match": True, "rendered_pages_match": True,
                               "page_count": 1, "archived_pdf_sha256": proof["sha256"], "external_native_sha256": {},
                               "native_sha256": {key: digests[key] for key in _reachable_documents(drawing, graph)}})
        size = record["sheet_size_mm"]
        outline = [65, 145, 145, 195] if fault != "native_layout" or revision != "B" else [180, 145, 260, 195]
        refs[drawing]["native_drawing_layout"] = {"sheet_size_mm": size, "planned_size_mm": size,
            "planned_projection": projection, "projection": "third_angle" if fault == "native_projection" and revision == "B" else projection,
            "views": [{"name": "V_TOP", "outline_mm": outline}], "external_native_sha256": {},
            "native_sha256": refs[drawing]["drawing_regeneration_verification"]["native_sha256"]}
        if specs[name].model == plate:
            ids = ["Frame1", "DatumA", "Ra1"] if cad == "solidworks" else [1, 2, 3]
            annotations = [{"id": identifier, "sheet": 1, "view": "top", "view_id": 1, "owner": name, "references": 1,
                            "dangling": False, "targets": [f"edge-{index}"]} for index, identifier in enumerate(ids)]
            frame = {"type": "parallelism", "value_mm": .02, "diameter": False, "datums": ["A"]}
            refs[drawing]["drawing_tolerance_verification"] = {
                "expected_frames": [{**frame, "attached": True}], "expected_datum_labels": ["A"],
                "expected_surface_finishes": [{"ra_um": 1.6, "attached": True}],
                "native_frames": [{**annotations[0], "kind": "gtol", "tolerance": frame, "content": {"frame": 1}}],
                "datum_tags": [{**annotations[1], "kind": "datum", "content": {"label": "A"}}],
                "surface_finishes": [{**annotations[2], "kind": "surface_finish", "content": {"roughness_text": "Ra 1.6"}}],
                "spec_sha256": {f"{owner}.spec.json": spec_hashes[f"{owner}.spec.json"] for owner in (plate, name)},
                "native_sha256": {file: digests[file] for file in (drawing, published[plate])}, "external_native_sha256": {},
            }
            precision_drawings.append(drawing)
    drawing = published[f"{assembly}_DRW"]
    workbook = source / assembly_bom_filename(drawing)
    workbook.parent.mkdir()
    rows = [{"item": i, "part_no": specs[name].part_no, "qty": 1, "file": published[name],
             "title": specs[name].title, "material": specs[name].material} for i, name in enumerate((plate, pad), 1)]
    write_xlsx(workbook, [("多级BOM", [["序号", "图号/编码", "", "", "", "", "数量"], ["", "ACP-00", "", "", "", "", 1],
                                      *[[row["item"], row["part_no"], "", "", "", "", row["qty"]] for row in rows]])])
    bom = {"assembly": published[assembly], "configuration": None, "rows": rows, "external_native_sha256": {},
           "native_sha256": {file: digests[file] for file in _reachable_documents(drawing, graph)},
           "workbook": {"file": workbook.relative_to(source).as_posix(), "sha256": _sha256(workbook)}}
    if fault == "sparse_part_records":
        del refs[published[pad]]
    gates = dict.fromkeys(("has_models", "regen_ok", "rules_no_error", "drawings_no_error", "edits_ok"), True)
    manifest = {"project": "Offline", "revision": revision, "target": "worker", "gates": gates,
                "revision_history": entries, "models": [{"name": name, "kind": spec.kind, "regen": "ok"} for name, spec in specs.items()],
                "published_files": published, "native_only_models": [], "specs_reusable": True,
                "native_sha256": digests, "spec_sha256": spec_hashes, "release_references": refs, "published_pdfs": pdfs,
                "regenerated_drawings": sorted(published[name] for name in pdfs), "assembly_bom_verifications": {drawing: bom},
                "verified_tolerance_drawings": precision_drawings}
    if a_delivery is not None:
        manifest.update(base_revision="A", base_delivery={"archive_manifest_sha256": a_delivery["archive_manifest_sha256"],
                                                            "delivery_report_sha256": a_delivery["receive_report_sha256"]})
    layouts = sorted(published[name] for name in pdfs)
    manifest["verified_native_drawing_layouts"] = layouts
    digest = _write_json(source / "change_report.json", manifest)
    return manifest, digest, {"release": str(source), "native_files": native_files, "native_readback": native_readback,
                              "verified_native_drawing_layouts": layouts}


def _deliveries(sources, output, stage, manifest, archive_hash, cad):
    archive = sources / "archive"
    reports = output / "delivery"
    reports.mkdir(parents=True)
    all_hashes = archive_file_hashes(manifest)
    sent = None
    for mode in ("sent", "received"):
        destination = sources / mode
        records = {}
        kinds = {manifest["published_files"][row["name"]]: row["kind"] for row in stage["native_files"]}
        drawing = next(file for file, kind in kinds.items() if kind == "drawing")
        for file, digest in all_hashes.items():
            target = destination / file
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile((archive if sent is None else sources / "sent") / file, target)
            if file == drawing:
                with target.open("ab") as stream:
                    stream.write(mode.encode())
            records[file] = {"archive_sha256": digest, "sha256": _sha256(target)}
            if sent is not None:
                records[file]["received_sha256"] = sent[file]["sha256"]
            if file in kinds:
                kind = kinds[file]
                records[file].update(kind=kind, references=manifest["release_references"].get(file, {}).get("internal", []),
                                     native_readback={"kind": kind}, rewritten_references=int(file == drawing))
        prints = {}
        for file, row in manifest["release_references"].items():
            if "drawing_pdf" in row:
                inputs = row["drawing_regeneration_verification"]["native_sha256"]
                prints[file] = {"pdf": row["drawing_pdf"], "page_count": 1, "rendered_pages_match": True,
                                "native_sha256": {name: records[name]["sha256"] for name in inputs}}
        boms = {owner: {**row, "native_sha256": {name: records[name]["sha256"] for name in row["native_sha256"]}}
                for owner, row in manifest["assembly_bom_verifications"].items()}
        receipt = {"schema_version": 1, "project": manifest["project"], "revision": manifest["revision"], "cad": cad,
                   "target_version": "2024" if cad == "solidworks" else "10.0",
                   "archive_manifest_sha256": archive_hash, "files": records, "drawing_print_verifications": prints,
                   "assembly_bom_verifications": boms}
        receipt["verified_tolerance_drawings"] = manifest["verified_tolerance_drawings"]
        receipt["drawing_tolerance_verifications"] = {}
        for name in receipt["verified_tolerance_drawings"]:
            proof = manifest["release_references"][name]["drawing_tolerance_verification"]
            receipt["drawing_tolerance_verifications"][name] = {
                **proof, "archive_native_sha256": proof["native_sha256"], "archive_attachment_targets": 3,
                "verified_attachment_targets": 3, "native_sha256": {file: records[file]["sha256"] for file in proof["native_sha256"]},
            }
        if files := manifest.get("verified_drawing_dimensions"):
            receipt["drawing_dimension_verifications"] = {}
            for file in files:
                proof = manifest["release_references"][file]["drawing_dimension_verification"]
                receipt["drawing_dimension_verifications"][file] = {**proof, "native_sha256": {name: records[name]["sha256"]
                                                                                             for name in proof["native_sha256"]}}
        if sent is not None:
            receipt["source_delivery_report_sha256"] = sent_digest
        digest = _write_json(destination / "delivery_report.json", receipt)
        shutil.copyfile(destination / "delivery_report.json", reports / ("pack.json" if sent is None else "receive.json"))
        if sent is None:
            sent, sent_digest = records, digest
    return {"transferred_directory": str(sources / "sent"), "received_directory": str(sources / "received"),
            "archive_manifest_sha256": archive_hash, "receive_report_sha256": digest,
            "pack_report": "delivery/pack.json", "receive_report": "delivery/receive.json"}


def _intake(tmp_path, output, cad, source):
    plate, pad, assembly = fixture("offline")
    models = {"plate": plate, "pad": pad, "assembly": assembly, "shaft": hollow_shaft_fixture("offline")}
    drawings = {role: {"model": spec["name"], "title_block": {"designer": "Reviewer"}, "broken_view": role != "assembly"}
                for role, spec in models.items()}
    raw = json.dumps({**models, "drawings": drawings}, ensure_ascii=False)
    report = {"steps": [], "submitted_builds": {}}
    output.mkdir()
    if source == "model":
        brief = (ROOT / "docs" / "COMMERCIAL_BRIEF.md").read_text(encoding="utf-8")
        replies = iter(("{}", raw))

        def complete(_):
            text = next(replies)
            return httpx.Response(200, json={"id": "recorded-draft", "model": "reported-model",
                                            "choices": [{"finish_reason": "stop", "message": {"content": text}}]})

        with httpx.Client(transport=httpx.MockTransport(complete)) as client:
            origin = tmp_path / "original-model-run"
            author_submission(brief, cad=cad, model="requested-model", base_url="http://localhost/v1", output=origin, client=client)
        submission = read_authored_submission(origin, output, report)
        shutil.rmtree(origin)
    else:
        path = tmp_path / "customer-submission.json"
        path.write_text(raw, encoding="utf-8")
        submission = read_submission(path, output, report)
        path.unlink()

    suffixes = {"part": ".SLDPRT", "assembly": ".SLDASM", "drawing": ".SLDDRW"} if cad == "solidworks" else {
        "part": ".prt.1", "assembly": ".asm.1", "drawing": ".drw.1"}
    workspace = tmp_path / "intake-cad-workspace"
    work = workspace / "work"
    work.mkdir(parents=True)
    report["workspace"] = str(workspace)
    initial = {}

    async def record_initial_builds():
        for name, spec in submission.documents().items():
            full_length = cad == "creo" and isinstance(spec, DrawingSpec) and spec.model != submission.assembly.name
            registered = spec.model_copy(update={"broken_view": False}) if full_length else spec
            initial[name] = registered
            native = work / f"{name}{suffixes[spec.kind]}"
            native.write_bytes(f"initial {cad} {name}".encode())
            _write_json(work / f"{name}.spec.json", registered.model_dump(mode="json"))
            built = {"ok": True, "name": name, "kind": spec.kind, "file": str(native), "regen": {"status": "ok"},
                     "rules": {"passed": True}}
            report["steps"].append({"tool": f"cad_build_{spec.kind}", "args": {"spec": spec.model_dump(mode="json")}, "result": built})

            async def get_model(tool, **args):
                current = {**built, "spec": registered.model_dump(mode="json")}
                report["steps"].append({"tool": tool, "args": args, "result": current})
                return current

            report["submitted_builds"][name] = await verify_submitted_build(get_model, work, output, built, spec, force_full_length=full_length)

    anyio.run(record_initial_builds)
    shutil.rmtree(workspace)
    for model, parameter, value in ((submission.plate, "Thickness", 12.0), (submission.shaft, "SeatLength", 22.0),
                                    (submission.assembly, "Seat", -6.0)):
        initial[model.name] = model.model_copy(update={"parameters": {**model.parameters, parameter: value}})
    return report, initial


def _released_spec_proofs(stage, manifest, specs, previous):
    revision = manifest["revision"]
    stage["released_specifications"] = {
        name: {"kind": spec.kind, "file": f"specifications/{revision}/{name}.spec.json",
               "sha256": manifest["spec_sha256"][f"{name}.spec.json"], "previous_sha256": previous[name]["sha256"]}
        for name, spec in specs.items()
    }


def _project_batch(output, workspace, archive, manifest, specs, report, *, pdf_checks=False, dimension_checks=False):
    work = workspace / "work"
    work.mkdir(parents=True)
    remote = PureWindowsPath("D:/acceptance/project/workspace")
    report["workspace"] = str(remote)
    names = {spec.part_no: name for name, spec in specs.items() if not isinstance(spec, DrawingSpec)}
    assembly, shaft = names["ACP-00"], names["ACP-03"]
    drawings = [f"{assembly}_DRW", f"{shaft}_DRW"]
    registered = manifest["published_files"]
    for name in (assembly, shaft, *drawings):
        spec = specs[name]
        if isinstance(spec, DrawingSpec):
            spec = spec.model_copy(update={"title_block": {**spec.title_block, "designer": "QA"}})
        else:
            key, value = ("Seat", -8.0) if name == assembly else ("SeatLength", 20.0)
            spec = spec.model_copy(update={"parameters": {**spec.parameters, key: value}})
        _write_json(work / f"{name}.spec.json", spec.model_dump(mode="json"))
        (work / registered[name]).write_bytes(f"old native {name}".encode())
    shutil.copyfile(archive / f"{drawings[0]}.pdf", work / f"{drawings[0]}.pdf")
    children = sorted(manifest["release_references"][registered[assembly]]["internal"])
    for relative in children:
        shutil.copyfile(archive / relative, work / relative)
    hashes = {file.name: _sha256(file) for file in work.iterdir()}
    copy_project_parameter_files(work, output, "before", hashes)
    copy_project_parameter_files(work, output, "restored", hashes)
    archived_assembly = registered[assembly]
    verified_assembly = archived_assembly.removesuffix(".1") + ".2" if archived_assembly.endswith(".asm.1") else archived_assembly
    shutil.copyfile(archive / archived_assembly, work / verified_assembly)
    checked = {relative: _sha256(work / relative) for relative in [verified_assembly, *children]}

    def native(relative):
        return str(remote / "work" / relative)

    proof = {"ok": True, "method": "exact", "count": 0, "interferences": [], "file": native(verified_assembly),
             "workspace_file": verified_assembly, "references": [native(child) for child in children],
             "native_sha256": {native(relative): digest for relative, digest in checked.items()}}
    hit = {"components": ["base", "pad"], "volume_mm3": 720.0}
    failed = {**proof, "count": 1, "interferences": [hit],
              "native_sha256": {**proof["native_sha256"], proof["file"]: "1" * 64}}
    error = {"code": "CHECKS_NOT_PASSED", "message": f"{assembly} has native interference after the parameter change",
             "details": {"assembly_verification": failed}}
    updates = {assembly: {"Seat": -6}, shaft: {"SeatLength": 22}}
    args = {"updates": updates, "require_clear_assemblies": True}
    bad_args = {**args, "updates": {**updates, assembly: {"Seat": -4}}}
    order = [assembly, shaft, *drawings]
    dimensions = {name: {"plan": {"dimensions": [{"ref": ref, "view": "top", "value": value}]}}
                  for name, ref, value in zip(drawings, ("overall_z", "step0_len"), (18, 22), strict=True)}
    preview = {"ok": True, "applied": False, "check_level": "specification", "planned_interference_checks": [assembly],
               "planned_order": order, "planned_dependents": drawings, "planned_models": dimensions}
    applied = {"ok": True, "applied": True, "rollback_to": 3, "rebuilt_order": order, "rebuilt_dependents": drawings,
               "assembly_verification": {assembly: proof}}
    drawing_checks = {}
    review_steps = []
    if pdf_checks:
        args["verify_drawing_pdfs"] = True
        preview["planned_pdf_checks"] = drawings
        draft_paths = {archived_assembly: verified_assembly}
        pdfs, inspections = {}, {}
        graph = {doc: row["internal"] for doc, row in manifest["release_references"].items()}
        for name in drawings:
            relative = registered[name]
            pdf = work / f"{name}.pdf"
            root = registered[name]
            reached = _reachable_documents(root, graph)
            for doc in reached - {archived_assembly}:
                shutil.copyfile(archive / doc, work / doc)
            definition = next(row for row in report["native_files"] if row["name"] == name)
            size, planned = definition["sheet_size_mm"], definition["planned_views"]
            source = archive / f"{name}.pdf"
            pdf.write_bytes(drawing_pdf_bytes(tuple(size), blank=True) if pdf_checks == "blank" else source.read_bytes())
            inspection = inspect_drawing_pdf(source, tuple(size), expected_views=planned)
            pdfs[name] = native(pdf.name)
            inspections[name] = {**inspection, "planned_views": planned, "planned_size_mm": size, "drawing_file": native(relative),
                                 "sha256": _sha256(pdf), "external_native_sha256": {},
                                 "native_sha256": {native(draft_paths.get(doc, doc)): _sha256(work / draft_paths.get(doc, doc))
                                                   for doc in reached},
                                 "loaded_native_references": {native(draft_paths.get(doc, doc)):
                                                              [native(draft_paths.get(dep, dep)) for dep in graph[doc]]
                                                             for doc in reached if graph.get(doc)}}
        report["project_drawing_pdfs"] = {name: {"file": path, **inspections[name]} for name, path in pdfs.items()}
        drawing_checks = {"drawing_pdfs": pdfs, "drawing_pdf_inspection": inspections}
    if dimension_checks:
        args["verify_drawing_dimensions"] = True
        preview["planned_dimension_checks"] = drawings
        reviews, verified = {}, {}
        for name in drawings:
            ref, view, value = (dimensions[name]["plan"]["dimensions"][0][key] for key in ("ref", "view", "value"))
            printing = drawing_checks["drawing_pdf_inspection"][name]
            layout = manifest["release_references"][registered[name]]["native_drawing_layout"]
            digest_map = dict(printing["native_sha256"])
            if dimension_checks == "other_native_inputs":
                digest_map[printing["drawing_file"]] = "0" * 64
            reviews[name] = {"ok": True, "name": name, "file": printing["drawing_file"], "layout": layout,
                             "native_sha256": digest_map, "external_native_sha256": {},
                             "dimensions": [{"ref": ref, "planned_view": view, "native_view": "V_TOP", "native_name": "ad1",
                                             "native_id": 1, "planned_mm": value, "measured_mm": value,
                                             "native_binding": dimension_checks != "unbound"}]}
            verified[name] = {**reviews[name], "planned_lengths": {ref: {"view": view, "value_mm": value}}}
            review_steps.append({"tool": "cad_verify_drawing", "args": {"name": name}, "result": reviews[name]})
        report["project_drawing_native_checks"] = reviews
        report["project_drawing_dimension_verifications"] = drawing_checks["drawing_dimension_verifications"] = verified
    applied.update(drawing_checks)
    report.update(project_interference_rollback={"rejected": error, "before_work_sha256": hashes, "restored_work_sha256": dict(hashes)},
                  project_parameter_preflight=preview, project_interference_verification=proof,
                  bom={"native_sha256": proof["native_sha256"]})
    report.setdefault("steps", []).extend([
        {"tool": "cad_set_project_parameters", "args": bad_args,
         "result": {"ok": False, "error": error}},
        {"tool": "cad_set_project_parameters", "args": {**args, "dry_run": True}, "result": preview},
        {"tool": "cad_set_project_parameters", "args": args, "result": applied},
        {"tool": "cad_check_interference", "args": {"file": proof["file"]}, "result": dict(proof)},
        *review_steps,
        {"tool": "cad_change_commit", "args": {"revision": "A"}, "result": {"ok": True}},
    ])
    manifest["history"] = [
        {"op": "rollback", "args": {"to": 2}},
        {"op": "set_project_parameters", "args": args, "result": {
            "rebuilt": order, "rollback_to": 3, "assembly_verification": {assembly: proof}, **drawing_checks}},
    ]
    copy_verified_project_parameter_files(work, output, report)


def _record_dimension_attachments(manifest, stage, specs):
    published, records = manifest["published_files"], manifest["release_references"]
    names = {file: name for name, file in published.items()}
    for name, spec in specs.items():
        if not isinstance(spec, DrawingSpec):
            continue
        file = published[name]
        part_no = specs[spec.model].part_no
        values = {"ACP-03": {"overall_z": 84, "step0_len": 22, "step1_len": 38, "step2_len": 24},
                  "ACP-00": {"overall_z": 18}}.get(part_no, {"overall_x": 80})
        planned = {ref: {"view": "top", "value_mm": mm} for ref, mm in values.items()}
        measured = [{"ref": ref, "planned_mm": mm, "measured_mm": mm, "planned_view": "top", "native_view": "V_TOP",
                     "native_name": ref, "native_binding": True,
                     **({"attachment_targets": ["edge 1", "edge 2"]} if ref != "step2_len" else {})} for ref, mm in values.items()]
        native = records[file]["drawing_regeneration_verification"]["native_sha256"]
        spec_files = [f"{names[path]}.spec.json" for path in native]
        records[file]["drawing_dimension_verification"] = {
            "planned_lengths": planned, "measurements": measured, "native_sha256": native, "external_native_sha256": {},
            "spec_sha256": {path: manifest["spec_sha256"][path] for path in spec_files},
            "pdf_sha256": records[file]["drawing_pdf"]["sha256"], "working": {"measurements": measured, "native_sha256": native}}
    stage["verified_drawing_dimensions"] = manifest["verified_drawing_dimensions"] = sorted(published[name] for name, spec in specs.items()
                                                                                           if isinstance(spec, DrawingSpec))


def _evidence(tmp_path, cad, fault=None, *, intake=None, project_batch=False, pdf_checks=False, dimension_checks=False, restored_work=False):
    output = tmp_path / "evidence"
    windows = tmp_path / "windows-workspace"
    intake_report, specs = _intake(tmp_path, output, cad, intake) if intake else ({}, _specs())
    if fault == "a_material":
        specs["offline_pad"] = specs["offline_pad"].model_copy(update={"material": "AL7075-T6"})
    a, a_hash, report = _archive(windows / "A" / "archive", "A", cad, specs, None, fault)
    if restored_work:
        _record_dimension_attachments(a, report, specs)
        a_hash = _write_json(windows / "A" / "archive" / "change_report.json", a)
    if project_batch:
        output.mkdir(exist_ok=True)
        _project_batch(output, windows / "source-project", windows / "A" / "archive", a, specs, report,
                       pdf_checks=pdf_checks, dimension_checks=dimension_checks)
        a_hash = _write_json(windows / "A" / "archive" / "change_report.json", a)
    report["mcp_delivery"] = _deliveries(windows / "A", output, report, a, a_hash, cad)
    before = specs["offline_plate"]
    revised, _, _ = move_plate_holes(before, resolve_part(before), [HoleMove(group="Mount", index=2, y=5)])
    if fault == "other_spec":
        revised = revised.model_copy(update={"title": "Unrequested change"})
    specs[before.name] = revised
    b, b_hash, reissue = _archive(windows / "B" / "archive", "B", cad, specs, report["mcp_delivery"], fault)
    if restored_work:
        _record_dimension_attachments(b, reissue, specs)
        source = Path(report["mcp_delivery"]["received_directory"])
        work = windows / "restored-a"
        shutil.copytree(source, work)
        receipt = json.loads((source / "delivery_report.json").read_bytes())
        drawing = work / a["published_files"]["offline_fixture_DRW"]
        with drawing.open("ab") as handle:
            handle.write(b"rebound to the recipient work directory")
        actual = {name: _sha256(work / name) for name in receipt["files"]}
        reissue["restored_work_sha256"] = capture_restored_work(output, work, a, actual)
        proofs = {kind: {name: {**proof, "native_sha256": {file: actual[file] for file in proof["native_sha256"]}}
                         for name, proof in receipt[kind].items()}
                  for kind in ("drawing_print_verifications", "drawing_dimension_verifications")}
        b["history"] = [{"op": "restore_delivery", "args": b["base_delivery"], "result": proofs}]
        b_hash = _write_json(windows / "B" / "archive" / "change_report.json", b)
    reissue["mcp_delivery"] = _deliveries(windows / "B", output / "revision-b", reissue, b, b_hash, cad)
    if intake:
        report.update(intake_report)
        _released_spec_proofs(report, a, specs, {name: row["saved_specification"] for name, row in report["submitted_builds"].items()})
        _released_spec_proofs(reissue, b, specs, report["released_specifications"])
    reissue.update(verified=True, archive_a_sha256={**archive_file_hashes(a), "change_report.json": a_hash})
    adapter, version = ("com", "2024") if cad == "solidworks" else ("creoson+toolkit", "10.0")
    report.update(status="evidence_collected", reissue=reissue,
                  target={"cad": cad, "adapter": adapter, "id": "worker", "version": version})
    report["portable_evidence"] = collect_portable_evidence(output, report)
    _write_json(output / "acceptance.json", report)
    shutil.rmtree(windows)
    moved = output.rename(tmp_path / "on-review-machine")
    return moved, report


@pytest.mark.parametrize("cad", ["solidworks", "creo"])
def test_portable_evidence_verifies_after_the_windows_source_is_removed(tmp_path, cad):
    output, report = _evidence(tmp_path, cad)
    result = verify_portable_evidence(output, report)
    assert result["status"] == "verified"
    assert result["cad"] == cad
    assert result["reissue"]["hole"]["to_mm"] == [25, 5]
    assert all(row["native_files"] == 8 and len(row["printed_drawings"]) == 4 for row in result["revisions"].values())
    assert result["revisions"]["B"]["printed_drawings"]["offline_plate_DRW"]["hole_contours"]["top"]
    assert result["revisions"]["B"]["printed_drawings"]["offline_plate_DRW"]["native_view_outlines"][0]["name"] == "V_TOP"
    assert result["revisions"]["B"]["printed_drawings"]["offline_plate_DRW"]["native_projection"] == "first_angle"
    assert result["project_parameters"]["verification"] == "legacy_package_without_project_parameters"


def test_portable_evidence_uses_the_actual_restored_workspace_and_checks_attachment_coverage(tmp_path):
    output, report = _evidence(tmp_path, "solidworks", restored_work=True)
    result = verify_portable_evidence(output, report)
    restored = result["reissue"]["restored_work"]
    assert restored["files"] == 20 and restored["native_files"] == 8
    coverage = restored["critical_dimension_attachments"]
    assert coverage["offline_fixture_DRW"] == {"verified": ["overall_z"], "missing_evidence": []}
    assert coverage["offline_shaft_DRW"] == {"verified": ["overall_z", "step0_len", "step1_len"], "missing_evidence": ["step2_len"]}
    assert result["revisions"]["A"]["critical_dimension_attachments"] == coverage
    root = output / "portable" / "A"
    relative = "offline_fixture_DRW.SLDDRW"
    replacement = (root / "received" / relative).read_bytes()
    copy = root / "restored" / relative
    assert copy.read_bytes() != replacement
    copy.write_bytes(replacement)
    digest = _sha256(copy)
    with pytest.raises(ValueError, match="checksum mismatch for restored"):
        verify_portable_evidence(output, report)
    report["reissue"]["restored_work_sha256"][relative] = digest
    report["portable_evidence"]["revisions"]["A"]["restored_work_sha256"][relative] = digest
    with pytest.raises(ValueError, match="restored work PDF proof does not match the captured native files"):
        verify_portable_evidence(output, report)


@pytest.mark.parametrize("cad", ["solidworks", "creo"])
def test_portable_project_batch_verifies_actual_rollback_and_measured_files(tmp_path, cad):
    output, report = _evidence(tmp_path, cad, project_batch=True)
    result = verify_portable_evidence(output, json.loads((output / "acceptance.json").read_bytes()))
    assert report["portable_evidence"]["schema_version"] == 3
    assert result["project_parameters"] == {"verification": "project_parameter_artifacts", "assembly": "offline_fixture",
                                            "rejected_overlap_mm3": 720.0, "verified_components": 2, "restored_files": 11}


@pytest.mark.parametrize("pdf_checks", [True, "blank", "sparse"])
def test_portable_project_batch_reopens_the_verified_work_pdfs(tmp_path, pdf_checks):
    sparse = pdf_checks == "sparse"
    output, report = _evidence(tmp_path, "solidworks" if sparse else "creo",
                               "sparse_part_records" if sparse else None, project_batch=True, pdf_checks=pdf_checks)
    if pdf_checks == "blank":
        with pytest.raises(ValueError, match="Drawing PDF is blank"):
            verify_portable_evidence(output, report)
    else:
        evidence = verify_portable_evidence(output, report)["project_parameters"]["working_drawing_pdfs"]
        assert evidence.keys() == {"offline_fixture_DRW", "offline_shaft_DRW"}
        assert all(row["views"] == ["top"] and (output / row["file"]).is_file() for row in evidence.values())


@pytest.mark.parametrize(("fault", "error"), [(True, None), ("unbound", "unbound native length measurement"),
                                              ("other_native_inputs", "dimensions and PDF used different native inputs")])
def test_portable_project_batch_checks_dimensions_against_the_verified_work_files(tmp_path, fault, error):
    output, report = _evidence(tmp_path, "creo", project_batch=True, pdf_checks=True, dimension_checks=fault)
    if error:
        with pytest.raises(ValueError, match=error):
            verify_portable_evidence(output, report)
    else:
        result = verify_portable_evidence(output, report)["project_parameters"]["working_drawing_dimensions"]
        assert {name: rows[0]["measured_mm"] for name, rows in result.items()} == {
            "offline_fixture_DRW": 18, "offline_shaft_DRW": 22}


@pytest.mark.parametrize(("fault", "error"), [
    ("removed_rollback", "missing or unregistered files"),
    ("replaced_component", "checksum mismatch"),
    ("different_readback", "independent interference measurement"),
    ("wrong_overlap", "expected overlap"),
    ("stripped_evidence", "missing the project parameter snapshots"),
])
def test_portable_project_batch_rejects_incomplete_or_mismatched_evidence(tmp_path, fault, error):
    output, report = _evidence(tmp_path, "solidworks", project_batch=True)
    snapshots = output / PROJECT_PARAMETERS
    if fault == "removed_rollback":
        (snapshots / "restored" / "offline_fixture_DRW.pdf").unlink()
    elif fault == "replaced_component":
        (snapshots / "verified" / "offline_pad.SLDPRT").write_bytes(b"different native model")
    elif fault == "different_readback":
        measured = next(step for step in report["steps"] if step["tool"] == "cad_check_interference")
        measured["result"]["count"] = 1
    elif fault == "wrong_overlap":
        failure = report["project_interference_rollback"]["rejected"]["details"]["assembly_verification"]
        failure["interferences"][0]["volume_mm3"] = 40
    else:
        report["portable_evidence"]["schema_version"] = 2
        report["portable_evidence"].pop("project_parameters")
        report.pop("project_interference_rollback")
    with pytest.raises(ValueError, match=error):
        verify_portable_evidence(output, report)


@pytest.mark.parametrize(("cad", "source"), [("solidworks", "model"), ("creo", "model"), ("creo", "submitted")])
def test_portable_intake_binds_the_accepted_submission_to_native_builds_and_published_specs(tmp_path, cad, source):
    output, report = _evidence(tmp_path, cad, intake=source)
    for name in ("authoring", "submitted-builds"):
        path = output / name
        if path.exists():
            shutil.rmtree(path)
    (output / "submitted-spec.json").unlink(missing_ok=True)
    checked = verify_portable_evidence(output, report)["intake"]
    assert checked["source"] == source and checked["verification"] == "submitted_documents" and checked["documents"] == 8
    assert checked["submission_sha256"] == report["specification"]["sha256"]
    if source == "model":
        assert (checked["requested_model"], checked["reported_model"], checked["accepted_attempt"]) == ("requested-model", "reported-model", 2)
    if cad == "creo":
        assert report["submitted_builds"]["offline_shaft_DRW"]["normalized_fields"] == {"broken_view": False}
    if cad == "creo" and source == "model":
        shutil.rmtree(output / "portable" / "intake")
        report["portable_evidence"].pop("intake")
        report["portable_evidence"]["schema_version"] = 1
        assert verify_portable_evidence(output, report)["intake"] == {
            "source": "model", "verification": "legacy_package_without_intake"}


@pytest.mark.parametrize(("fault", "message"), [
    ("a_material", "A changed a submitted specification"), ("native", "checksum mismatch for intake/submitted-builds/native"),
    ("author", "checksum mismatch for intake/authoring/attempt-02.txt"), ("registry", "MCP build or registration did not use"),
    ("previous", "B specification lineage differs"),
])
def test_portable_intake_rejects_altered_initial_builds_and_unauthorized_changes_in_a(tmp_path, fault, message):
    output, report = _evidence(tmp_path, "solidworks", fault, intake="model")
    root = output / "portable" / "intake"
    if fault == "native":
        artifact = report["submitted_builds"]["offline_plate"]["native_artifact"]["file"]
        (root / artifact).write_bytes(b"unrelated native part")
    if fault == "author":
        (root / "authoring/attempt-02.txt").write_bytes(b"unrelated model output")
    if fault == "registry":
        step = next(step for step in report["steps"] if step["tool"] == "cad_get_model")
        step["result"]["spec"]["title"] = "Unapproved registry specification"
    if fault == "previous":
        report["reissue"]["released_specifications"]["offline_plate"]["previous_sha256"] = "0" * 64
    with pytest.raises(ValueError, match=message):
        verify_portable_evidence(output, report)


@pytest.mark.parametrize(("fault", "message"), [("old_print", "Missing printed round hole contour"),
                                                   ("native_layout", "native view 'V_TOP' extends outside the paper"),
                                                   ("native_projection", "native projection 'third_angle' differs from planned 'first_angle'"),
                                                   ("projection_metadata", "native projection evidence differs from the archived drawing specification"),
                                                   ("other_spec", "differs beyond the authorized hole move")])
def test_portable_evidence_checks_print_and_revision_even_with_matching_file_hashes(tmp_path, fault, message):
    output, report = _evidence(tmp_path, "solidworks", fault)
    with pytest.raises(CadError if fault in {"native_layout", "native_projection", "projection_metadata"} else ValueError, match=message):
        verify_portable_evidence(output, report)


@pytest.mark.parametrize(("cad", "fault"), [("solidworks", None), ("creo", None),
                                            ("creo", "unrelated_receipt"), ("solidworks", "old_print")])
def test_recipient_replay_checks_portable_b_and_publishes_c(tmp_path, cad, fault, monkeypatch, capsys):
    evidence, acceptance = _evidence(tmp_path, cad)
    verified = verify_portable_evidence(evidence, acceptance)
    source = evidence / "portable" / "B"
    b = json.loads((source / "archive" / "change_report.json").read_bytes())
    output = tmp_path / "receiver"
    intake = output / "workspaces" / "intake"
    receipt = intake / "out" / "received" / "Offline" / "B"
    shutil.copytree(source / "received", receipt)
    received = json.loads((receipt / "delivery_report.json").read_bytes())
    target = {**acceptance["target"], "id": "receiver"}
    received.update(prepared_at=str(receipt), target_version=target["version"])
    receipt_sha = _write_json(receipt / "delivery_report.json", received)
    lineage = {"archive_manifest_sha256": received["archive_manifest_sha256"], "delivery_report_sha256": receipt_sha}
    work = output / "workspaces" / "continue" / "work"
    restore = {key: received[key] for key in ("drawing_print_verifications", "assembly_bom_verifications",
                                             "drawing_tolerance_verifications")}
    specs = _specs()
    hole = HoleMove(group="Mount", index=2, y=-5)
    plate = specs["offline_plate"]
    specs[plate.name], _, _ = move_plate_holes(plate, resolve_part(plate), [hole])
    release = output / "releases" / "Offline" / "C"
    c, _, stage = _archive(release, "C", cad, specs, None, fault)
    c.update(target=target["id"], base_revision="B", base_delivery=lineage,
             history=[{"op": "restore_delivery", "args": lineage, "result": restore}])
    _write_json(release / "change_report.json", c)
    plate_drawing = "offline_plate_DRW"
    assembly = "offline_fixture"
    current_assembly = work / c["published_files"][assembly]
    dependents = [plate_drawing, "offline_fixture", "offline_fixture_DRW"]
    calls = []

    async def call(tool, **args):
        calls.append((tool, args))
        if tool == "cad_list_targets":
            return {"targets": [target], "unavailable": {}}
        if tool == "cad_get_capabilities":
            return {"capabilities": {"revise_plate_holes": "full"}}
        if tool == "cad_change_begin":
            assert args["target"] == target["id"]
            if "base_delivery" not in args:
                return {"workspace": str(intake)}
            assert args["base_delivery"] == str(receipt)
            shutil.copytree(receipt, work)
            workbooks = {}
            for name, proof in restore["assembly_bom_verifications"].items():
                relative = proof["workbook"]["file"]
                workbook = work.parent / "out" / "base-delivery" / relative
                workbook.parent.mkdir(parents=True)
                shutil.move(work / relative, workbook)
                workbooks[name] = str(workbook)
            return {"workspace": str(work.parent), "base_revision": "B", "spec_sha256_verified": True,
                    "base_delivery": lineage if fault != "unrelated_receipt" else {**lineage, "delivery_report_sha256": "0" * 64},
                    "restored_models": list(b["published_files"]), "restored_bom_workbooks": workbooks,
                    "restored_pdfs": {name: str(work / file) for name, file in b["published_pdfs"].items()},
                    **{f"restored_{key}": value for key, value in restore.items()}}
        if tool == "cad_receive_delivery":
            assert args["path"] == str(source / "sent")
            return {"ok": True, "directory": str(receipt), "report": str(receipt / "delivery_report.json"), **received}
        if tool == "cad_open_existing":
            assert args["native_readback"] is True
            file = Path(args["path"])
            manifest = c if file.parent == release else b
            name, = (name for name, relative in manifest["published_files"].items() if relative == file.name)
            kind = specs[name].kind
            state = {"kind": kind, "file": str(file), "source": "cad", "readonly": True, "unresolved_references": [],
                     "references": [str(file.parent / ref) for ref in manifest["release_references"][file.name]["internal"]]}
            if name == plate.name:
                y = -5 if manifest is c else 5
                state.update(volume_mm3=(80 * 50 - 2 * math.pi * 3.5 ** 2) * 12,
                             holes=[{"name": "Mount", "diameter_mm": 7, "depth_bounds_mm": [0, 12], "center_mm": point}
                                    for point in ((-25, 0), (25, y))])
            if kind == "drawing":
                state.update(view_count=1, revision="C", revision_rows=[list(entry[key] for key in ("rev", "description", "date", "by"))
                                                                        for entry in c["revision_history"]])
                state["dimensions"] = [{"kind": mark, "value_mm": mm, "associative": True, "nominal": True}
                                       for mark, mm in (("linear", 80), ("linear", 50), ("linear", 12), ("ordinate", 15),
                                                        ("ordinate", 65), ("ordinate", 25), ("ordinate", 20))]
            return state
        if tool == "cad_check_interference":
            file = Path(args["file"])
            assert file == work / b["published_files"]["offline_fixture"]
            inputs = [file, *(work / ref for ref in b["release_references"][file.name]["internal"])]
            return {"method": "exact", "count": 0, "native_sha256": {str(path): _sha256(path) for path in inputs}}
        if tool == "cad_move_plate_holes":
            assert args["name"] == plate.name and args["moves"] == [hole.model_dump(exclude_none=True)]
            if args.get("dry_run"):
                return {"applied": False, "planned_dependents": dependents}
            old_assembly = work / b["published_files"][assembly]
            old_plate = work / b["published_files"][plate.name]
            pad = work / b["published_files"]["offline_pad"]

            def assembly_proof(asm, part):
                return {"file": str(asm), "sha256": _sha256(asm), "interferences": [],
                        "references": {str(path): _sha256(path) for path in (part, pad)}}

            prior = assembly_proof(old_assembly, old_plate)
            new_plate = work / c["published_files"][plate.name]
            shutil.copyfile(release / new_plate.name, new_plate)
            shutil.copyfile(release / current_assembly.name, current_assembly)
            pdfs = {name: work / c["published_pdfs"][name] for name in (plate_drawing, "offline_fixture_DRW")}
            for pdf in pdfs.values():
                shutil.copyfile(release / pdf.name, pdf)
            return {"applied": True, "rebuilt_dependents": dependents, "file": str(new_plate),
                    "assembly_verification": {assembly: {"before": prior, "after": assembly_proof(current_assembly, new_plate)}},
                    "drawing_pdfs": {name: str(path) for name, path in pdfs.items()},
                    "drawing_pdf_inspection": {name: {"page_count": 1, "sha256": _sha256(path), "body_ink_pixels": 120}
                                               for name, path in pdfs.items()}}
        if tool == "cad_get_model":
            if args["name"] == assembly:
                return {"file": str(current_assembly)}
            assert args["name"] == plate_drawing
            drawing, = (row for row in stage["native_files"] if row["name"] == plate_drawing)
            return {"plan": {"sheet_size": drawing["sheet_size_mm"], "views": drawing["planned_views"]}}
        if tool == "cad_change_commit":
            assert args["revision"] == "C" and all(args[key] for key in ("verify_drawing_views", "verify_drawing_freshness",
                                                                        "verify_assembly_bom", "verify_drawing_tolerances",
                                                                        "verify_native_layout"))
            return {**c, "release": str(release), "revision_entry": c["revision_history"][-1],
                    "verified_drawing_views": {name: ["top"] for name in c["published_pdfs"]}}
        raise AssertionError(tool)

    report = {}
    if fault is not None:
        error, match = ((RuntimeError, "not restored from this node's B receipt") if fault == "unrelated_receipt"
                        else (ValueError, "Missing printed round hole contour"))
        with pytest.raises(error, match=match):
            anyio.run(replay, call, target["id"], evidence, output, acceptance, verified, report)
        assert "revision_c" not in report
        return
    anyio.run(replay, call, target["id"], evidence, output, acceptance, verified, report)
    assert report["base_delivery"]["delivery_report_sha256"] == receipt_sha
    assert report["revision_c"]["change"]["hole"]["to_mm"] == [25, -5]
    assert report["revision_c"]["plate_hole_contours"]["top"]
    assert [args["project"] for tool, args in calls if tool == "cad_change_begin"] == ["Replay_Receive", "Offline", "Replay_Readback"]
    report["status"] = "verified"
    _write_json(output / "replay_report.json", report)
    destination = tmp_path / "new-review-location"
    destination.mkdir()
    for filename in ("portable", "replay_report.json"):
        shutil.move(output / filename, destination / filename)
    shutil.rmtree(output)
    relocated = json.loads((destination / "replay_report.json").read_bytes())
    checked = verify_portable_replay(evidence, acceptance, destination, relocated)
    assert checked["status"] == "verified" and checked["revisions"]["C"]["base_receipt_sha256"] == receipt_sha
    assert checked["revisions"]["C"]["printed_drawings"][plate_drawing]["hole_contours"]["top"]
    assert checked["replay"]["restored_work"]["native_files"] == 8
    restored_plate = destination / "portable" / "B" / "restored" / b["published_files"][plate.name]
    assert _sha256(restored_plate) == received["files"][restored_plate.name]["sha256"]
    if cad == "solidworks":
        monkeypatch.setattr("sys.argv", ["commercial_evidence", "--evidence", str(evidence), "--replay", str(destination)])
        assert main() == 0
        assert json.loads(capsys.readouterr().out)["verification"] == "portable_recipient_artifacts"
        observed_holes = relocated["revision_c"]["native_readback"][plate.name]["holes"]
        observed_holes[1]["center_mm"][1] = 5
        with pytest.raises(ValueError, match="C native readback shows the wrong plate holes"):
            verify_portable_replay(evidence, acceptance, destination, relocated)
    else:
        component = destination / "portable" / "B" / "received" / b["published_files"][plate.name]
        component.write_bytes(b"different receiver copy")
        with pytest.raises(ValueError, match="checksum mismatch for received/"):
            verify_portable_replay(evidence, acceptance, destination, relocated)


def test_portable_evidence_rejects_wrong_sender_file_in_receipt(tmp_path):
    output, report = _evidence(tmp_path, "creo")
    path = output / "portable" / "A" / "received" / "delivery_report.json"
    receipt = json.loads(path.read_bytes())
    name = next(iter(receipt["files"]))
    receipt["files"][name]["received_sha256"] = "f" * 64
    digest = _write_json(path, receipt)
    report["portable_evidence"]["revisions"]["A"]["received_report_sha256"] = digest
    report["mcp_delivery"]["receive_report_sha256"] = digest
    with pytest.raises(ValueError, match="did not come from the supplied sender file"):
        verify_portable_evidence(output, report)


def test_portable_evidence_command_returns_failure_for_changed_native_bytes(tmp_path, monkeypatch, capsys):
    output, _ = _evidence(tmp_path, "solidworks")
    folder = output / "portable" / "B" / "received"
    file = next(folder.glob("*.SLDPRT"))
    file.write_bytes(b"wrong part bytes")
    monkeypatch.setattr("sys.argv", ["commercial_evidence", "--evidence", str(output)])
    assert main() == 1
    checked = json.loads(capsys.readouterr().out)
    assert checked["status"] == "failed" and f"checksum mismatch for received/{file.name}" in checked["error"]


def test_portable_evidence_rejects_an_unregistered_creo_iteration(tmp_path):
    output, report = _evidence(tmp_path, "creo")
    (output / "portable" / "A" / "received" / "offline_plate.prt.99").write_bytes(b"unexpected newer iteration")
    with pytest.raises(ValueError, match="unregistered files.*offline_plate.prt.99"):
        verify_portable_evidence(output, report)
