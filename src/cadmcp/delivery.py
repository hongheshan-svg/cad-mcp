"""Prepare and check a native copy of a published project at its delivery path."""
from __future__ import annotations

import json
import math
import shutil
from collections import Counter
from collections.abc import Iterable, Mapping, Set
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from .annotation_refs import (identified_annotation_targets, precision_annotations, verify_datum_tags, verify_surface_finishes,
                              verify_tolerance_frames)
from .assembly_quality import read_saved_datums
from .bom_export import Coder
from .changeset import _sha256
from .drawing_quality import (native_drawing_lengths, revised_native_print_views, verify_drawing_length_bindings,
                              verify_drawing_length_measurements)
from .errors import CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, POLICY_DENIED, CadError
from .native_bom import drawing_bom_rows, read_native_bom
from .pdf_delivery import compare_drawing_pdf, has_pdf_signature, inspect_drawing_pdf, verify_ordinate_print_replay
from .release import (ExternalNativeReferences, PublishedRevision, _component, _file, _is_digest, _reachable_documents,
                      assembly_bom_filename, is_calculation_artifact, validate_revision_history, verify_assembly_bom_artifact,
                      verify_calculation_files, verify_flat_dxf_artifact, verify_native_drawing_layout, verify_native_print_layout)
from .versioning import decide_open

REPORT = "delivery_report.json"
REPORT_TEMP = ".delivery_report.tmp"
SCHEMA_VERSION = 1
DRAWING_FIELDS = ("view_count", "revision", "revision_rows", "revision_table", "native_bom", "note_texts")


def _dimensions(result: dict) -> Counter:
    return Counter((item.get("sheet"), item.get("view"), item["kind"], round(item["value_mm"], 4))
                   for item in result.get("dimensions", ())
                   if item.get("associative") is True and item.get("nominal") is True)


def _assembly_state(result: dict, relative: str) -> dict:
    state = result.get("assembly_state")
    if (not isinstance(state, dict) or not state.get("occurrences")
            or any(not isinstance(state.get(field), (list, tuple)) for field in ("occurrences", "features", "constraints"))):
        raise ValueError(f"missing native assembly placement or constraint evidence for {relative}")
    return json.loads(json.dumps(state, allow_nan=False))


def _verify_content(original: dict, copy: dict, relative: str) -> None:
    if original["kind"] != copy["kind"]:
        raise ValueError(f"delivered native document kind changed for {relative}")
    if original["kind"] == "drawing":
        if type(original.get("view_count")) is not int or original["view_count"] < 1:
            raise ValueError(f"no native drawing views in {relative}")
        for field in DRAWING_FIELDS:
            if original.get(field) != copy.get(field):
                raise ValueError(f"delivered drawing {relative} changed its native {field}")
        if _dimensions(original) != _dimensions(copy):
            raise ValueError(f"delivered drawing {relative} changed its associative dimensions")
    else:
        before, after = original["bbox_mm"], copy["bbox_mm"]
        if len(before) != 3 or len(after) != 3 or any(not math.isclose(a, b, abs_tol=.02, rel_tol=0)
                                                       for a, b in zip(before, after, strict=True)):
            raise ValueError(f"delivered model {relative} changed its native bounds")
        if original["kind"] == "part" and not math.isclose(original["volume_mm3"], copy["volume_mm3"], rel_tol=5e-6, abs_tol=.2):
            raise ValueError(f"delivered part {relative} changed its native volume")
        if original["kind"] == "assembly":
            expected, observed = _assembly_state(original, relative), _assembly_state(copy, relative)
            if expected["occurrences"] != observed["occurrences"]:
                raise ValueError(f"delivered assembly {relative} changed its native occurrences or placements")
            if expected["features"] != observed["features"] or expected["constraints"] != observed["constraints"]:
                raise ValueError(f"delivered assembly {relative} changed its native assembly features or constraints")


def verify_restored_content(expected: dict, observed: dict, relative: str) -> None:
    try:
        _verify_content(expected, observed, relative)
    except (ValueError, TypeError, KeyError) as exc:
        raise CadError(CHECKS_NOT_PASSED, f"native workspace differs from the received delivery for {relative}", hint=str(exc)) from exc


def _check_digest(root: Path, relative: str, digest: str) -> None:
    if _sha256(_file(root, relative)) != digest:
        raise ValueError(f"{relative} differs from its recorded SHA-256 in {root}")


def verify_relocated_drawing_dimensions(drawing: str, proof: dict, native: dict, digests: Mapping[str, str], *,
                                        adapter, path: Path, references: set[Path]) -> dict:
    planned = proof["planned_lengths"]
    try:
        measured = native_drawing_lengths(planned, native.get("dimensions"),
                                          overall_bindings=native.get("overall_dimension_bindings"))
        measured = verify_drawing_length_bindings(
            planned, proof["measurements"], measured,
            match_targets=lambda changed: adapter.match_drawing_length_targets(path, references, changed))
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as exc:
        raise ValueError(f"drawing {drawing} lost a verified native dimension: {exc}") from exc
    return {**proof, "measurements": measured, "native_sha256": {name: digests[name] for name in proof["native_sha256"]}}


def _check_dimension_report(report: dict, native: Iterable[str], companions: Mapping[str, tuple[str, str]]) -> None:
    if "drawing_dimension_verifications" not in report:
        return
    files, proofs = report["files"], report["drawing_dimension_verifications"]
    basis = report.get("continuation")
    drawings = ({basis["published_files"][row["name"]] for row in basis["models"] if row["kind"] == "drawing"}
                if basis is not None else set(proofs))
    if not proofs or proofs.keys() != drawings or not drawings <= companions.keys():
        raise ValueError("native dimension verification inventory differs from the delivered drawings")
    references = {name: files[name]["references"] for name in native}
    registered = {file: name for name, file in basis["published_files"].items()} if basis is not None else {}
    for drawing, proof in proofs.items():
        scope = _reachable_documents(drawing, references)
        specs = ({f"{registered[name]}.spec.json" for name in scope & registered.keys()}
                 if basis is not None else proof["spec_sha256"].keys())
        if (proof["native_sha256"] != {name: files[name]["sha256"] for name in scope} or proof["external_native_sha256"] != {}
                or proof["spec_sha256"] != {name: files[name]["sha256"] for name in specs}
                or proof["pdf_sha256"] != companions[drawing][1]):
            raise ValueError(f"native dimension proof differs from the delivered drawing or its inputs for {drawing}")
        if "working" in proof:
            verify_drawing_length_bindings(proof["planned_lengths"], proof["working"]["measurements"], proof["measurements"])
        else:
            verify_drawing_length_measurements(proof["planned_lengths"], proof["measurements"])


def _drawing_pdfs(report: dict) -> dict[str, str]:
    if "continuation" in report:
        basis = report["continuation"]
        pairs = [(basis["published_files"].get(name, name), pdf) for name, pdf in basis["drawing_pdfs"].items()]
        if len(dict(pairs)) != len(pairs):
            raise ValueError("duplicate companion PDFs for one delivered drawing")
        return dict(pairs)
    return {name: proof["pdf"]["file"] for name, proof in report.get("drawing_print_verifications", {}).items()}


def _companion_pdfs(records: dict, drawings: dict[str, str]) -> dict[str, tuple[str, str]]:
    if len(set(drawings.values())) != len(drawings):
        raise ValueError("companion PDF is shared by multiple delivered drawings")
    companions = {}
    for drawing, pdf in drawings.items():
        if (records[drawing].get("kind") != "drawing" or "kind" in records[pdf] or Path(pdf).suffix.casefold() != ".pdf"
                or records[pdf]["archive_sha256"] != records[pdf]["sha256"]):
            raise ValueError(f"invalid companion PDF for delivered drawing {drawing}")
        companions[drawing] = (pdf, records[pdf]["sha256"])
    return companions


def _print_inputs(references: Mapping[str, Iterable[str]], native_sha256: Mapping[str, str],
                  companions: Mapping[str, tuple[str, str]]) -> dict[str, dict]:
    return {drawing: {"pdf": {"file": pdf, "sha256": digest},
                      "native_sha256": {name: native_sha256[name] for name in sorted(_reachable_documents(drawing, references))}}
            for drawing, (pdf, digest) in sorted(companions.items())}


def verify_drawing_prints(adapter, destination: Path, references: Mapping[str, Iterable[str]], native_sha256: Mapping[str, str],
                          companions: Mapping[str, tuple[str, str]], *, native_prints: Mapping[str, dict] | None = None,
                          ordinate_prints: Mapping[str, list[dict]] | None = None,
                          external: Mapping[str, set[Path]] | None = None,
                          outside: ExternalNativeReferences | None = None) -> dict[str, dict]:
    """Compare PDFs exported from the specified installed native files with their companion prints."""
    inputs = _print_inputs(references, native_sha256, companions)
    native_prints, external = native_prints or {}, external or {}
    ordinate_prints = ordinate_prints or {}
    if not (native_prints.keys() | ordinate_prints.keys()) <= inputs.keys():
        raise ValueError("a verified native print is missing its companion PDF")
    native = {name: digest for proof in inputs.values() for name, digest in proof["native_sha256"].items()}
    pdfs = dict(companions.values())

    def check_inputs():
        for name, digest in (native | pdfs).items():
            _check_digest(destination, name, digest)
        for name in native:
            path = destination / name
            if adapter.current_document(path) != path:
                raise ValueError(f"new native iteration appeared while checking drawing prints for {name}")

    check_inputs()
    with TemporaryDirectory(prefix=".cadmcp-delivery-pdf-", dir=destination.parent) as folder:
        preview = Path(folder) / "comparison.pdf"
        for drawing, proof in inputs.items():
            source = destination / drawing
            scope = proof["native_sha256"]
            graph = {destination / name: {destination / ref for ref in references.get(name, ())} | external.get(name, set())
                     for name in scope if references.get(name) or external.get(name) or name == drawing}
            direct = {ref for name in scope for ref in external.get(name, ())}
            if direct and outside is None:
                raise ValueError(f"missing external reference checksums for {drawing}")
            external_digests = {}
            if outside is not None:
                reachable = outside.reachable(direct)
                graph.update({owner: children for owner, children in outside.references.items() if owner in reachable})
                external_digests = {str(ref): outside.digests[ref] for ref in reachable}
            written = adapter.export_published(source, "pdf", preview, destination, graph)
            if written.resolve() != preview.resolve() or not has_pdf_signature(preview):
                raise ValueError(f"CAD did not write the expected comparison PDF for {drawing}")
            try:
                if ordinates := ordinate_prints.get(drawing):
                    proof["ordinate_print_checks"] = verify_ordinate_print_replay(preview, ordinates)
                proof.update(compare_drawing_pdf(destination / proof["pdf"]["file"], preview,
                                                solidworks_replay=adapter.cad == "solidworks"))
                if baseline := native_prints.get(drawing):
                    if baseline["external_native_sha256"] != external_digests or baseline["pdf_sha256"] != proof["pdf"]["sha256"]:
                        raise ValueError("verified native print refers to different external files or a different PDF")
                    layout = adapter.read_published_drawing_layout(source, graph[source])
                    paper, projection = baseline["planned_size_mm"], baseline["planned_projection"]
                    verify_native_drawing_layout(layout, paper, projection)
                    regions = revised_native_print_views(baseline, layout, preserve_outlines=True)
                    printing = inspect_drawing_pdf(preview, tuple(paper), expected_views=regions)
                    proof["native_print_verification"] = {
                        **baseline, **layout, "working_views": baseline["views"], "native_sha256": scope,
                        "inspection": {**printing, "planned_size_mm": paper, "planned_projection": projection, "planned_views": regions},
                    }
            except (OSError, ValueError) as exc:
                raise ValueError(f"delivered drawing {drawing} differs from its companion PDF: {exc}") from exc
            preview.unlink()
    check_inputs()
    return inputs


def _check_native_print_report(report: dict, companions: Mapping[str, tuple[str, str]]) -> dict[str, dict]:
    prints = {name: row["native_print_verification"] for name, row in report.get("drawing_print_verifications", {}).items()
              if "native_print_verification" in row}
    if not prints and "verified_native_print_drawings" not in report:
        return {}
    if not prints or sorted(prints) != report.get("verified_native_print_drawings"):
        raise ValueError("invalid delivered native print inventory")
    for name, printout in prints.items():
        drawing = report["drawing_print_verifications"][name]
        if (name not in companions or printout["native_sha256"] != drawing["native_sha256"]
                or printout["pdf_sha256"] != companions[name][1] or printout["external_native_sha256"] != {}):
            raise ValueError(f"native print evidence differs from the delivered drawing or PDF for {name}")
        verify_native_print_layout(printout)
    return prints


def verify_delivered_boms(adapter, destination, references, native_sha256, expected, *, workbook_root=None):
    """Reconcile the released workbook and drawing with the assembly opened in this copy."""
    workbook_root = destination if workbook_root is None else workbook_root
    result = {}
    for drawing, original in sorted(expected.items()):
        proof = {key: original[key] for key in ("assembly", "configuration", "rows", "workbook", "external_native_sha256")}
        proof["native_sha256"] = {name: native_sha256[name] for name in original["native_sha256"]}
        verify_assembly_bom_artifact(workbook_root, drawing, proof, native_sha256, references)
        scope = _reachable_documents(drawing, references)
        inputs = {destination / name: native_sha256[name] for name in scope}
        graph = {destination / owner: {destination / child for child in references.get(owner, ())} for owner in scope}

        def check_inputs():
            for path, digest in inputs.items():
                _check_digest(destination, path.relative_to(destination).as_posix(), digest)
                if adapter.current_document(path) != path:
                    raise ValueError(f"new native iteration appeared while checking assembly BOM for {path.name}")

        check_inputs()
        adapter.require_cold_external_references(set(inputs))
        root, _, files, _, rows = read_native_bom(
            adapter, destination / proof["assembly"], graph, destination / drawing, Coder())
        if (root.configuration != proof["configuration"] or files | {destination / drawing} != {destination / name for name in proof["native_sha256"]}
                or drawing_bom_rows(rows, lambda path: path.relative_to(destination).as_posix()) != proof["rows"]):
            raise ValueError(f"native assembly BOM differs from the delivered workbook for {drawing}")
        check_inputs()
        _check_digest(workbook_root, proof["workbook"]["file"], proof["workbook"]["sha256"])
        result[drawing] = proof
    return result


def verify_relocated_tolerance(drawing: str, original: dict, observed: dict, native_sha256: Mapping[str, str]) -> dict:
    """Bind the frames measured at the new path to the installed drawing and model files."""
    rows = observed.get("tolerance_frames")
    try:
        verify_tolerance_frames(original["expected_frames"], rows)
        precision_evidence = {}
        if "expected_datum_labels" in original:
            labels = original["expected_datum_labels"]
            tags = observed.get("datum_tags", [])
            verify_datum_tags(labels, tags, original["expected_frames"])
            precision_evidence.update(expected_datum_labels=labels, datum_tags=tags)
        if "expected_surface_finishes" in original:
            expected_finishes = original["expected_surface_finishes"]
            finishes = observed.get("surface_finishes", [])
            verify_surface_finishes(expected_finishes, finishes)
            precision_evidence.update(expected_surface_finishes=expected_finishes, surface_finishes=finishes)
        comparison = observed.get("tolerance_reference_comparison", {})
        prior_targets = identified_annotation_targets(precision_annotations(original, frames="native_frames"))
        verified = comparison.get("annotation_targets_verified")
        if comparison.get("annotation_references_compared") is not True:
            raise ValueError("missing native comparison of tolerance frames and attachments")
        if comparison["dangling"]:
            raise ValueError(str(comparison["dangling_details"]))
        if verified != prior_targets:
            raise ValueError(f"expected {prior_targets} verified tolerance attachments, read {verified}")
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"relocated native tolerance frames differ for {drawing}: {exc}") from exc
    return {"expected_frames": original["expected_frames"],
            "native_frames": rows, "verified_attachment_targets": verified,
            "archive_attachment_targets": original.get("archive_attachment_targets", prior_targets),
            "native_sha256": {name: native_sha256[name] for name in original["native_sha256"]},
            "archive_native_sha256": original.get("archive_native_sha256", original["native_sha256"]),
            "spec_sha256": original["spec_sha256"], "external_native_sha256": original["external_native_sha256"], **precision_evidence}


def _check_tolerance_report(report: dict, native: set[str]) -> None:
    if "drawing_tolerance_verifications" not in report and "verified_tolerance_drawings" not in report:
        return
    proofs = report.get("drawing_tolerance_verifications")
    if not isinstance(proofs, dict) or not proofs or sorted(proofs) != report.get("verified_tolerance_drawings"):
        raise ValueError("invalid delivered tolerance drawing inventory")
    files = report["files"]
    references = {name: files[name]["references"] for name in native}
    for drawing, proof in proofs.items():
        if drawing not in native or files[drawing]["kind"] != "drawing":
            raise ValueError(f"invalid delivered tolerance drawing {drawing}")
        scope = _reachable_documents(drawing, references)
        specs = proof["spec_sha256"]
        if (proof.get("external_native_sha256") != {}
                or not (proof.get("expected_frames") or proof.get("expected_datum_labels") or proof.get("expected_surface_finishes"))
                or proof["native_sha256"] != {name: files[name]["sha256"] for name in scope}
                or proof["archive_native_sha256"] != {name: files[name]["archive_sha256"] for name in scope}
                or not isinstance(specs, dict) or len(specs) != 2
                or any(not name.endswith(".spec.json") or name in native or files[name]["sha256"] != digest
                       or files[name]["archive_sha256"] != digest for name, digest in specs.items())):
            raise ValueError(f"delivered tolerance evidence differs from native files or specifications for {drawing}")
        verify_tolerance_frames(proof["expected_frames"], proof["native_frames"])
        if "expected_datum_labels" in proof or "datum_tags" in proof:
            verify_datum_tags(proof["expected_datum_labels"], proof["datum_tags"], proof["expected_frames"])
        if "expected_surface_finishes" in proof or "surface_finishes" in proof:
            verify_surface_finishes(proof["expected_surface_finishes"], proof["surface_finishes"])
        annotations = precision_annotations(proof, frames="native_frames")
        if ({"archive_attachment_targets", "verified_attachment_targets"} & proof.keys()
                or any("targets" in row for row in annotations)):
            archived, verified = proof["archive_attachment_targets"], proof["verified_attachment_targets"]
            if (type(archived) is not int or type(verified) is not int
                    or not 0 <= archived <= verified <= identified_annotation_targets(annotations)):
                raise ValueError(f"invalid delivered tolerance attachment evidence for {drawing}")


def _kind(adapter, relative):
    logical, _ = adapter.document_version(Path(relative).name)
    suffix = Path(logical).suffix.casefold()
    return next((name for name, extension in adapter.ext.items() if extension.casefold() == suffix), None)


def _read_native(adapter, root, relative, record, *, tolerance_baseline=None):
    path = root / relative
    expected = {root / item for item in record["references"]}
    result = (adapter.read_cold_native(path, expected) if tolerance_baseline is None
              else adapter.read_cold_tolerance_drawing(path, expected, tolerance_baseline))
    actual = {Path(item).resolve() for item in result.get("references", ())}
    if result.get("source") != "cad" or Path(result.get("file", "")).resolve() != path or result.get("kind") != record["kind"]:
        raise ValueError(f"CAD reopened a different document for {relative} in {root}")
    if actual != expected or result.get("unresolved_references") or result.get("dangling"):
        raise ValueError(f"native references or annotations do not match the delivery for {relative} in {root}. "
                         f"Missing paths: {sorted(map(str, expected - actual))}. "
                         f"Unexpected paths: {sorted(map(str, actual - expected))}. "
                         f"Unresolved occurrences or views: {result.get('unresolved_references') or []}. "
                         f"Dangling annotations: {result.get('dangling') or 0}.")
    return result


def _content_snapshot(result: dict) -> dict:
    kind = result["kind"]
    if kind == "drawing":
        return {"kind": kind, **{field: result[field] for field in DRAWING_FIELDS if field in result},
                "dimensions": [{"sheet": sheet, "view": view, "kind": name, "value_mm": value,
                                "associative": True, "nominal": True}
                               for sheet, view, name, value in _dimensions(result).elements()]}
    return {"kind": kind, "bbox_mm": result["bbox_mm"],
            **({"volume_mm3": result["volume_mm3"]} if kind == "part" else
               {"assembly_state": _assembly_state(result, result["file"])})}


def _continuation(release):
    history = release.revision_history
    if not history:
        index = release.path.parent / "revisions.json"
        if not index.is_file():
            return None
        try:
            entries = json.loads(_file(index.parent, index.name).read_bytes())
            end = next(i for i, row in enumerate(entries) if row["rev"] == release.path.name)
            history = entries[:end + 1]
            validate_revision_history(history, release.path.name)
        except (OSError, ValueError, KeyError, TypeError, StopIteration) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"cannot verify revision history for {release.path}") from exc
    return {"revision_history": history, "published_files": release.published,
            "models": [{"name": name, "kind": spec.kind, "regen": release.regen[name]} for name, spec in release.specs.items()],
            "native_only_models": sorted(release.native_only), "specs_reusable": bool(release.published) and not release.native_only,
            "native_models": release.native_models, "placeholders": release.placeholders,
            "drawing_pdfs": {name: path for name, (path, _) in release.drawing_pdfs.items()},
            "native_pdf_inspections": release.native_pdf_inspections, "verified_native_edits": release.verified_native_edits}


def package_release(adapter, policy, release, destination: Path) -> dict:
    if any(release.external.values()):
        raise CadError(CAPABILITY_UNSUPPORTED, "the release uses files outside the archive",
                       hint="将共享零件及引用登记到项目后重新发布，才能制作可独立打开的交付包")
    native = {relative: _kind(adapter, relative) for relative in release.documents}
    if not native or None in native.values():
        raise CadError(CAPABILITY_UNSUPPORTED, f"the release contains files that {adapter.cad} cannot verify")
    if any(kind != "part" and not release.references.get(name) for name, kind in native.items()):
        raise CadError(CHECKS_NOT_PASSED, "the release lacks an internal reference graph for an assembly or drawing")
    files = {**release.documents, **release.spec_files, **release.companion_deliverables}
    evidence = {"schema_version": SCHEMA_VERSION, "project": release.path.parent.name, "revision": release.path.name,
                "cad": adapter.cad, "target_version": adapter.version, "prepared_at": str(destination),
                "archive_manifest_sha256": release.manifest_sha256,
                "files": {name: {"archive_sha256": digest, "sha256": digest} for name, digest in sorted(files.items())}}
    for name, kind in native.items():
        evidence["files"][name].update(kind=kind, references=sorted(release.references.get(name, ())))
    if continuation := _continuation(release):
        evidence["continuation"] = continuation
    if release.verified_flat_dxfs:
        evidence["verified_flat_dxfs"] = release.verified_flat_dxfs
    if release.calculation_files:
        evidence["calculation_files"] = release.calculation_files
    drawings = {drawing: pdf for drawing, (pdf, _) in release.drawing_companions.items()}
    return _install(adapter, policy, release.path, release.path, destination, evidence,
                    "change_report.json", release.manifest_sha256, drawings, release.assembly_bom_verifications,
                    release.drawing_tolerance_verifications, release.drawing_dimension_verifications,
                    native_prints=release.native_print_verifications)


def _check_flat_dxf_report(root: Path, report: dict) -> None:
    files = report["files"]
    proofs = report.get("verified_flat_dxfs", {})
    artifacts = {name for name in files if name.startswith("flat-dxf/") and name.casefold().endswith(".dxf")}
    if artifacts != {proof["file"] for proof in proofs.values()}:
        raise ValueError("flat-pattern DXF evidence differs from the delivered file list")
    registered = report.get("continuation", {}).get("published_files", {}).values()
    for source, proof in proofs.items():
        model, dxf = files[source], files[proof["file"]]
        if (source not in registered or model.get("kind") != "part" or model["references"]
                or model["archive_sha256"] != model["sha256"] or dxf["archive_sha256"] != dxf["sha256"]
                or dxf["sha256"] != proof["sha256"]):
            raise ValueError(f"delivered DXF does not match the archived source model for {source}")
        verify_flat_dxf_artifact(root, source, proof, model["sha256"])


def _check_calculation_report(root: Path, report: dict) -> None:
    files = report["files"]
    calculations = report.get("calculation_files", {})
    if calculations.keys() != {name for name in files if is_calculation_artifact(name)}:
        raise ValueError("calculation evidence differs from the delivered file list")
    for name, digest in calculations.items():
        record = files[name]
        if "kind" in record or record["sha256"] != digest or record["archive_sha256"] != digest:
            raise ValueError(f"calculation evidence differs from the archived file for {name}")
    verify_calculation_files(root, calculations)


def _read_report(adapter, policy, source: Path):
    policy.check_read(source)
    try:
        report_path = _file(source, REPORT)
        report_bytes = report_path.read_bytes()
        source_digest = sha256(report_bytes).hexdigest()
        report = json.loads(report_bytes)
        if type(version := report.get("schema_version")) is not int or version != SCHEMA_VERSION:
            raise ValueError("delivery report lacks a supported schema; create a new delivery package from the archive")
        if report["cad"] != adapter.cad:
            raise CadError(CAPABILITY_UNSUPPORTED, f"delivery requires {report['cad']}, current target is {adapter.cad}")
        project, revision = report["project"], report["revision"]
        if not _component(project) or not _component(revision) or not _is_digest(report["archive_manifest_sha256"]):
            raise ValueError("invalid delivery identity or archive checksum")
        prepared_at = Path(report["prepared_at"])
        if not prepared_at.is_absolute() or ".." in prepared_at.parts or prepared_at.parent == prepared_at:
            raise ValueError("invalid original delivery directory")
        files = report["files"]
        names = set(files)
        folded = {name.casefold() for name in names}
        if folded & {REPORT, REPORT_TEMP} or len(folded) != len(names):
            raise ValueError("delivery has conflicting file names")
        native = {name for name in names if _kind(adapter, name) is not None}
        if not native:
            raise ValueError("delivery has no native CAD documents")
        for name, record in files.items():
            _file(source, name)
            if not _is_digest(record["sha256"]) or not _is_digest(record["archive_sha256"]):
                raise ValueError(f"invalid delivery checksum for {name}")
            if name in native:
                kind, refs = record["kind"], record["references"]
                if (kind != _kind(adapter, name) or record["native_readback"]["kind"] != kind or not isinstance(refs, list)
                        or len(set(refs)) != len(refs) or not set(refs) <= native - {name} or (kind != "part" and not refs)):
                    raise ValueError(f"invalid native delivery references for {name}")
                if kind == "assembly":
                    _assembly_state(record["native_readback"], name)
            elif {"kind", "references", "native_readback"} & record.keys():
                raise ValueError(f"invalid native delivery evidence for {name}")
        companions = _companion_pdfs(files, _drawing_pdfs(report))
        if "drawing_print_verifications" in report:
            inputs = _print_inputs({name: files[name]["references"] for name in native},
                                   {name: files[name]["sha256"] for name in native}, companions)
            proofs = report["drawing_print_verifications"]
            if not inputs or proofs.keys() != inputs.keys():
                raise ValueError("drawing print evidence differs from the delivered companion PDF list")
            for name, expected in inputs.items():
                proof = proofs[name]
                pages = proof.get("page_count")
                if (type(pages) is not int or pages < 1 or proof.get("rendered_pages_match") is not True
                        or any(proof.get(key) != value for key, value in expected.items())):
                    raise ValueError(f"invalid delivered drawing print evidence for {name}")
        native_prints = _check_native_print_report(report, companions)
        if "assembly_bom_verifications" in report:
            boms = report["assembly_bom_verifications"]
            owners = {name for name in native if files[name]["kind"] == "drawing" and assembly_bom_filename(name) in files}
            if not owners or boms.keys() != owners:
                raise ValueError("assembly BOM evidence differs from the delivered workbook list")
            references = {name: set(files[name]["references"]) for name in native}
            digests = {name: files[name]["sha256"] for name in native}
            for drawing, proof in boms.items():
                workbook = proof["workbook"]
                record = files[workbook["file"]]
                if "kind" in record or record["archive_sha256"] != record["sha256"] or workbook["sha256"] != record["sha256"]:
                    raise ValueError(f"invalid delivered BOM workbook for {drawing}")
                verify_assembly_bom_artifact(source, drawing, proof, digests, references)
        _check_tolerance_report(report, native)
        _check_dimension_report(report, native, companions)
        _check_flat_dxf_report(source, report)
        _check_calculation_report(source, report)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        raise CadError(CHECKS_NOT_PASSED, f"cannot read delivery package at {source}: {exc}") from exc
    return report, prepared_at, source_digest, native_prints


def receive_delivery(adapter, policy, source: Path, output: Path) -> dict:
    report, prepared_at, source_digest, native_prints = _read_report(adapter, policy, source)
    project, revision = report["project"], report["revision"]
    destination = output / project / revision
    evidence = {"schema_version": SCHEMA_VERSION, "project": project, "revision": revision, "cad": adapter.cad,
                "target_version": adapter.version, "prepared_at": str(destination),
                "archive_manifest_sha256": report["archive_manifest_sha256"], "source_delivery_report_sha256": source_digest,
                "files": {name: dict(record, received_sha256=record["sha256"]) for name, record in sorted(report["files"].items())},
                **({"continuation": report["continuation"]} if "continuation" in report else {}),
                **({"verified_flat_dxfs": report["verified_flat_dxfs"]} if "verified_flat_dxfs" in report else {}),
                **({"calculation_files": report["calculation_files"]} if "calculation_files" in report else {})}
    return _install(adapter, policy, source, prepared_at, destination, evidence, REPORT, source_digest,
                    _drawing_pdfs(report), report.get("assembly_bom_verifications", {}), report.get("drawing_tolerance_verifications", {}),
                    report.get("drawing_dimension_verifications", {}), native_prints=native_prints)


def read_delivery_revision(adapter, policy, source: Path, project: str, target: str):
    report, prepared_at, source_digest, native_prints = _read_report(adapter, policy, source)
    if report["project"] != project:
        raise CadError(CHECKS_NOT_PASSED, f"delivery identifies project {report['project']}, expected {project}")
    if prepared_at != source:
        raise CadError(CHECKS_NOT_PASSED, "delivery package was moved; receive it in the current workspace first",
                       hint="先调用 cad_receive_delivery，再用返回的目录开始续改")
    try:
        if "continuation" not in report:
            raise ValueError("delivery lacks change continuation data; create a new delivery package from the archive")
        basis, files, revision = report["continuation"], report["files"], report["revision"]
        validate_revision_history(basis["revision_history"], revision)
        native = {name: row["sha256"] for name, row in files.items() if "kind" in row}
        refs = {name: {"internal": files[name]["references"], "external": []} for name in native}
        published = basis["published_files"]
        registered_pdfs, native_pdfs = {}, {}
        for name, pdf in basis["drawing_pdfs"].items():
            owner = published.get(name, name)
            refs[owner]["drawing_pdf"] = {"file": pdf, "sha256": files[pdf]["sha256"]}
            if name in published:
                registered_pdfs[name] = pdf
            else:
                native_pdfs[name] = pdf
                refs[owner]["drawing_pdf_inspection"] = basis["native_pdf_inspections"][name]
        edits = {}
        for name, proof in basis["verified_native_edits"].items():
            if proof["sha256"] != files[name]["archive_sha256"]:
                raise ValueError(f"saved edit evidence differs from the archive for {name}")
            edits[name] = {**proof, "sha256": native[name]}
        tolerances = report.get("drawing_tolerance_verifications", {})
        for name, proof in tolerances.items():
            refs[name]["drawing_tolerance_verification"] = proof
        for name, proof in native_prints.items():
            refs[name]["native_print_verification"] = proof
        for name, row in files.items():
            _check_digest(source, name, row["sha256"])
        _check_digest(source, REPORT, source_digest)
        fields = ("models", "published_files", "native_only_models", "specs_reusable", "native_models", "placeholders", "revision_history")
        data = {**{key: basis[key] for key in fields}, "project": project, "revision": revision, "target": target,
                "native_sha256": native, "spec_sha256": {f"{name}.spec.json": files[f"{name}.spec.json"]["sha256"] for name in published},
                "release_references": refs, "verified_native_edits": edits, "native_drawing_pdfs": native_pdfs,
                "calculation_files": report.get("calculation_files", {}),
                **({"published_pdfs": registered_pdfs} if registered_pdfs else {}),
                **({"verified_native_print_drawings": sorted(native_prints)} if native_prints else {}),
                **({"verified_tolerance_drawings": sorted(tolerances)} if tolerances else {}),
                **({"assembly_bom_verifications": report["assembly_bom_verifications"]} if "assembly_bom_verifications" in report else {}),
                **({"verified_flat_dxfs": report["verified_flat_dxfs"]} if "verified_flat_dxfs" in report else {})}
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise CadError(CHECKS_NOT_PASSED, f"cannot continue delivery at {source}: {exc}") from exc
    restored = PublishedRevision.from_report(policy, source, project, revision, data, source_digest)
    restored.delivery_readbacks.update({name: files[name]["native_readback"] for name in native})
    restored.drawing_dimension_verifications.update(report.get("drawing_dimension_verifications", {}))
    return restored, revision, {"delivery_report_sha256": source_digest, "archive_manifest_sha256": report["archive_manifest_sha256"]}


def is_passive_solidworks_part(adapter, relative: str, references, registered: Set[str]) -> bool:
    """SolidWorks copies an unregistered leaf part without rewriting its native references."""
    return adapter.cad == "solidworks" and _kind(adapter, relative) == "part" and not references and relative not in registered


def _install(adapter, policy, source, prepared_at, destination, evidence, source_report, source_report_digest, drawings, boms, tolerances,
             dimensions, *, native_prints):
    if destination.resolve() != destination:
        raise CadError(POLICY_DENIED, f"delivery destination is redirected: {destination}")
    if destination.is_relative_to(source) or source.is_relative_to(destination):
        raise CadError(POLICY_DENIED, "delivery source and working copy must be in separate directories")
    policy.check_write(destination)
    records = evidence["files"]
    inputs = {name: record["sha256"] for name, record in records.items()}
    native = {name: record for name, record in records.items() if "kind" in record}
    continuation = evidence.get("continuation", {})
    registered = set(continuation.get("published_files", {}).values())
    registered.update(row["file"] for row in continuation.get("native_models", {}).values())
    passive_parts = {name for name, row in native.items() if is_passive_solidworks_part(adapter, name, row["references"], registered)}
    saved_datums = {}
    for name, proof in evidence.get("continuation", {}).get("verified_native_edits", {}).items():
        if "datums" not in proof:
            continue
        if name not in native or native[name]["kind"] not in {"part", "assembly"} or proof.get("sha256") != records[name]["archive_sha256"]:
            raise CadError(CHECKS_NOT_PASSED, f"saved coordinate system evidence differs from the archive for {name}")
        try:
            saved_datums[name] = read_saved_datums(proof["datums"])
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"invalid saved coordinate system evidence for {name}", hint=str(exc)) from exc

    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        destination.mkdir()
    except FileExistsError as exc:
        raise CadError(POLICY_DENIED, f"delivery already exists: {destination}") from exc
    try:
        _check_digest(source, source_report, source_report_digest)
        for relative, digest in inputs.items():
            original = _file(source, relative)
            copy = destination / relative
            copy.parent.mkdir(parents=True, exist_ok=True)
            with original.open("rb") as input_file, copy.open("xb") as target:
                shutil.copyfileobj(input_file, target)
            _check_digest(destination, relative, digest)
        adapter.require_cold_external_references({source / name for name in native})
        for relative in sorted(native):
            path = source / relative
            if adapter.current_document(path) != path or (version := adapter.file_version(path)) is None:
                raise ValueError(f"current native document or version cannot be verified for {path.name}")
            decide_open(*version, adapter.cad, adapter.version, relative not in passive_parts, policy.allow_upgrade_save)

        copies = {destination / name: prepared_at / name for name in native}
        rebound = adapter.bind_source_copies(copies)
        if not rebound.keys() <= copies.keys():
            raise ValueError("CAD reported a rewrite outside the delivery directory")
        drawing_readbacks = {}
        for relative, record in sorted(native.items()):
            path = destination / relative
            digest = _sha256(_file(destination, relative))
            before = inputs[relative]
            change = rebound.get(path)
            if relative in passive_parts and (change is not None or digest != before):
                raise ValueError(f"passive SolidWorks component bytes changed for {relative}")
            if ((change is None and digest != before)
                    or (change is not None and (change.references <= 0 or change.before_sha256 != before or change.after_sha256 != digest))):
                raise ValueError(f"native rewrite digest differs for {relative}")
            baseline = record.get("native_readback")
            if baseline is None:
                baseline = _read_native(adapter, source, relative, record)
            frames = precision_annotations(tolerances[relative], frames="native_frames") if relative in tolerances else None
            measured = _read_native(adapter, destination, relative, record, tolerance_baseline=frames)
            _verify_content(baseline, measured, relative)
            if datums := saved_datums.get(relative):
                adapter.verify_saved_datums(source / relative, datums)
                adapter.verify_saved_datums(path, datums)
            if relative in tolerances or relative in dimensions:
                drawing_readbacks[relative] = measured
            record.update(sha256=digest, rewritten_references=change.references if change else 0,
                          native_readback=_content_snapshot(measured))

        reference_graph = {name: set(row["references"]) for name, row in native.items()}
        native_digests = {name: row["sha256"] for name, row in native.items()}
        companions = _companion_pdfs(records, drawings)
        if tolerances:
            evidence["verified_tolerance_drawings"] = sorted(tolerances)
            evidence["drawing_tolerance_verifications"] = {
                name: verify_relocated_tolerance(name, proof, drawing_readbacks[name], native_digests)
                for name, proof in sorted(tolerances.items())}
            _check_tolerance_report(evidence, set(native))
        if dimensions:
            evidence["drawing_dimension_verifications"] = {
                name: verify_relocated_drawing_dimensions(
                    name, proof, drawing_readbacks[name], native_digests, adapter=adapter, path=destination / name,
                    references={destination / relative for relative in reference_graph[name]})
                for name, proof in sorted(dimensions.items())}
            _check_dimension_report(evidence, native, companions)
        if drawings:
            native_inspections = evidence.get("continuation", {}).get("native_pdf_inspections", {})
            ordinate_prints = {name: checks for name, row in native_inspections.items()
                               if (checks := row.get("ordinate_print_checks"))}
            evidence["drawing_print_verifications"] = verify_drawing_prints(
                adapter, destination, reference_graph, native_digests, companions,
                native_prints=native_prints, ordinate_prints=ordinate_prints)
            if native_prints:
                evidence["verified_native_print_drawings"] = sorted(native_prints)
                _check_native_print_report(evidence, companions)
        if boms:
            evidence["assembly_bom_verifications"] = verify_delivered_boms(adapter, destination, reference_graph, native_digests, boms)
        _check_flat_dxf_report(destination, evidence)
        _check_calculation_report(destination, evidence)
        for relative, record in records.items():
            _check_digest(destination, relative, record["sha256"])
            _check_digest(source, relative, inputs[relative])
        _check_digest(source, source_report, source_report_digest)
        if {path.relative_to(destination).as_posix() for path in destination.rglob("*") if path.is_file()} != inputs.keys():
            raise ValueError("CAD wrote an unregistered file in the delivery directory")
        report = destination / REPORT_TEMP
        report.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        report.replace(destination / REPORT)
    except BaseException as exc:
        shutil.rmtree(destination)
        if isinstance(exc, (OSError, ValueError, KeyError, TypeError, AttributeError)):
            raise CadError(CHECKS_NOT_PASSED, f"could not verify native delivery for {evidence['project']}/{evidence['revision']}: {exc}") from exc
        raise
    return {"ok": True, "directory": str(destination), "report": str(destination / REPORT), **evidence}
