"""Preserve and verify portable SolidWorks and Creo acceptance and recipient evidence."""
from __future__ import annotations

import argparse
import json
import math
import shutil
from collections import Counter
from hashlib import sha256
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import TemporaryDirectory

from .acceptance_case import FULL_LENGTH_PART_DRAWINGS, WORK_ORDER_PAD_COUNTS, CommercialSubmission
from .annotation_refs import annotation_index, identified_annotation_targets, precision_annotations
from .authoring import verify_authoring_evidence
from .changeset import _sha256
from .delivery import _check_tolerance_report, _print_inputs
from .detailing import VIEW_AXES, vc
from .drawing_quality import (is_audited_drawing_length, verify_drawing_length_bindings, verify_drawing_length_measurements,
                              verify_relocated_dimension_evidence)
from .errors import CadError
from .interference import measured_interferences
from .ir import DrawingSpec, PartSpec, ViewSpec
from .ir.plate_revision import HoleMove, move_plate_holes, plate_holes
from .ir.resolve import resolve_part
from .pdf_delivery import has_pdf_signature, inspect_drawing_pdf, inspect_round_hole_print
from .policy import Policy
from .release import (PublishedRevision, _component, _file, _is_digest, _logical_document, _reachable_documents,
                      verify_assembly_bom_artifact, verify_native_drawing_layout)

PORTABLE = "portable"
MANIFEST = "change_report.json"
RECEIPT = "delivery_report.json"
REPLAY_REPORT = "replay_report.json"
PROJECT_PARAMETERS = "project-parameters"
RESTORED_WORK = "restored-work"
REISSUE_B_Y = 5
REPLAY_C_Y = -5
_TARGETS = {"solidworks": "com", "creo": "creoson+toolkit"}
_NATIVE_EXTENSIONS = {"solidworks": {"part": ".sldprt", "assembly": ".sldasm", "drawing": ".slddrw"},
                      "creo": {"part": ".prt", "assembly": ".asm", "drawing": ".drw"}}
_RELEASE_GATES = {"has_models", "regen_ok", "rules_no_error", "drawings_no_error", "edits_ok"}
_BUILD_TOOLS = {"part": "cad_build_part", "assembly": "cad_build_assembly", "drawing": "cad_build_drawing"}


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def archive_file_hashes(manifest: dict) -> dict[str, str]:
    """Return the exact file inventory of an archive, apart from the manifest itself."""
    pdfs = [row["drawing_pdf"] for row in manifest["release_references"].values() if "drawing_pdf" in row]
    workbooks = [row["workbook"] for row in manifest.get("assembly_bom_verifications", {}).values()]
    steps = [row["step"] for row in manifest.get("verified_step_exports", {}).values()]
    entries = [*manifest["native_sha256"].items(), *manifest["spec_sha256"].items(),
               *((row["file"], row["sha256"]) for row in (*pdfs, *workbooks, *steps))]
    folded = [name.casefold() for name, _ in entries]
    _require(entries and len(set(folded)) == len(folded) and MANIFEST not in folded, "archive files have conflicting names")
    return dict(entries)


def _json_report(root: Path, relative: str) -> tuple[dict, str]:
    payload = _file(root, relative).read_bytes()
    data = json.loads(payload)
    _require(isinstance(data, dict), f"invalid report {relative}")
    return data, sha256(payload).hexdigest()


def _check_package(root: Path, hashes: dict[str, str]) -> None:
    actual = set()
    for path in root.rglob("*"):
        _require(not path.is_symlink(), f"redirected file or directory in {root.name}: {path.name}")
        if not path.is_dir():
            actual.add(path.relative_to(root).as_posix())
    _require(actual == hashes.keys(), f"{root.name} has missing or unregistered files: {sorted(actual ^ hashes.keys())}")
    for relative, digest in hashes.items():
        _require(_is_digest(digest) and _sha256(_file(root, relative)) == digest,
                 f"checksum mismatch for {root.name}/{relative}")


def _copy_files(source: Path, destination: Path, hashes: dict[str, str]) -> None:
    destination.mkdir()
    for relative in hashes:
        original = _file(source, relative)
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original, target)
    _check_package(destination, hashes)


def copy_project_parameter_files(work: Path, output: Path, stage: str, hashes: dict[str, str]) -> None:
    """Preserve the work files used by the rollback or the successful interference check."""
    root = output.resolve() / PROJECT_PARAMETERS
    root.mkdir(exist_ok=True)
    _copy_files(work, root / stage, hashes)


def capture_restored_work(output: Path, work: Path, manifest: dict, measured: dict[str, str]) -> dict[str, str]:
    """Preserve the exact work files used by the native restoration checks before any edits."""
    revision = manifest["revision"]
    _require(_component(revision), "invalid restored revision")
    pdfs = {row["drawing_pdf"]["file"]: row["drawing_pdf"]["sha256"]
            for row in manifest["release_references"].values() if "drawing_pdf" in row}
    _require(manifest["native_sha256"].keys() <= measured.keys()
             and all(measured.get(name) == digest for name, digest in pdfs.items()),
             f"restored {revision} work snapshot is missing verified native files or PDFs")
    hashes = {**manifest["spec_sha256"], **pdfs, **{name: measured[name] for name in manifest["native_sha256"]}}
    root = output.resolve() / RESTORED_WORK
    root.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix=".snapshot-", dir=root) as temporary:
        staged = Path(temporary) / "work"
        _copy_files(work, staged, hashes)
        staged.rename(root / revision)
    return hashes


def _project_parameter_files(report):
    rollback = report["project_interference_rollback"]
    measurement = report["project_interference_verification"]
    verified = dict(measurement["native_sha256"])
    for name, printing in report.get("project_drawing_pdfs", {}).items():
        for path, digest in {**printing["native_sha256"], printing["file"]: printing["sha256"]}.items():
            _require(verified.setdefault(path, digest) == digest, f"independent PDF and interference checks disagree for {name}: {path}")
    return {"before": rollback["before_work_sha256"], "restored": rollback["restored_work_sha256"],
            "verified": _workspace_hashes(report, verified)}


def copy_verified_project_parameter_files(work: Path, output: Path, report: dict) -> None:
    copy_project_parameter_files(work, output, "verified", _project_parameter_files(report)["verified"])


def _workspace_hashes(report, hashes):
    work = PureWindowsPath(report["workspace"]) / "work"
    result = {PureWindowsPath(path).relative_to(work).as_posix(): digest for path, digest in hashes.items()}
    _require(len(result) == len(hashes), "native measurement repeats a workspace file")
    return result


def _intake_files(root, report):
    spec = report["specification"]
    source = spec["source"]
    _require(source in {"model", "submitted"}, "invalid portable submission source")
    expected = "authoring/submission.json" if source == "model" else "submitted-spec.json"
    _require(spec["file"] == expected, "portable submission path does not match its source")
    records = [spec]
    if source == "model":
        origin = spec["authoring"]
        _require(origin["file"] == "authoring/authoring.json" and origin["work_order"]["file"] == "authoring/work-order.md",
                 "portable authoring records use unexpected paths")
        authoring, digest = _json_report(root, origin["file"])
        _require(digest == origin["sha256"], "portable authoring report differs from the accepted authoring report")
        records += [origin, origin["work_order"]]
        records += [{**row, "file": "authoring/" + row["file"]} for row in (authoring["prompt"], *authoring["attempts"])]
    for proof in report["submitted_builds"].values():
        records += [proof["saved_specification"], proof["native_artifact"]]
    entries = {row["file"]: row["sha256"] for row in records}
    _require(len({path.casefold() for path in entries}) == len(records), "portable intake records have conflicting filenames")
    return entries


def collect_portable_evidence(output: Path, report: dict) -> dict:
    """Copy exact archive and delivery bytes while the Windows workspaces still exist."""
    output = output.resolve()
    inventory = {}
    intake = {}
    project_parameters = {}
    if "project_interference_rollback" in report:
        project_parameters = _project_parameter_files(report)
        for name, hashes in project_parameters.items():
            _check_package(output / PROJECT_PARAMETERS / name, hashes)
    with TemporaryDirectory(prefix=".portable-", dir=output) as temporary:
        staged = Path(temporary) / PORTABLE
        staged.mkdir()
        for revision, stage in (("A", report), ("B", report["reissue"])):
            folder = staged / revision
            folder.mkdir()
            delivery = stage["mcp_delivery"]
            source = Path(stage["release"]).resolve()
            manifest, digest = _json_report(source, MANIFEST)
            _require(digest == delivery["archive_manifest_sha256"], f"archive {revision} changed after delivery")
            _copy_files(source, folder / "archive", {**archive_file_hashes(manifest), MANIFEST: digest})
            inventory[revision] = {"archive_manifest_sha256": digest}
            stage_output = output if revision == "A" else output / "revision-b"
            for label, directory, report_key in (("sent", "transferred_directory", "pack_report"),
                                                    ("received", "received_directory", "receive_report")):
                path = Path(delivery[directory]).resolve()
                receipt, checksum = _json_report(path, RECEIPT)
                _require(_sha256(_file(stage_output, delivery[report_key])) == checksum,
                         f"copied {label} report differs from the {revision} delivery")
                _require(RECEIPT not in {name.casefold() for name in receipt["files"]}, "delivery lists its own report as payload")
                _copy_files(path, folder / label, {**{name: row["sha256"] for name, row in receipt["files"].items()}, RECEIPT: checksum})
                inventory[revision][f"{label}_report_sha256"] = checksum
            if revision == "A" and "restored_work_sha256" in report["reissue"]:
                restored = report["reissue"]["restored_work_sha256"]
                _copy_files(output / RESTORED_WORK / revision, folder / "restored", restored)
                inventory[revision]["restored_work_sha256"] = restored
        if report.get("specification", {}).get("source", "fixture") != "fixture":
            intake = _intake_files(output, report)
            _copy_files(output, staged / "intake", intake)
        staged.rename(output / PORTABLE)
    return {"schema_version": 3 if project_parameters else 2, "revisions": inventory, **({"intake": intake} if intake else {}),
            **({"project_parameters": project_parameters} if project_parameters else {})}


def collect_portable_replay(output: Path, report: dict) -> None:
    """Preserve the receiver's exact B receipt and C release outside its CAD workspace."""
    output = output.resolve()
    base = report["base_delivery"]
    received = Path(base["receipt"]).resolve().parent
    release = Path(report["revision_c"]["release"]).resolve()
    receipt, digest = _json_report(received, RECEIPT)
    _require(digest == base["delivery_report_sha256"], "recipient's B receipt changed before collection")
    _require(RECEIPT not in {name.casefold() for name in receipt["files"]}, "receipt lists itself as payload")
    with TemporaryDirectory(prefix=".portable-", dir=output) as temporary:
        staged = Path(temporary) / PORTABLE
        (staged / "B").mkdir(parents=True)
        (staged / "C").mkdir()
        _copy_files(received, staged / "B" / "received", {**{name: row["sha256"] for name, row in receipt["files"].items()},
                                                           RECEIPT: digest})
        if "restored_work_sha256" in report:
            _copy_files(output / RESTORED_WORK / "B", staged / "B" / "restored", report["restored_work_sha256"])
        _copy_files(release, staged / "C" / "archive", report["revision_c"]["sha256"])
        staged.rename(output / PORTABLE)


def _precision_content(rows):
    return annotation_index([{key: value for key, value in row.items() if key != "targets"} for row in rows])


def inspect_plate_hole_print(preview, sheet_mm, planned_views, *, right_y, excluded_y):
    xy_views = [view for view in planned_views if view["type"] in {"top", "bottom"}]
    _require(xy_views, "the installation plate needs a printed top or bottom view showing the hole contours")
    evidence = {}
    for view in xy_views:
        role, scale = view["type"], view["scale"]
        horizontal, vertical = VIEW_AXES[role]
        x, y = view["origin_on_sheet"]

        def project(point):
            return x + vc(point, horizontal) * scale, y + vc(point, vertical) * scale

        evidence[role] = inspect_round_hole_print(preview, tuple(sheet_mm),
                                                  (project((-25, 0, 0)), project((25, right_y, 0))),
                                                  7 * scale, forbidden_center=project((25, excluded_y, 0)))
    return evidence


def _verify_receipt(root, archive, manifest, target, receipt_checksum, original=None):
    report, digest = _json_report(root, RECEIPT)
    _require(digest == receipt_checksum and report.get("schema_version") == 1
             and (report["project"], report["revision"], report["cad"]) == (manifest["project"], manifest["revision"], target["cad"])
             and report["target_version"] == target["version"]
             and report["archive_manifest_sha256"] == archive.manifest_sha256,
             f"{root.name} report identifies different archived inputs")
    if original is not None:
        _require(report["source_delivery_report_sha256"] == original[1], "receipt does not identify its sender report")
    else:
        _require("source_delivery_report_sha256" not in report, "sender report has receipt lineage")
    files = report["files"]
    expected = archive_file_hashes(manifest)
    _require(files.keys() == expected.keys(), f"{root.name} native and companion inventory differs from the archive")
    hashes = {name: row["sha256"] for name, row in files.items()}
    _check_package(root, {**hashes, RECEIPT: digest})
    kinds = {file: archive.specs[name].kind for name, file in archive.published.items()}
    for name, row in files.items():
        _require(row["archive_sha256"] == expected[name], f"{root.name} release checksum differs for {name}")
        prior = expected[name] if original is None else original[0]["files"][name]["sha256"]
        if original is not None:
            _require(row["received_sha256"] == prior, f"receipt did not come from the supplied sender file {name}")
        if name in kinds:
            rewritten = row["rewritten_references"]
            _require(type(rewritten) is int and rewritten >= 0 and (rewritten or prior == hashes[name])
                     and row["kind"] == row["native_readback"]["kind"] == kinds[name]
                     and row["references"] == sorted(archive.references.get(name, ())),
                     f"{root.name} native references differ for {name}")
        else:
            _require("kind" not in row and hashes[name] == expected[name], f"{root.name} changed companion file {name}")

    digests = {name: hashes[name] for name in kinds}
    verify_relocated_dimension_evidence(archive.drawing_dimension_verifications,
                                         report.get("drawing_dimension_verifications", {}), digests)
    prints = report["drawing_print_verifications"]
    inputs = _print_inputs(archive.references, digests, archive.drawing_companions)
    _require(prints.keys() == inputs.keys(), f"{root.name} drawing print inventory differs")
    for name, basis in inputs.items():
        proof = prints[name]
        recorded = manifest["release_references"][name]["drawing_regeneration_verification"]
        _require(proof["rendered_pages_match"] is True and proof["page_count"] == recorded["page_count"]
                 and all(proof[key] == value for key, value in basis.items()), f"{root.name} drawing print inputs differ for {name}")

    boms = report["assembly_bom_verifications"]
    _require(boms.keys() == archive.assembly_bom_verifications.keys(), f"{root.name} assembly BOM inventory differs")
    for name, proof in boms.items():
        approved = archive.assembly_bom_verifications[name]
        _require(all(proof[key] == approved[key] for key in ("assembly", "configuration", "rows", "workbook", "external_native_sha256"))
                 and proof["native_sha256"] == {file: digests[file] for file in approved["native_sha256"]},
                 f"{root.name} assembly BOM inputs differ for {name}")
        verify_assembly_bom_artifact(root, name, proof, digests, archive.references)

    _check_tolerance_report(report, set(kinds))
    tolerances = report.get("drawing_tolerance_verifications", {})
    _require(tolerances.keys() == archive.drawing_tolerance_verifications.keys(), f"{root.name} drawing precision inventory differs")
    for name, proof in tolerances.items():
        approved = archive.drawing_tolerance_verifications[name]
        rows = precision_annotations(approved, frames="native_frames")
        _require(all(proof.get(key) == approved.get(key) for key in ("expected_frames", "expected_datum_labels",
                                                                     "expected_surface_finishes", "spec_sha256"))
                 and _precision_content(precision_annotations(proof, frames="native_frames")) == _precision_content(rows)
                 and proof["archive_attachment_targets"] == identified_annotation_targets(rows),
                 f"{root.name} drawing precision evidence differs for {name}")
    return report, digest


def _critical_dimension_attachments(archive, *stages, include_working=False):
    expected = {"ACP-00": ("overall_z",), "ACP-03": ("overall_z", "step0_len", "step1_len", "step2_len")}
    coverage = {}
    for name, spec in archive.specs.items():
        if not isinstance(spec, DrawingSpec) or (refs := expected.get(archive.specs[spec.model].part_no)) is None:
            continue
        file = archive.published[name]
        rows = [stage.get(file, {}).get("measurements", ()) for stage in stages]
        if include_working:
            rows.append(archive.drawing_dimension_verifications.get(file, {}).get("working", {}).get("measurements", ()))
        observed = set(refs)
        for measurements in rows:
            observed.intersection_update(row["ref"] for row in measurements if row.get("attachment_targets"))
        coverage[name] = {"verified": [ref for ref in refs if ref in observed],
                          "missing_evidence": [ref for ref in refs if ref not in observed]}
    return coverage


def _verify_restored_work(root, hashes, archive, receipt, receipt_sha, reissued):
    specs_and_pdfs = {**archive.spec_files, **dict(archive.drawing_pdfs.values())}
    _require(hashes.keys() == archive.documents.keys() | specs_and_pdfs.keys()
             and all(hashes[relative] == digest for relative, digest in specs_and_pdfs.items()),
             "restored workspace inventory, specifications or PDFs differ from the received release")
    _check_package(root, hashes)
    lineage = {"archive_manifest_sha256": archive.manifest_sha256, "delivery_report_sha256": receipt_sha}
    events = [row for row in reissued.get("history", ()) if row["op"] == "restore_delivery"]
    _require(len(events) == 1 and events[0]["args"] == lineage,
             "restored workspace snapshot lacks the matching receipt lineage in the reissue")
    restored = events[0]["result"]
    drawings = _print_inputs(archive.references, hashes, archive.drawing_companions)
    prints = restored["drawing_print_verifications"]
    _require(prints.keys() == drawings.keys(), "restored workspace snapshot lacks drawing print evidence")
    for name, expected in drawings.items():
        proof = prints[name]
        _require(proof["rendered_pages_match"] is True
                 and type(proof["page_count"]) is int
                 and proof["page_count"] == receipt["drawing_print_verifications"][name]["page_count"]
                 and all(proof[key] == value for key, value in expected.items()),
                 f"restored work PDF proof does not match the captured native files for {name}")
    original = receipt.get("drawing_dimension_verifications", {})
    measured = restored.get("drawing_dimension_verifications", {})
    verify_relocated_dimension_evidence(original, measured, hashes)
    return {"files": len(hashes), "native_files": len(archive.documents),
            "critical_dimension_attachments": _critical_dimension_attachments(archive, original, measured)}


def _verify_archive(root, stage, revision, project, target, expected_digest):
    manifest, digest = _json_report(root, MANIFEST)
    _require(digest == expected_digest and manifest["target"] == target["id"],
             f"archive {revision} differs from its recorded target or checksum")
    gates = manifest["gates"]
    _require(_RELEASE_GATES <= gates.keys() and all(value is True for value in gates.values()),
             f"archive {revision} did not pass its release checks")
    _require(not any(row["external"] for row in manifest["release_references"].values()), "archive uses files outside the portable package")
    _check_package(root, {**archive_file_hashes(manifest), MANIFEST: digest})
    archive = PublishedRevision.from_report(Policy(root, root), root, project, revision, manifest, digest)
    _require(Counter(spec.kind for spec in archive.specs.values()) == {"part": 3, "assembly": 1, "drawing": 4}
             and not (archive.native_only or archive.native_models or archive.placeholders or archive.legacy_specs)
             and set(archive.documents) == set(archive.published.values()), f"archive {revision} lacks reusable work-order documents")
    native = {row["name"]: row for row in stage["native_files"]}
    readbacks = stage["native_readback"]
    _require(manifest.get("verified_native_drawing_layouts") == stage.get("verified_native_drawing_layouts"),
             f"archive {revision} native layout inventory differs from the acceptance report")
    _require(manifest.get("verified_drawing_dimensions") == stage.get("verified_drawing_dimensions"),
             f"archive {revision} native dimension inventory differs from the acceptance report")
    _require(native.keys() == readbacks.keys() == archive.published.keys() and len(native) == len(stage["native_files"]),
             f"archive {revision} lacks native readback evidence for the complete work order")
    printed = {}
    names = {relative: name for name, relative in archive.published.items()}
    for name, relative in archive.published.items():
        row, observed = native[name], readbacks[name]
        spec = archive.specs[name]
        recorded_path = PureWindowsPath(row["path"])
        origins = {PureWindowsPath(native[names[source]]["path"]) for source in archive.references.get(relative, ())}
        _require(_logical_document(relative).suffix.casefold() == _NATIVE_EXTENSIONS[target["cad"]][spec.kind]
                 and recorded_path.name.casefold() == PureWindowsPath(relative).name.casefold()
                 and observed["source"] == "cad" and observed["kind"] == row["kind"] == spec.kind
                 and row["sha256"] == archive.documents[relative] and recorded_path == PureWindowsPath(observed["file"])
                 and observed.get("unresolved_references", []) == []
                 and {PureWindowsPath(ref) for ref in observed.get("references", ())} == origins,
                 f"archive {revision} references or measurements differ for {name}")
        if revision == "C":
            _require(recorded_path == PureWindowsPath(stage["release"]).joinpath(*PurePosixPath(relative).parts),
                     f"C native readback came from a different release path for {name}")
        if isinstance(spec, DrawingSpec):
            _require(archive.references[relative] == {archive.published[spec.model]} and observed["view_count"] > 0
                     and observed["revision"] == revision and "drawing_regeneration_verification" in manifest["release_references"][relative],
                     f"archive {revision} lacks a revised and regenerated native drawing for {name}")
            pdf, _ = archive.drawing_pdfs[name]
            path = _file(root, pdf)
            sheet, views = tuple(row["sheet_size_mm"]), row["planned_views"]
            if revision == "C":
                inspection = manifest["release_references"][relative]["drawing_pdf_inspection"]
                fields = ("type", "origin_on_sheet", "size_mm")
                observed_plan = [tuple(view[key] for key in fields) for view in views]
                released_plan = [tuple(view[key] for key in fields) for view in inspection["planned_views"]]
                _require(observed_plan == released_plan and list(sheet) == inspection["planned_size_mm"],
                         f"C print plan differs from the archived drawing for {name}")
            model = archive.specs[spec.model]
            hole_evidence = {}
            if isinstance(model, PartSpec) and model.part_no == "ACP-01":
                with TemporaryDirectory(prefix="cadmcp-plate-print-") as temporary:
                    preview = Path(temporary) / "drawing.png"
                    figures = inspect_drawing_pdf(path, sheet, preview, expected_views=views)
                    right_y, excluded_y = {"A": (0, REISSUE_B_Y), "B": (REISSUE_B_Y, 0),
                                           "C": (REPLAY_C_Y, REISSUE_B_Y)}[revision]
                    hole_evidence = inspect_plate_hole_print(preview, figures["size_mm"], views,
                                                            right_y=right_y, excluded_y=excluded_y)
            else:
                figures = inspect_drawing_pdf(path, sheet, expected_views=views)
            printed[name] = {"file": f"{PORTABLE}/{revision}/archive/{pdf}", "page_count": figures["page_count"],
                             "views": [view["view"] for view in figures["printed_views"]],
                             **({"hole_contours": hole_evidence} if hole_evidence else {})}
            if layout := manifest["release_references"][relative].get("native_drawing_layout"):
                _require(len(layout["views"]) == observed["view_count"], f"archive {revision} native view count differs for {name}")
                printed[name]["native_view_outlines"] = layout["views"]
                if "projection" in layout:
                    printed[name]["native_projection"] = layout["projection"]
            if proof := archive.drawing_dimension_verifications.get(relative):
                printed[name]["native_dimensions"] = proof["measurements"]
    _require(len(archive.assembly_bom_verifications) == 1, f"archive {revision} lacks the fixture assembly workbook")
    return archive, manifest, printed


def _drawing_revision(spec, history):
    entry = history[-1]
    title = dict(spec.title_block, revision=entry["rev"])
    if entry["by"] and not title.get("designer"):
        title["designer"] = entry["by"]
    return spec.model_copy(update={"title_block": title, "revisions": history})


def verify_plate_revision(before, after, planned_views, *, prior_y, next_y):
    """Verify the work order's authorized hole move and preserve its registered dependencies."""
    plates = [name for name, spec in before.specs.items() if isinstance(spec, PartSpec) and spec.part_no == "ACP-01"]
    previous_revision = before.revision_history[-1]["rev"]
    revision = after.revision_history[-1]["rev"]
    _require(len(plates) == 1 and before.published.keys() == after.published.keys()
             and before.specs.keys() == after.specs.keys() == after.published.keys(),
             f"{previous_revision} and {revision} lack the same fixture documents")
    name, = plates
    original = before.specs[name]
    resolved = resolve_part(original)
    holes = plate_holes(resolved)
    right = [key for key, (center, _) in holes.items() if center == (25, prior_y)]
    _require(len(holes) == 2 and len(right) == 1, f"{previous_revision} does not contain the expected plate hole pattern")
    (group, index), = right
    revised, _, _ = move_plate_holes(original, resolved, [HoleMove(group=group, index=index, y=next_y)])
    _require(revised == after.specs[name], f"{revision} plate specification differs beyond the authorized hole move")
    prior_ids = {file: model for model, file in before.published.items()}
    next_ids = {file: model for model, file in after.published.items()}
    for other, spec in before.specs.items():
        prior_refs = {prior_ids[file] for file in before.references.get(before.published[other], ())}
        next_refs = {next_ids[file] for file in after.references.get(after.published[other], ())}
        _require(prior_refs == next_refs, f"{revision} unexpectedly changed the native dependencies of {other}")
        if isinstance(spec, DrawingSpec):
            expected = _drawing_revision(spec, after.revision_history)
            if spec.model == name and after.specs[other] != expected:
                configured = {view.type: view for view in spec.views}
                views = [configured.get(view) or ViewSpec(type=view) for view in planned_views[other]
                         if view in VIEW_AXES or view in {"iso", "flat_pattern"}]
                expected = expected.model_copy(update={"views": views})
            _require(after.specs[other] == expected, f"{revision} unexpectedly changed the drawing specification for {other}")
        elif other != name:
            _require(after.specs[other] == spec, f"{revision} unexpectedly changed the specification for {other}")
    return {"plate": name, "hole": {"group": group, "index": index, "from_mm": [25, prior_y], "to_mm": [25, next_y]}}


def verify_replay_drawing_content(before, after):
    def bom(release):
        names = {relative: name for name, relative in release.published.items()}
        return {names[drawing]: (proof["configuration"], [{**row, "file": names[row["file"]]} for row in proof["rows"]])
                for drawing, proof in release.assembly_bom_verifications.items()}

    def precision(release):
        names = {relative: name for name, relative in release.published.items()}
        result = {}
        for drawing, proof in release.drawing_tolerance_verifications.items():
            rows = precision_annotations(proof, frames="native_frames")
            _require(identified_annotation_targets(rows) == sum(row["references"] for row in rows),
                     f"CAD could not identify every tolerance leader attachment on {drawing}")
            result[names[drawing]] = tuple(proof.get(key) for key in ("expected_frames", "expected_datum_labels",
                                                                    "expected_surface_finishes"))
        return result

    _require(bom(before) == bom(after), "C changed the fixture's verified BOM rows or configuration")
    _require(precision(before) == precision(after), "C changed native drawing precision requirements")


def _verify_submission_builds(root, report, submission, cad):
    documents = submission.documents()
    builds = report["submitted_builds"]
    steps = report["steps"]
    positions = {step["result"]["name"]: i for i, step in enumerate(steps) if step["tool"] in _BUILD_TOOLS.values()}
    _require(positions.keys() == builds.keys() == documents.keys()
             and sum(step["tool"] in _BUILD_TOOLS.values() for step in steps) == len(documents),
             "initial native build inventory differs from the submitted documents")
    work = PureWindowsPath(report["workspace"]) / "work"
    part_names = {name for name, spec in documents.items() if isinstance(spec, PartSpec)}
    registered, digests = {}, {}
    for name, spec in documents.items():
        proof = builds[name]
        normalized = isinstance(spec, DrawingSpec) and spec.model in part_names and spec.broken_view and cad in FULL_LENGTH_PART_DRAWINGS
        fields = {"broken_view": False} if normalized else {}
        expected = spec.model_copy(update=fields) if fields else spec
        build, get = steps[positions[name]:positions[name] + 2]
        result, current = build["result"], get["result"]
        saved, native = proof["saved_specification"], proof["native_file"]
        relative = native["file"]
        document_path = work.joinpath(*PurePosixPath(relative).parts)
        _require(proof["kind"] == spec.kind and proof.get("normalized_fields", {}) == fields
                 and proof["submitted_sha256"] == sha256(spec.model_dump_json().encode("utf-8")).hexdigest()
                 and saved["file"] == f"submitted-builds/{name}.spec.json" and type(spec).model_validate_json(_file(root, saved["file"]).read_bytes()) == expected
                 and proof["native_artifact"] == {"file": f"submitted-builds/native/{relative}", "sha256": native["sha256"]}
                 and _logical_document(relative).suffix.casefold() == _NATIVE_EXTENSIONS[cad][spec.kind]
                 and _logical_document(relative).stem.casefold() == name.casefold(),
                 f"preserved specification or native artifact differs from the submitted build for {name}")
        _require(build["tool"] == _BUILD_TOOLS[spec.kind] and type(spec).model_validate(build["args"]["spec"]) == spec
                 and get["tool"] == "cad_get_model" and get["args"] == {"name": name}
                 and result["regen"]["status"] != "errors" and result["rules"]["passed"] is True
                 and all(row["ok"] is True and row["name"] == name and row["kind"] == spec.kind
                         and PureWindowsPath(row["file"]) == document_path for row in (result, current))
                 and type(spec).model_validate(current["spec"]) == expected,
                 f"MCP build or registration did not use the approved input for {name}")
        registered[name], digests[name] = expected, saved["sha256"]
    return registered, digests


def _verify_intake(output, report, a, b, cad):
    specification = report.get("specification", {"source": "fixture"})
    source = specification["source"]
    portable = report["portable_evidence"]
    _require(source in {"fixture", "model", "submitted"}, "invalid acceptance submission source")
    if source == "fixture":
        _require("intake" not in portable and "submitted_builds" not in report, "fixture reports cannot include submitted builds")
        return {"source": source}
    if portable["schema_version"] == 1:
        return {"source": source, "verification": "legacy_package_without_intake"}
    root = output / PORTABLE / "intake"
    hashes = _intake_files(root, report)
    _require(portable["intake"] == hashes, "portable intake inventory differs from the acceptance report")
    _check_package(root, hashes)
    result = {"source": source, "verification": "submitted_documents", "submission_sha256": specification["sha256"]}
    if source == "model":
        details = specification["authoring"]
        brief = _file(root, details["work_order"]["file"]).read_bytes().decode("utf-8")
        submission, origin, _ = verify_authoring_evidence(root / "authoring", brief)
        accepted = origin["attempts"][-1]
        _require(details["cad"] == origin["cad"] == cad and details["reported_model"] == accepted.get("model")
                 and details["requested_model"] == origin["requested_model"] and details["accepted_attempt"] == accepted["number"]
                 and details["prompt_sha256"] == origin["prompt"]["sha256"] and details["work_order"]["sha256"] == origin["brief_sha256"]
                 and specification["sha256"] == origin["submission"]["sha256"], "authoring input was recorded for a different model, prompt or CAD")
        result.update(requested_model=origin["requested_model"], reported_model=accepted.get("model"),
                      accepted_attempt=accepted["number"], work_order_sha256=origin["brief_sha256"])
    else:
        submission = CommercialSubmission.model_validate_json(_file(root, specification["file"]).read_bytes())
        submission.check_work_order(WORK_ORDER_PAD_COUNTS[cad], cad=cad)
    expected, previous = _verify_submission_builds(root, report, submission, cad)
    for name, param, value in ((submission.plate.name, "Thickness", 12), (submission.shaft.name, "SeatLength", 22),
                               (submission.assembly.name, "Seat", -6)):
        spec = expected[name]
        expected[name] = spec.model_copy(update={"parameters": {**spec.parameters, param: value}})
    for name, spec in expected.items():
        if isinstance(spec, DrawingSpec):
            expected[name] = _drawing_revision(spec, a.revision_history)
    _require(expected == a.specs, "A changed a submitted specification beyond the authorized work-order edits")

    for revision, stage, release in (("A", report, a), ("B", report["reissue"], b)):
        proofs = stage["released_specifications"]
        _require(proofs.keys() == release.specs.keys(), f"{revision} submission lineage lacks published specifications")
        for name, spec in release.specs.items():
            filename = f"{name}.spec.json"
            proof = proofs[name]
            _require(proof["kind"] == spec.kind and proof["file"] == f"specifications/{revision}/{filename}"
                     and proof["sha256"] == release.spec_files[filename] and proof["previous_sha256"] == previous[name],
                     f"{revision} specification lineage differs from the actual builds and releases for {name}")
            previous[name] = proof["sha256"]
    return {**result, "documents": len(expected)}


def _verify_project_parameter_steps(report, manifest, assembly, shaft, drawings):
    batch = "cad_set_project_parameters"
    updates = {assembly: {"Seat": -6}, shaft: {"SeatLength": 22}}
    args = {"updates": updates, "require_clear_assemblies": True}
    bad_args = {**args, "updates": {**updates, assembly: {"Seat": -4}}}
    pdf_proofs = report.get("project_drawing_pdfs", {})
    if pdf_proofs:
        args["verify_drawing_pdfs"] = True
    dimension_proofs = report.get("project_drawing_dimension_verifications")
    if dimension_proofs is not None:
        args["verify_drawing_dimensions"] = True
    steps = report["steps"]
    stop, = [index for index, step in enumerate(steps)
             if step["tool"] == "cad_change_commit" and step["args"]["revision"] == "A"]
    attempts = [index for index, step in enumerate(steps) if step["tool"] == batch]
    _require(len(attempts) == 3 and attempts[-1] < stop, "A lacks the rejection, preview and successful parameter batch")
    rejected, preview, applied = (steps[index] for index in attempts)
    proof = report["project_interference_verification"]
    error = report["project_interference_rollback"]["rejected"]
    preflight = report["project_parameter_preflight"]
    result = applied["result"]
    _require(rejected["args"] == bad_args and rejected["result"] == {"ok": False, "error": error}
             and error["code"] == "CHECKS_NOT_PASSED"
             and error["message"] == f"{assembly} has native interference after the parameter change",
             "parameter rejection does not identify the deliberately intersecting native placement")
    _require(preview["args"] == {**args, "dry_run": True} and preview["result"] == preflight
             and preflight["ok"] is True and preflight["applied"] is False
             and preflight["check_level"] == "specification"
             and preflight["planned_interference_checks"] == [assembly]
             and set(preflight["planned_dependents"]) == {drawings[assembly], drawings[shaft]},
             "parameter preview does not cover the revised assembly and its drawings")
    for model, reference, size in ((assembly, "overall_z", 18), (shaft, "step0_len", 22)):
        dimensions = preflight["planned_models"][drawings[model]]["plan"]["dimensions"]
        _require([row["value"] for row in dimensions if row["ref"] == reference] == [size],
                 f"parameter preview has the wrong drawing dimension for {model}: {reference}")
    rebuilt = {drawings[assembly], drawings[shaft]}
    _require(applied["args"] == args and result["ok"] is True and result["applied"] is True
             and result["rebuilt_order"] == preflight["planned_order"]
             and len(result["rebuilt_order"]) == 4 and set(result["rebuilt_order"]) == {assembly, shaft, *rebuilt}
             and len(result["rebuilt_dependents"]) == 2 and set(result["rebuilt_dependents"]) == rebuilt
             and result["assembly_verification"] == {assembly: proof},
             "applied parameter batch differs from its preview or native interference proof")
    drawing_checks = {}
    if pdf_proofs:
        _require(pdf_proofs.keys() == rebuilt and set(preflight["planned_pdf_checks"]) == rebuilt,
                 "parameter batch did not plan and verify both working PDFs")
        drawing_checks = {"drawing_pdfs": {name: row["file"] for name, row in pdf_proofs.items()},
                        "drawing_pdf_inspection": {name: {key: value for key, value in row.items() if key != "file"}
                                                   for name, row in pdf_proofs.items()}}
        _require(all(result.get(key) == value for key, value in drawing_checks.items()),
                 "working PDF evidence differs from the applied parameter batch")
    if dimension_proofs is not None:
        _require(dimension_proofs.keys() == rebuilt and set(preflight["planned_dimension_checks"]) == rebuilt
                 and result.get("drawing_dimension_verifications") == dimension_proofs,
                 "parameter batch did not plan and verify dimensions for both working drawings")
        reviews = [step for step in steps[attempts[-1] + 1:stop] if step["tool"] == "cad_verify_drawing"]
        recorded_reviews = report["project_drawing_native_checks"]
        _require(len(reviews) == len(dimension_proofs) and recorded_reviews.keys() == dimension_proofs.keys()
                 and {row["args"]["name"]: row["result"] for row in reviews} == recorded_reviews
                 and all(matches_project_drawing_review(report["target"]["cad"], proof, recorded_reviews[name])
                         for name, proof in dimension_proofs.items()),
                 "independent drawing readback differs from the applied dimension verification")
        drawing_checks["drawing_dimension_verifications"] = dimension_proofs
    measurements = [step["result"] for step in steps[attempts[-1] + 1:stop]
                    if step["tool"] == "cad_check_interference" and step["args"] == {"file": proof["file"]}]
    _require(measurements == [proof] and report["bom"]["native_sha256"] == proof["native_sha256"],
             "independent interference measurement or BOM used different native files")
    history = manifest["history"]
    entries = [index for index, row in enumerate(history) if row["op"] == "set_project_parameters"]
    _require(len(entries) == 1 and entries[0] > 0, "A archive history lacks the protected parameter batch")
    index = entries[0]
    checkpoint = result["rollback_to"]
    _require(type(checkpoint) is int and checkpoint > 1 and history[index]["args"] == args
             and history[index]["result"] == {"rebuilt": result["rebuilt_order"], "rollback_to": checkpoint,
                                              "assembly_verification": {assembly: proof}, **drawing_checks}
             and history[index - 1]["op"] == "rollback" and history[index - 1]["args"] == {"to": checkpoint - 1},
             "A archive history did not record the rollback and successful parameter batch")
    return error["details"]["assembly_verification"]


def _verify_project_assembly_measurement(report, proof, archived, manifest, assembly):
    owner = archived.published[assembly]
    measured = _workspace_hashes(report, proof["native_sha256"])
    source, = _workspace_hashes(report, {proof["file"]: None})
    references = _workspace_hashes(report, dict.fromkeys(proof["references"]))
    _require(proof["ok"] is True and proof["method"] == "exact" and proof["workspace_file"] == source
             and source in measured and set(references) == measured.keys() - {source}
             and len(proof["references"]) == len(references) and all(map(_is_digest, measured.values())),
             "native interference evidence has incomplete or invalid file identities")
    expected = _reachable_documents(owner, archived.references)
    names = {_logical_document(relative).as_posix().casefold(): relative for relative in expected}
    files = {_logical_document(relative).as_posix().casefold(): relative for relative in measured}
    _require(files.keys() == names.keys() and len(files) == len(measured) and files[_logical_document(owner).as_posix().casefold()] == source,
             "native interference measurement did not load exactly the archived assembly and components")
    for logical, relative in files.items():
        native = names[logical]
        record = manifest["release_references"].get(native, {})
        digest = record.get("work_sha256", archived.documents[native])
        _require((native == owner or measured[relative] == digest)
                 and ("work_sha256" not in record or record.get("sha256") == archived.documents[native]),
                 f"interference measurement used a different native component from A: {relative}")
    hits = measured_interferences(assembly, proof)
    _require(type(proof["count"]) is int and proof["count"] == len(proof["interferences"]),
             "native interference count differs from measured results")
    return source, measured, hits


def _verify_project_drawing_pdfs(output, report, archive, manifest):
    prints = {}
    definitions = {row["name"]: row for row in report["native_files"] if row["kind"] == "drawing"}

    def logical(relative):
        return _logical_document(relative).as_posix().casefold()

    def layout(views):
        return [tuple(view[key] for key in ("type", "origin_on_sheet", "size_mm")) for view in views]

    for name, printing in report.get("project_drawing_pdfs", {}).items():
        owner = archive.published[name]
        reached = _reachable_documents(owner, archive.references)
        expected = {logical(relative): manifest["release_references"].get(relative, {}).get("work_sha256", archive.documents[relative])
                    for relative in reached}
        hashes = _workspace_hashes(report, printing["native_sha256"])
        drawing, = _workspace_hashes(report, {printing["drawing_file"]: None})
        _require(not printing["external_native_sha256"] and drawing in hashes and logical(drawing) == logical(owner)
                 and len(hashes) == len(expected) and {logical(relative): digest for relative, digest in hashes.items()} == expected,
                 f"{name} work PDF was exported from different native files than A")

        loaded = _workspace_hashes(report, printing["loaded_native_references"])
        actual_graph = {logical(relative): set(map(logical, _workspace_hashes(report, dict.fromkeys(children))))
                        for relative, children in loaded.items()}
        expected_graph = {logical(relative): set(map(logical, archive.references[relative]))
                          for relative in reached if archive.references.get(relative)}
        _require(actual_graph == expected_graph, f"{name} work PDF loaded different native references than A")

        pdf, = _workspace_hashes(report, {printing["file"]: printing["sha256"]})
        plan = definitions[name]
        _require(pdf == PurePosixPath(drawing).with_name(f"{name}.pdf").as_posix()
                 and printing["planned_size_mm"] == plan["sheet_size_mm"]
                 and layout(printing["planned_views"]) == layout(plan["planned_views"]),
                 f"{name} work PDF uses a different print plan than A")
        source = _file(output / PROJECT_PARAMETERS / "verified", pdf)
        rendered = inspect_drawing_pdf(source, tuple(plan["sheet_size_mm"]), expected_views=printing["planned_views"])
        views = [row["view"] for row in rendered["printed_views"]]
        _require(rendered["page_count"] == printing["page_count"] and views == [row["view"] for row in printing["printed_views"]],
                 f"{name} work PDF did not render its verified drawing views")
        prints[name] = {"file": f"{PROJECT_PARAMETERS}/verified/{pdf}", "views": views}
    return prints


def _measurements_for_independent_readback(cad, measurements):
    if cad != "solidworks":
        return measurements
    # Separate SolidWorks sessions can encode the same entity differently. The live release compares the tokens.
    return [{key: value for key, value in row.items() if key != "attachment_targets"} for row in measurements]


def matches_project_drawing_review(cad, proof, review):
    basis = {key: value for key, value in proof.items() if key not in {"planned_lengths", "dimensions"}}
    observed = {key: value for key, value in review.items() if key != "dimensions"}
    return (basis == observed and _measurements_for_independent_readback(cad, proof["dimensions"])
            == _measurements_for_independent_readback(cad, review["dimensions"]))


def _verify_project_drawing_dimensions(report, archive):
    verified = {}
    cad = report["target"]["cad"]
    previews = report["project_parameter_preflight"]["planned_models"]
    for name, proof in report.get("project_drawing_dimension_verifications", {}).items():
        pdf = report["project_drawing_pdfs"][name]
        _require(proof["ok"] is True and proof["name"] == name and proof["file"] == pdf["drawing_file"]
                 and not proof["external_native_sha256"] and proof["native_sha256"] == pdf["native_sha256"],
                 f"{name} work dimensions and PDF used different native inputs")
        verify_native_drawing_layout(proof["layout"], pdf["planned_size_mm"], archive.specs[name].projection)
        planned, measured = proof["planned_lengths"], proof["dimensions"]
        preview = [row for row in previews[name]["plan"]["dimensions"] if is_audited_drawing_length(row["ref"])]
        _require(len(planned) == len(preview)
                 and planned == {row["ref"]: {"view": row["view"], "value_mm": row["value"]} for row in preview},
                 f"{name} native dimension proof differs from the parameter preview")
        verify_drawing_length_measurements(planned, measured)
        if archived := archive.drawing_dimension_verifications.get(archive.published[name]):
            _require(planned == archived["planned_lengths"], f"{name} native length requirements differ from A")
            initial = _measurements_for_independent_readback(cad, measured)
            verify_drawing_length_bindings(planned, initial, _measurements_for_independent_readback(cad, archived["measurements"]))
            if working := archived.get("working"):
                _require(working["native_sha256"] == _workspace_hashes(report, proof["native_sha256"]),
                         f"{name} release was prepared from different working native inputs than the batch")
                verify_drawing_length_bindings(planned, initial, _measurements_for_independent_readback(cad, working["measurements"]))
        verified[name] = measured
    return verified


def _verify_project_parameters(output, report, archive, manifest):
    portable = report["portable_evidence"]
    if portable["schema_version"] < 3:
        _require("project_interference_rollback" not in report and "project_parameters" not in portable
                 and not any(row["op"] == "set_project_parameters" and row["args"].get("require_clear_assemblies")
                             for row in manifest.get("history", ())),
                 "portable evidence is missing the project parameter snapshots")
        return {"verification": "legacy_package_without_project_parameters"}
    roles = {spec.part_no: name for name, spec in archive.specs.items() if not isinstance(spec, DrawingSpec)}
    assembly, shaft = roles["ACP-00"], roles["ACP-03"]
    _require(archive.references[archive.published[assembly]] == {archive.published[roles["ACP-01"]], archive.published[roles["ACP-02"]]},
             "A assembly does not reference the expected plate and pad")
    drawings = {spec.model: name for name, spec in archive.specs.items() if isinstance(spec, DrawingSpec)}
    phases = _project_parameter_files(report)
    _require(portable["project_parameters"] == phases and phases["before"] == phases["restored"],
             "parameter rollback did not restore the original work inventory and checksums")
    for stage, hashes in phases.items():
        _check_package(output / PROJECT_PARAMETERS / stage, hashes)
    before = phases["before"]
    snapshot = output / PROJECT_PARAMETERS / "before"
    drawing_pdf = f"{drawings[assembly]}.pdf"
    _require(drawing_pdf in before and has_pdf_signature(_file(snapshot, drawing_pdf)),
             "parameter rollback did not preserve the working assembly PDF")
    for name in (assembly, shaft, drawings[assembly], drawings[shaft]):
        native = _logical_document(archive.published[name]).as_posix().casefold()
        _require(any(_logical_document(path).as_posix().casefold() == native for path in before),
                 f"parameter rollback lacks the original native file for {name}")
        saved = archive.specs[name]
        path = _file(snapshot, f"{name}.spec.json")
        original = type(saved).model_validate_json(path.read_bytes())
        if isinstance(original, DrawingSpec):
            revised = _drawing_revision(original, archive.revision_history)
        else:
            param, old, new = ("Seat", -8, -6) if name == assembly else ("SeatLength", 20, 22)
            _require(original.parameters[param] == old, f"parameter rollback has the wrong original value of {name}.{param}")
            revised = original.model_copy(update={"parameters": {**original.parameters, param: new}})
        _require(revised == saved, f"parameter batch did not preserve the rest of the recorded specification for {name}")

    failed = _verify_project_parameter_steps(report, manifest, assembly, shaft, drawings)
    proof = report["project_interference_verification"]
    bad_file, bad_inputs, hits = _verify_project_assembly_measurement(report, failed, archive, manifest, assembly)
    good_file, good_inputs, clear = _verify_project_assembly_measurement(report, proof, archive, manifest, assembly)
    volume = sum(row["volume_mm3"] for row in hits.values())
    _require(len(hits) == 1 and math.isclose(volume, 720.0, rel_tol=0, abs_tol=.1)
             and not clear and bad_inputs[bad_file] != good_inputs[good_file]
             and {path: digest for path, digest in bad_inputs.items() if path != bad_file}
             == {path: digest for path, digest in good_inputs.items() if path != good_file}
             and all(before.get(path) == digest for path, digest in good_inputs.items() if path != good_file),
             "parameter batch did not measure the expected overlap and then clear it with the same components")
    native = archive.published[assembly]
    record = manifest["release_references"][native]
    _require(good_inputs[good_file] == record.get("work_sha256", archive.documents[native]),
             "successful interference check measured a different assembly from A")
    prints = _verify_project_drawing_pdfs(output, report, archive, manifest)
    dimensions = _verify_project_drawing_dimensions(report, archive)
    return {"verification": "project_parameter_artifacts", "assembly": assembly, "rejected_overlap_mm3": round(volume, 3),
            "verified_components": len(good_inputs) - 1, "restored_files": len(before),
            **({"working_drawing_pdfs": prints} if prints else {}),
            **({"working_drawing_dimensions": dimensions} if dimensions else {})}


def verify_portable_evidence(output: Path, report: dict) -> dict:
    """Independently verify Windows acceptance file contents without loading CAD documents."""
    output = output.resolve()
    target = report["target"]
    cad = target["cad"]
    _require(report["status"] == "evidence_collected" and "error" not in report and report["reissue"]["verified"] is True
             and cad in _TARGETS and target["adapter"] == _TARGETS[cad], "report is not a completed SolidWorks or Creo acceptance")
    portable = report["portable_evidence"]
    inventory = portable["revisions"]
    _require(portable["schema_version"] in {1, 2, 3} and inventory.keys() == {"A", "B"}, "portable evidence must contain revisions A and B")
    # Read project identity from the supplied manifest, then require both releases and both transfers to agree.
    first, _ = _json_report(output, f"{PORTABLE}/A/archive/{MANIFEST}")
    project = first["project"]
    _require(_component(project), "invalid acceptance project name")
    results, releases, records, receipts = {}, {}, {}, {}
    for revision, stage in (("A", report), ("B", report["reissue"])):
        folder = output / PORTABLE / revision
        digest = inventory[revision]["archive_manifest_sha256"]
        _require(digest == stage["mcp_delivery"]["archive_manifest_sha256"], f"archive {revision} differs from its delivery")
        release, manifest, prints = _verify_archive(folder / "archive", stage, revision, project, target, digest)
        sent = _verify_receipt(folder / "sent", release, manifest, target, inventory[revision]["sent_report_sha256"])
        receipt, received = _verify_receipt(folder / "received", release, manifest, target, inventory[revision]["received_report_sha256"], sent)
        _require(received == stage["mcp_delivery"]["receive_report_sha256"], f"{revision} recorded receipt checksum differs")
        releases[revision], records[revision] = release, manifest
        receipts[revision] = receipt
        results[revision] = {"archive_manifest_sha256": release.manifest_sha256, "received_report_sha256": received,
                             "native_files": len(release.documents), "printed_drawings": prints,
                             "critical_dimension_attachments": _critical_dimension_attachments(
                                 release, release.drawing_dimension_verifications,
                                 sent[0].get("drawing_dimension_verifications", {}), receipt.get("drawing_dimension_verifications", {}),
                                 include_working=True)}
    previous, current = records["A"], records["B"]
    a, b = releases["A"], releases["B"]
    source = results["A"]["received_report_sha256"]
    _require(current.get("base_revision") == "A" and len(a.revision_history) == 1 and b.revision_history[:-1] == a.revision_history
             and current.get("base_delivery") == {"delivery_report_sha256": source, "archive_manifest_sha256": a.manifest_sha256}
             and report["reissue"]["archive_a_sha256"] == {**archive_file_hashes(previous), MANIFEST: a.manifest_sha256},
             "B does not identify the actual received A revision")
    restored = inventory["A"].get("restored_work_sha256")
    _require(restored == report["reissue"].get("restored_work_sha256"), "A restored work inventory differs from the reissue report")
    snapshot = output / PORTABLE / "A" / "restored"
    _require((restored is not None) == snapshot.exists(), "A restored work inventory differs from the portable package")
    reissue = {"base_receipt_sha256": source}
    if restored is not None:
        reissue["restored_work"] = _verify_restored_work(snapshot, restored, a, receipts["A"], source, current)
    views = {row["name"]: [view["type"] for view in row["planned_views"]]
             for row in report["native_files"] if row["kind"] == "drawing"}
    return {"status": "verified", "verification": "portable_artifacts", "project": project, "cad": cad,
            "revisions": results, "intake": _verify_intake(output, report, a, b, cad),
            "project_parameters": _verify_project_parameters(output, report, a, previous),
            "reissue": {**reissue, **verify_plate_revision(a, b, views, prior_y=0, next_y=REISSUE_B_Y)}}


def _verify_replay_readback(before_stage, stage, release, plate):
    observed = stage["native_readback"]
    baseline = before_stage["native_readback"]
    _require(all(row.get("readonly") is True for row in observed.values()), "C readback was not read-only")
    holes = sorted(observed[plate]["holes"], key=lambda row: row["center_mm"])
    volume = (80 * 50 - 2 * math.pi * 3.5 ** 2) * 12
    _require(math.isclose(observed[plate]["volume_mm3"], volume, rel_tol=0, abs_tol=.2), "C plate volume differs from the work order")
    _require(len(holes) == 2 and all(row["name"] == "Mount" and math.isclose(row["diameter_mm"], 7, abs_tol=.02)
                and math.dist(row["center_mm"], center) <= .02 and math.dist(row["depth_bounds_mm"], (0, 12)) <= .02
                for row, center in zip(holes, ((-25, 0), (25, REPLAY_C_Y)))), "C native readback shows the wrong plate holes")
    fields = ("rev", "description", "date", "by")

    def row_values(values):
        return tuple(value.replace("\r\n", "\n").strip() for value in values)

    expected = {row_values(entry[key] for key in fields) for entry in release.revision_history}
    for name, spec in release.specs.items():
        if not isinstance(spec, DrawingSpec):
            continue
        row = observed[name]
        revisions = row["revision_rows"]
        _require(not row.get("dangling") and row["view_count"] == baseline[name]["view_count"]
                 and len(revisions) == len(expected) and {row_values(entry) for entry in revisions} == expected,
                 f"C native drawing readback lost views or revision rows for {name}")
        if spec.model == plate:
            dimensions = [(dim["kind"], dim["value_mm"]) for dim in row["dimensions"]
                          if dim.get("associative") is True and dim.get("nominal") is True]
            required = (("linear", 80), ("linear", 50), ("linear", 12), ("ordinate", 15),
                        ("ordinate", 65), ("ordinate", 25), ("ordinate", 25 + REPLAY_C_Y))
            _require(all(any(kind == expected_kind and math.isclose(value, mm, abs_tol=.02) for kind, value in dimensions)
                         for expected_kind, mm in required), "C plate drawing lost associative dimensions")


def verify_portable_replay(source: Path, acceptance: dict, output: Path, report: dict) -> dict:
    """Verify the copied sender and recipient packages with their reports, without CAD."""
    offline = verify_portable_evidence(source, acceptance)
    target = report["receiver_target"]
    project = offline["project"]
    _require(report["status"] == "verified" and "error" not in report and report["project"] == project
             and report["sender_target"] == acceptance["target"] and target["cad"] == offline["cad"]
             and target["adapter"] == _TARGETS[offline["cad"]], "report is not a completed recipient replay of the supplied acceptance")
    source, output = source.resolve(), output.resolve()
    b = source / PORTABLE / "B"
    base = report["base_delivery"]
    manifest_b, digest_b = _json_report(b / "archive", MANIFEST)
    sent, sent_digest = _json_report(b / "sent", RECEIPT)
    _require(digest_b == offline["revisions"]["B"]["archive_manifest_sha256"] == base["archive_manifest_sha256"]
             and sent_digest == base["sender_report_sha256"] == acceptance["portable_evidence"]["revisions"]["B"]["sent_report_sha256"],
             "recipient replay identified a different B archive or sender package")
    before = PublishedRevision.from_report(Policy(b / "archive", b / "archive"), b / "archive", project, "B", manifest_b, digest_b)
    received, received_sha = _verify_receipt(output / PORTABLE / "B" / "received", before, manifest_b, target,
                                            base["delivery_report_sha256"], (sent, sent_digest))
    _require(PureWindowsPath(base["receipt"]) == PureWindowsPath(received["prepared_at"]) / RECEIPT,
             "recipient replay used a different local B receipt")

    stage = report["revision_c"]
    after, manifest_c, prints = _verify_archive(output / PORTABLE / "C" / "archive", stage, "C", project, target,
                                                stage["sha256"][MANIFEST])
    _require(not before.drawing_dimension_verifications or after.drawing_dimension_verifications,
             "C is missing the native dimension verification performed for B")
    lineage = {"archive_manifest_sha256": digest_b, "delivery_report_sha256": received_sha}
    restorations = [entry for entry in manifest_c["history"] if entry["op"] == "restore_delivery"]
    _require(stage["sha256"] == {**archive_file_hashes(manifest_c), MANIFEST: after.manifest_sha256}
             and manifest_c.get("base_revision") == "B" and manifest_c.get("base_delivery") == lineage
             and len(restorations) == 1 and restorations[0]["args"] == lineage
             and after.revision_history[:-1] == before.revision_history and after.revision_history[-1]["rev"] == "C",
             "C archive does not identify the actual received B revision")
    baseline = acceptance["reissue"]
    views = {row["name"]: [view["type"] for view in row["planned_views"]] for row in baseline["native_files"] if row["kind"] == "drawing"}
    change = verify_plate_revision(before, after, views, prior_y=REISSUE_B_Y, next_y=REPLAY_C_Y)
    _require(change == stage["change"], "C report identifies a different design change")
    _require({name: row["views"] for name, row in prints.items()} == views, "C prints the wrong projection views")
    verify_replay_drawing_content(before, after)
    _verify_replay_readback(baseline, stage, after, change["plate"])
    restored = report.get("restored_work_sha256")
    _require(restored is not None or "restored_work" not in offline["reissue"], "receiver replay lacks its restored B workspace snapshot")
    snapshot = output / PORTABLE / "B" / "restored"
    _require((restored is not None) == snapshot.exists(), "B restored work inventory differs from the portable package")
    if restored is not None:
        change["restored_work"] = _verify_restored_work(snapshot, restored, before, received, received_sha, manifest_c)
    return {"status": "verified", "verification": "portable_recipient_artifacts", "project": project, "cad": target["cad"],
            "intake": offline["intake"], "project_parameters": offline["project_parameters"],
            "revisions": {**offline["revisions"], "C": {"archive_manifest_sha256": after.manifest_sha256,
                          "base_archive_manifest_sha256": digest_b, "base_receipt_sha256": received_sha,
                          "native_files": len(after.documents), "printed_drawings": prints,
                          "critical_dimension_attachments": _critical_dimension_attachments(
                              after, after.drawing_dimension_verifications, include_working=True)}}, "replay": change}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--replay", type=Path, help="optional portable recipient replay directory")
    args = parser.parse_args()
    try:
        report, _ = _json_report(args.evidence.resolve(), "acceptance.json")
        if args.replay is None:
            result = verify_portable_evidence(args.evidence, report)
        else:
            replay, _ = _json_report(args.replay.resolve(), REPLAY_REPORT)
            result = verify_portable_replay(args.evidence, report, args.replay, replay)
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, AttributeError, IndexError, OverflowError, CadError) as exc:
        result = {"status": "failed", "error": str(exc)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(result["status"] != "verified")


if __name__ == "__main__":
    raise SystemExit(main())
