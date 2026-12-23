"""Read the integrity and dependency records for a published change."""
from __future__ import annotations

import json
import os
import math
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from hashlib import file_digest, sha256
from pathlib import Path, PurePosixPath

from .adapters.dxf import inspect_flat_dxf
from .annotation_refs import verify_datum_tags, verify_surface_finishes, verify_tolerance_frames
from .assembly_quality import read_saved_datums
from .bom_export import verify_workbook_drawing_rows
from .calc import saved_calculation_kind
from .drawing_quality import revised_native_print_views, verify_drawing_length_bindings, verify_drawing_length_measurements
from .errors import CHECKS_NOT_PASSED, DOC_NOT_FOUND, SPEC_INVALID, CadError
from .ir import AssemblySpec, DrawingSpec, PartSpec
from .ir.drawing import view_paper_overflow
from .pdf_delivery import SHEET_TOLERANCE_MM
from .policy import Policy

Spec = AssemblySpec | DrawingSpec | PartSpec
_SPEC_TYPES = {"part": PartSpec, "assembly": AssemblySpec, "drawing": DrawingSpec}


def validate_revision_history(rows: list[dict[str, str]], revision: str) -> None:
    if (not isinstance(rows, list) or not rows
            or any(not isinstance(row, dict) or not {"rev", "date", "description", "by"} <= row.keys()
                   or not all(isinstance(value, str) for value in row.values()) or not _component(row["rev"]) for row in rows)
            or len({row["rev"].casefold() for row in rows}) != len(rows) or rows[-1]["rev"] != revision):
        raise ValueError(f"invalid published revision history ending at {revision}")


def _component(value: str) -> bool:
    return bool(value) and value not in {".", ".."} and not any(c in value for c in '\\/:*?"<>|\x00')


def _file(root: Path, relative: str) -> Path:
    parts = PurePosixPath(relative).parts
    if not parts or any(not _component(part) for part in parts) or "/".join(parts) != relative:
        raise ValueError(f"invalid package path {relative!r}")
    path = root.joinpath(*parts)
    if path.resolve() != path or not path.is_file():
        raise ValueError(f"missing or redirected package file {relative!r}")
    return path


def _logical_document(relative: str) -> PurePosixPath:
    path = PurePosixPath(relative)
    stem, _, iteration = path.name.rpartition(".")
    if iteration.isascii() and iteration.isdecimal() and PurePosixPath(stem).suffix.casefold() in {".prt", ".asm", ".drw"}:
        path = path.with_name(stem)
    return path


def _is_digest(value) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def is_calculation_artifact(relative: str) -> bool:
    path = PurePosixPath(relative)
    return (path.parent == PurePosixPath("calcs") and path.as_posix() == relative
            and path.suffix in {".json", ".md"} and saved_calculation_kind(path.stem) is not None)


def calculation_file_digests(root: Path) -> dict[str, str]:
    """Capture saved calculation inputs and their optional human-readable companions."""
    directory = root / "calcs"
    if directory.resolve() != directory:
        raise ValueError("redirected calculation directory in the release inputs")
    result = {}
    for source in sorted(directory.glob("*.json")):
        relative = source.relative_to(root).as_posix()
        if not is_calculation_artifact(relative):
            continue
        markdown = source.with_suffix(".md")
        files = (source, markdown) if markdown.exists() or markdown.is_symlink() else (source,)
        for path in files:
            name = path.relative_to(root).as_posix()
            with _file(root, name).open("rb") as stream:
                result[name] = file_digest(stream, "sha256").hexdigest()
    return result


def verify_calculation_files(root: Path, files: dict[str, str]) -> None:
    for relative, digest in files.items():
        path = PurePosixPath(relative)
        if (not is_calculation_artifact(relative) or not _is_digest(digest)
                or (path.suffix == ".md" and path.with_suffix(".json").as_posix() not in files)):
            raise ValueError(f"invalid calculation artifact record for {relative}")
        with _file(root, relative).open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"calculation file {relative} differs from its recorded SHA-256")


def _reachable_documents(root: str, references: Mapping[str, Iterable[str]]) -> set[str]:
    reached, pending = set(), [root]
    while pending:
        document = pending.pop()
        if document not in reached:
            reached.add(document)
            pending.extend(references.get(document, ()))
    return reached


def assembly_bom_filename(drawing: str) -> str:
    logical = _logical_document(drawing)
    return (PurePosixPath("bom") / logical.parent / f"{logical.stem}_BOM.xlsx").as_posix()


def verify_bom_workbook(root: Path, drawing: str, proof: dict) -> None:
    workbook = proof["workbook"]
    filename, digest = workbook["file"], workbook["sha256"]
    if filename != assembly_bom_filename(drawing) or not _is_digest(digest):
        raise ValueError(f"invalid BOM workbook record for {drawing}")
    with _file(root, filename).open("rb") as handle:
        if file_digest(handle, "sha256").hexdigest() != digest:
            raise ValueError(f"released BOM workbook {filename} differs from its recorded SHA-256")
        handle.seek(0)
        verify_workbook_drawing_rows(handle, proof["rows"])


def verify_assembly_bom_artifact(root, drawing, proof, documents, references, external=None, external_digests=None):
    external, external_digests = external or {}, external_digests or {}
    assembly, internal = proof["assembly"], proof["native_sha256"]
    emitted_external, configuration = proof["external_native_sha256"], proof["configuration"]
    scope = _reachable_documents(drawing, references)
    if (_logical_document(drawing).suffix.casefold() not in {".slddrw", ".drw"}
            or _logical_document(assembly).suffix.casefold() not in {".sldasm", ".asm"}
            or references.get(drawing) != {assembly} or external.get(drawing) or assembly not in references
            or (configuration is not None and (not isinstance(configuration, str) or not configuration.strip()))
            or not {drawing, assembly} <= internal.keys() <= scope
            or any(documents.get(name) != digest or not _is_digest(digest) for name, digest in internal.items())
            or any(external_digests.get(name) != digest or not _is_digest(digest) for name, digest in emitted_external.items())):
        raise ValueError(f"BOM evidence differs from the native package for {drawing}")
    rows = proof["rows"]
    sources = (references[assembly] & internal.keys()) | ({str(ref) for ref in external.get(assembly, ())} & emitted_external.keys())
    if (not isinstance(rows, list) or len({row["item"] for row in rows}) != len(rows)
            or len({row["part_no"] for row in rows}) != len(rows)
            or any(type(row["item"]) is not int or row["item"] <= 0 or type(row["qty"]) is not int or row["qty"] <= 0
                   or not isinstance(row["part_no"], str) or not row["part_no"].strip()
                   or row["file"] not in sources for row in rows)):
        raise ValueError(f"invalid verified BOM rows for {drawing}")
    verify_bom_workbook(root, drawing, proof)


def step_filename(source: str) -> str:
    logical = _logical_document(source)
    return (PurePosixPath("step") / logical.with_suffix(".step")).as_posix()


def verify_step_artifact(root: Path, source: str, proof: dict) -> None:
    artifact = proof["step"]
    filename, digest = artifact["file"], artifact["sha256"]
    if filename != step_filename(source) or not _is_digest(digest):
        raise ValueError(f"invalid STEP record for {source}")
    with _file(root, filename).open("rb") as file:
        if file_digest(file, "sha256").hexdigest() != digest:
            raise ValueError(f"released STEP {filename} differs from its recorded SHA-256")


def flat_dxf_filename(source: str) -> str:
    return (PurePosixPath("flat-dxf") / _logical_document(source).with_suffix(".dxf")).as_posix()


def verify_flat_dxf_artifact(root: Path, source: str, proof: dict, source_digest: str) -> None:
    filename, digest = proof["file"], proof["sha256"]
    if (PurePosixPath(source).suffix.casefold() != ".sldprt" or filename != flat_dxf_filename(source)
            or not _is_digest(digest) or not _is_digest(source_digest) or proof["source_sha256"] != source_digest):
        raise ValueError(f"invalid flat-pattern DXF record for {source}")
    with _file(root, source).open("rb") as model:
        if file_digest(model, "sha256").hexdigest() != source_digest:
            raise ValueError(f"flat-pattern source {source} differs from its recorded SHA-256")
    dxf = _file(root, filename)
    with dxf.open("rb") as artifact:
        if file_digest(artifact, "sha256").hexdigest() != digest:
            raise ValueError(f"released DXF {filename} differs from its recorded SHA-256")
    inspected = inspect_flat_dxf(dxf)
    if inspected["insertion_units"] != 4 or any(proof.get(key) != value for key, value in inspected.items()):
        raise ValueError(f"flat-pattern DXF geometry or units differ from evidence for {source}")


def verify_companion_pdf(root: Path, owner: str, record: dict, drawing_name: str | None = None) -> tuple[Path, str]:
    logical = _logical_document(owner)
    if drawing_name is None and logical.suffix.casefold() not in {".slddrw", ".drw"}:
        raise ValueError(f"invalid companion PDF owner {owner}")
    data = record["drawing_pdf"]
    filename, digest = data["file"], data["sha256"]
    if filename != logical.with_name(f"{drawing_name or logical.stem}.pdf").as_posix() or not _is_digest(digest):
        raise ValueError(f"invalid companion PDF record for {owner}")
    pdf = _file(root, filename)
    with pdf.open("rb") as artifact:
        if file_digest(artifact, "sha256").hexdigest() != digest:
            raise ValueError(f"released file {filename} differs from its recorded SHA-256")
    return pdf, digest


def _external_digest(policy: Policy, path: Path) -> str:
    policy.check_read(path)
    try:
        if not path.is_absolute() or path.resolve() != path or not path.is_file():
            raise ValueError(f"external native reference is missing or redirected: {path}")
        with path.open("rb") as handle:
            return file_digest(handle, "sha256").hexdigest()
    except OSError as exc:
        raise ValueError(f"cannot read external native reference {path}: {exc}") from exc


@dataclass(frozen=True)
class ExternalNativeReferences:
    digests: dict[Path, str]
    references: dict[Path, set[Path]]

    @classmethod
    def capture(cls, policy: Policy, direct: set[Path], read: Callable[[Path], set[Path] | None],
                private_roots: Iterable[Path]) -> ExternalNativeReferences:
        roots = tuple(path.resolve() for path in private_roots)
        digests, references = {}, {}
        pending = sorted(direct)
        while pending:
            path = pending.pop()
            if path in digests:
                continue
            if any(path.is_relative_to(root) for root in roots):
                raise ValueError(f"external native reference points into the working or released package: {path}")
            digests[path] = _external_digest(policy, path)
            if (children := read(path)) is not None:
                references[path] = children
                pending.extend(sorted(children - digests.keys()))
        snapshot = cls(digests, references)
        snapshot.verify(policy)
        return snapshot

    def verify(self, policy: Policy, paths: Iterable[Path] | None = None) -> None:
        for path in sorted(self.digests if paths is None else paths):
            if _external_digest(policy, path) != self.digests[path]:
                raise ValueError(f"external native reference {path} differs from its recorded SHA-256")

    def reachable(self, direct: set[Path]) -> set[Path]:
        seen, pending = set(), list(direct)
        while pending:
            path = pending.pop()
            if path not in self.digests:
                raise ValueError(f"external native reference {path} has no recorded SHA-256")
            if path not in seen:
                seen.add(path)
                pending.extend(self.references.get(path, ()))
        return seen

    def manifest(self) -> dict:
        return {"external_native_sha256": {str(path): self.digests[path] for path in sorted(self.digests)},
                "external_native_references": {str(path): list(map(str, sorted(self.references[path])))
                                               for path in sorted(self.references)}}

    @classmethod
    def read(cls, report: dict, package: Path, direct: set[Path]) -> ExternalNativeReferences | None:
        fields = {"external_native_sha256", "external_native_references"}
        if not fields & report.keys():
            return None  # Releases predating external reference verification.
        digests = {Path(path): digest for path, digest in report["external_native_sha256"].items()}
        references = {Path(path): {Path(child) for child in children}
                      for path, children in report["external_native_references"].items()}
        if (any(not path.is_absolute() or path.is_relative_to(package) or not _is_digest(digest) for path, digest in digests.items())
                or not references.keys() <= digests.keys()):
            raise ValueError("invalid external native reference manifest")
        snapshot = cls(digests, references)
        if snapshot.reachable(direct) != digests.keys():
            raise ValueError("external native reference manifest contains unrelated files")
        return snapshot


def verify_drawing_regeneration(report: dict, snapshot: ExternalNativeReferences | None = None) -> dict[str, dict]:
    rows = report["release_references"]
    proofs = {name: row["drawing_regeneration_verification"] for name, row in rows.items()
              if "drawing_regeneration_verification" in row}
    if "regenerated_drawings" in report:
        expected = {name for name, row in rows.items() if "drawing_pdf" in row}
        if not expected or report["regenerated_drawings"] != sorted(expected) or proofs.keys() != expected:
            raise ValueError("drawing regeneration inventory differs from the released companion PDFs")
    if not proofs:
        return proofs
    references = {name: row["internal"] for name, row in rows.items()}
    documents = report["native_sha256"]
    for drawing, proof in proofs.items():
        scope = _reachable_documents(drawing, references)
        direct = {Path(ref).resolve() for name in scope for ref in rows.get(name, {}).get("external", ())}
        outside = {str(ref): snapshot.digests[ref] for ref in snapshot.reachable(direct)} if snapshot else {}
        row = rows[drawing]
        count = proof.get("page_count")
        if (proof.get("native_content_match") is not True or proof.get("rendered_pages_match") is not True
                or type(count) is not int or count < 1 or count != row["drawing_pdf_inspection"]["page_count"]
                or proof.get("archived_pdf_sha256") != row["drawing_pdf"]["sha256"]
                or proof.get("native_sha256") != {name: documents[name] for name in scope}
                or proof.get("external_native_sha256") != outside or (direct and snapshot is None)):
            raise ValueError(f"drawing regeneration evidence differs from the released drawing or its inputs for {drawing}")
    return proofs


def verify_native_drawing_layout(layout: dict, planned_size, planned_projection: str | None = None) -> None:
    """Validate a CAD-measured single sheet and all native view rectangles."""
    def coordinates(values, count):
        return isinstance(values, (tuple, list)) and len(values) == count and all(
            type(value) in (int, float) and math.isfinite(value) for value in values)

    sheet = layout.get("sheet_size_mm")
    if (not coordinates(planned_size, 2) or not coordinates(sheet, 2) or min(*sheet, *planned_size) <= 0
            or any(abs(actual - planned) > SHEET_TOLERANCE_MM for actual, planned in zip(sheet, planned_size, strict=True))):
        raise ValueError(f"native sheet size {sheet} mm differs from planned paper {planned_size} mm")
    if planned_projection is not None:
        if planned_projection not in ("first_angle", "third_angle"):
            raise ValueError(f"invalid planned drawing projection {planned_projection!r}")
        if layout.get("projection") != planned_projection:
            raise ValueError(f"native projection {layout.get('projection')!r} differs from planned {planned_projection!r}")
    views = layout.get("views")
    if not isinstance(views, list) or not views:
        raise ValueError("native drawing has no measured view outlines")
    names = set()
    for row in views:
        name, bounds = row.get("name"), row.get("outline_mm")
        if not isinstance(name, str) or not name.strip() or name.strip().casefold() in names:
            raise ValueError("native drawing has a missing or duplicate view identity")
        names.add(name.strip().casefold())
        if not coordinates(bounds, 4) or bounds[0] >= bounds[2] or bounds[1] >= bounds[3]:
            raise ValueError(f"invalid native outline for view {name!r}")
        if overflow := view_paper_overflow(bounds, sheet):
            edges = ", ".join(f"{edge} {distance:g} mm" for edge, distance in overflow.items())
            raise ValueError(f"native view {name!r} extends outside the paper ({edges})")


def verify_drawing_layout_evidence(report: dict, snapshot: ExternalNativeReferences | None = None, *,
                                   specs: Mapping[str, Spec] | None = None) -> None:
    records = report["release_references"]
    proofs = {name: row["native_drawing_layout"] for name, row in records.items() if "native_drawing_layout" in row}
    if not proofs and "verified_native_drawing_layouts" not in report:
        return
    drawings = {report["published_files"][row["name"]]: row["name"] for row in report["models"] if row["kind"] == "drawing"}
    if not drawings or drawings.keys() != proofs.keys() or report.get("verified_native_drawing_layouts") != sorted(drawings):
        raise ValueError("native layout verification inventory differs from the archived drawings")
    references = {name: row["internal"] for name, row in records.items()}
    for drawing, proof in proofs.items():
        scope = _reachable_documents(drawing, references)
        direct = {Path(ref).resolve() for owner in scope for ref in records.get(owner, {}).get("external", ())}
        external = {str(ref): snapshot.digests[ref] for ref in snapshot.reachable(direct)} if snapshot else {}
        inspection = records[drawing]["drawing_pdf_inspection"]
        if ((direct and snapshot is None) or proof["external_native_sha256"] != external
                or proof["native_sha256"] != {name: report["native_sha256"][name] for name in scope}
                or proof["planned_size_mm"] != inspection["planned_size_mm"]):
            raise ValueError(f"native layout evidence differs from the archived drawing or its inputs for {drawing}")
        projection = inspection.get("planned_projection")
        if projection is not None or {"projection", "planned_projection"} & proof.keys():
            if (projection is None or proof.get("planned_projection") != projection
                    or specs is not None and specs[drawings[drawing]].projection != projection):
                raise ValueError(f"native projection evidence differs from the archived drawing specification for {drawing}")
        verify_native_drawing_layout(proof, proof["planned_size_mm"], projection)


def verify_native_print_layout(proof: dict) -> None:
    inspection, projection = proof["inspection"], proof["planned_projection"]
    if (projection not in ("first_angle", "third_angle") or inspection["planned_projection"] != projection
            or inspection["planned_size_mm"] != proof["planned_size_mm"]):
        raise ValueError("printed sheet differs from the saved native drawing layout")
    verify_native_drawing_layout(proof, proof["planned_size_mm"], projection)
    working = {**proof, "views": proof["working_views"]}
    verify_native_drawing_layout(working, proof["planned_size_mm"], projection)
    regions = revised_native_print_views(working, proof, preserve_outlines=True)
    printed = inspection["printed_views"]
    if (regions != inspection["planned_views"] or len(printed) != len(regions) or inspection["page_count"] != 1
            or any(result["view"] != region["type"] or result["origin_on_sheet_mm"] != region["origin_on_sheet"]
                   or result["planned_size_mm"] != region["size_mm"] or result["ink_pixels"] <= 0
                   for result, region in zip(printed, regions, strict=True))):
        raise ValueError("printed regions differ from the saved native views")


def verify_native_print_evidence(report: dict, snapshot: ExternalNativeReferences | None = None, *,
                                 specs: Mapping[str, Spec] | None = None) -> dict:
    records = report["release_references"]
    prints = {name: row["native_print_verification"] for name, row in records.items() if "native_print_verification" in row}
    if not prints and "verified_native_print_drawings" not in report:
        return {}
    drawings = {report["published_files"][row["name"]]: row["name"] for row in report["models"] if row["kind"] == "drawing"}
    if not prints or prints.keys() - drawings.keys() or report.get("verified_native_print_drawings") != sorted(prints):
        raise ValueError("native print verification inventory differs from the archived drawings")
    references = {name: row["internal"] for name, row in records.items()}
    for drawing, proof in prints.items():
        scope = _reachable_documents(drawing, references)
        direct = {Path(ref).resolve() for owner in scope for ref in records.get(owner, {}).get("external", ())}
        external = {str(ref): snapshot.digests[ref] for ref in snapshot.reachable(direct)} if snapshot else {}
        if ((direct and snapshot is None) or proof["external_native_sha256"] != external
                or proof["native_sha256"] != {name: report["native_sha256"][name] for name in scope}
                or proof["pdf_sha256"] != records[drawing]["drawing_pdf"]["sha256"]
                or (specs is not None and specs[drawings[drawing]].projection != proof["planned_projection"])):
            raise ValueError(f"native print evidence differs from the archived drawing, PDF or inputs for {drawing}")
        try:
            verify_native_print_layout(proof)
        except ValueError as exc:
            raise ValueError(f"{exc} for {drawing}") from exc
    return prints


def verify_working_drawing_dimension_evidence(drawing: str, proof: dict, work_hashes: Mapping[str, str]) -> None:
    working = proof["working"]
    recorded = working["native_sha256"]
    expected = {_logical_document(file).as_posix().casefold(): digest for file, digest in work_hashes.items()}
    observed = {}
    for relative, digest in recorded.items():
        parts = PurePosixPath(relative).parts
        if not parts or any(not _component(part) for part in parts) or "/".join(parts) != relative or not _is_digest(digest):
            raise ValueError(f"invalid working native dimension input for {drawing}: {relative}")
        observed[_logical_document(relative).as_posix().casefold()] = digest
    if observed != expected or len(observed) != len(recorded) or len(expected) != len(work_hashes):
        raise ValueError(f"working native dimension inputs differ from the published sources for {drawing}")
    verify_drawing_length_bindings(proof["planned_lengths"], working["measurements"], proof["measurements"])


def verify_drawing_dimension_evidence(report: dict, snapshot: ExternalNativeReferences | None = None, *,
                                      specs: Mapping[str, Spec] | None = None, require_working: bool = False) -> dict[str, dict]:
    records = report["release_references"]
    proofs = {name: row["drawing_dimension_verification"] for name, row in records.items()
              if "drawing_dimension_verification" in row}
    if not require_working and not proofs and "verified_drawing_dimensions" not in report:
        return {}
    published = report["published_files"]
    drawings = {published[row["name"]]: row["name"] for row in report["models"] if row["kind"] == "drawing"}
    if not drawings or proofs.keys() != drawings.keys() or report.get("verified_drawing_dimensions") != sorted(drawings):
        raise ValueError("native dimension verification inventory differs from the archived drawings")
    if require_working or any("working" in proof for proof in proofs.values()):
        if any("working" not in proof for proof in proofs.values()):
            raise ValueError("working native dimension evidence does not cover the archived drawings")
    references = {file: row["internal"] for file, row in records.items()}
    registered = {file: name for name, file in published.items()}
    for drawing, proof in proofs.items():
        scope = _reachable_documents(drawing, references)
        names = {registered[file] for file in scope if file in registered}
        if specs is not None:
            name = drawings[drawing]
            if not isinstance(spec := specs.get(name), DrawingSpec) or set(references[drawing]) != {published[spec.model]}:
                raise ValueError(f"{drawing} dimension evidence is missing its registered model")
        direct = {Path(ref).resolve() for file in scope for ref in records.get(file, {}).get("external", ())}
        external = {str(ref): snapshot.digests[ref] for ref in snapshot.reachable(direct)} if snapshot else {}
        row = records[drawing]
        layout = row.get("native_drawing_layout", {})
        native = {file: report["native_sha256"][file] for file in scope}
        basis = {f"{name}.spec.json": report["spec_sha256"][f"{name}.spec.json"] for name in names}
        if ((direct and snapshot is None) or names.intersection(report.get("native_only_models", ()))
                or not all(_is_digest(digest) for digest in basis.values())
                or proof["native_sha256"] != native or layout.get("native_sha256") != native
                or proof["external_native_sha256"] != external or layout.get("external_native_sha256") != external
                or proof["spec_sha256"] != basis or proof["pdf_sha256"] != row["drawing_pdf"]["sha256"]):
            raise ValueError(f"native dimension evidence differs from the archived drawing or its inputs for {drawing}")
        try:
            if "working" in proof:
                work_hashes = {file: records.get(file, {}).get("work_sha256", digest) for file, digest in native.items()}
                verify_working_drawing_dimension_evidence(drawing, proof, work_hashes)
            else:
                verify_drawing_length_measurements(proof["planned_lengths"], proof["measurements"])
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"invalid native dimension evidence for {drawing}: {exc}") from exc
    return proofs


def verify_drawing_tolerance_evidence(report: dict, specs: Mapping[str, Spec],
                                    snapshot: ExternalNativeReferences | None = None) -> dict[str, dict]:
    records = report["release_references"]
    proofs = {name: row["drawing_tolerance_verification"] for name, row in records.items()
              if "drawing_tolerance_verification" in row}
    if not proofs and "verified_tolerance_drawings" not in report:
        return {}
    if not proofs or report.get("verified_tolerance_drawings") != sorted(proofs):
        raise ValueError("tolerance verification inventory differs from the archived drawings")
    published, documents, spec_files = (report[key] for key in ("published_files", "native_sha256", "spec_sha256"))
    drawings = {published[name]: (name, spec.model) for name, spec in specs.items() if isinstance(spec, DrawingSpec)}
    references = {name: row["internal"] for name, row in records.items()}
    for drawing, proof in proofs.items():
        if drawing not in drawings:
            raise ValueError(f"native tolerance evidence has no registered drawing for {drawing}")
        name, model = drawings[drawing]
        if ({name, model}.intersection(report.get("native_only_models", ())) or model not in published
                or set(references[drawing]) != {published[model]} or records[drawing]["external"]):
            raise ValueError(f"native tolerance evidence has no registered drawing model for {drawing}")
        scope = _reachable_documents(drawing, references)
        direct = {Path(ref).resolve() for file in scope for ref in records.get(file, {}).get("external", ())}
        outside = {str(ref): snapshot.digests[ref] for ref in snapshot.reachable(direct)} if snapshot else {}
        if (not (proof.get("expected_frames") or proof.get("expected_datum_labels") or proof.get("expected_surface_finishes"))
                or (direct and snapshot is None)
                or proof.get("native_sha256") != {file: documents[file] for file in scope}
                or proof.get("spec_sha256") != {spec: spec_files[spec] for spec in (f"{name}.spec.json", f"{model}.spec.json")}
                or proof.get("external_native_sha256") != outside):
            raise ValueError(f"native tolerance evidence differs from the archived drawing or specifications for {drawing}")
        try:
            verify_tolerance_frames(proof["expected_frames"], proof["native_frames"])
            if "expected_datum_labels" in proof or "datum_tags" in proof:
                verify_datum_tags(proof["expected_datum_labels"], proof["datum_tags"], proof["expected_frames"])
            if "expected_surface_finishes" in proof or "surface_finishes" in proof:
                verify_surface_finishes(proof["expected_surface_finishes"], proof["surface_finishes"])
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"invalid native tolerance evidence for {drawing}: {exc}") from exc
    return proofs


@dataclass
class PublishedRevision:
    path: Path
    manifest_sha256: str
    target: str
    documents: dict[str, str]
    spec_files: dict[str, str]
    specs: dict[str, Spec]
    published: dict[str, str]
    native_only: set[str]
    native_models: dict[str, dict[str, str]]
    references: dict[str, set[str]]
    external: dict[str, set[Path]]
    regen: dict[str, str]
    placeholders: dict[str, str]
    drawing_pdfs: dict[str, tuple[str, str]]
    native_pdf_inspections: dict[str, dict]
    companion_deliverables: dict[str, str]
    verified_native_edits: dict[str, dict]
    external_snapshot: ExternalNativeReferences | None
    legacy_specs: bool
    revision_history: list[dict[str, str]]
    assembly_bom_verifications: dict[str, dict] = field(default_factory=dict)
    delivery_readbacks: dict[str, dict] = field(default_factory=dict)
    drawing_tolerance_verifications: dict[str, dict] = field(default_factory=dict)
    drawing_dimension_verifications: dict[str, dict] = field(default_factory=dict)
    native_print_verifications: dict[str, dict] = field(default_factory=dict)
    verified_flat_dxfs: dict[str, dict] = field(default_factory=dict)
    calculation_files: dict[str, str] = field(default_factory=dict)
    foreign_files: list[str] = field(default_factory=list)  # 外来（交付包恢复）的件，续版后仍算外来

    @property
    def drawing_companions(self) -> dict[str, tuple[str, str]]:
        return {self.published.get(name, name): pdf for name, pdf in self.drawing_pdfs.items()}

    @classmethod
    def read(cls, policy: Policy, project: str, revision: str, prefer: Path | None = None) -> PublishedRevision:
        """在所有发布根里找。同一版次出现在多处时，只认 prefer（调用方明确指定的发布根），否则报错。"""
        if not _component(project) or not _component(revision):
            raise CadError(SPEC_INVALID, "invalid project or base revision name")
        areas = policy.release_areas()
        found = [root for root in policy.release_roots() if (root / project / revision).is_dir()
                 and (root == policy.release_root or any(os.path.samefile(root / project, p) for p in areas))]
        if len(found) > 1:
            chosen = [root for root in found if prefer is not None and root.resolve() == prefer.resolve()]
            if not chosen:
                raise CadError(SPEC_INVALID, f"项目 {project} 的版次 {revision} 在多处都有："
                               + "、".join(str(root / project / revision) for root in found),
                               hint="cad_change_begin 传 output_dir，指明续哪一个项目文件夹里的版本")
            found = chosen
        path = (found[0] if found else policy.release_root) / project / revision
        policy.check_read(path)
        if path.resolve() != path:
            raise CadError(CHECKS_NOT_PASSED, f"release path is redirected: {path}")
        manifest = path / "change_report.json"
        if not manifest.is_file():
            raise CadError(DOC_NOT_FOUND, f"release manifest not found: {manifest}")
        try:
            manifest_bytes = _file(path, manifest.name).read_bytes()
            report = json.loads(manifest_bytes)
            if isinstance(report, dict) and "calculation_files" not in report:
                report["calculation_files"] = calculation_file_digests(path)
        except (OSError, ValueError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"cannot read release {project}/{revision}: {exc}") from exc
        return cls.from_report(policy, path, project, revision, report, sha256(manifest_bytes).hexdigest())

    @classmethod
    def from_report(cls, policy: Policy, path: Path, project: str, revision: str, report: dict,
                    manifest_sha256: str) -> PublishedRevision:
        policy.check_read(path)
        try:
            if (report["project"], report["revision"]) != (project, revision):
                raise ValueError("manifest identifies a different release")
            history = report.get("revision_history", [])
            if "revision_history" in report:
                validate_revision_history(history, revision)
            if not isinstance(report["target"], str) or not report["target"]:
                raise ValueError("release target is missing")
            documents, published = report["native_sha256"], report["published_files"]
            if not documents or len(set(published.values())) != len(published):
                raise ValueError("release lacks a complete native manifest")
            if not set(published.values()) <= documents.keys():
                raise ValueError("release lacks native checksums for registered models")
            for filename, digest in documents.items():
                _file(path, filename)
                if not _is_digest(digest):
                    raise ValueError(f"invalid native checksum for {filename}")
            verified_native_edits = report.get("verified_native_edits", {})
            for filename, proof in verified_native_edits.items():
                if filename not in documents or proof["sha256"] != documents[filename] or not _is_digest(proof["work_sha256"]):
                    raise ValueError(f"saved native edit evidence differs from the archive for {filename}")
                if "datums" in proof:
                    if _logical_document(filename).suffix.casefold() not in {".sldprt", ".sldasm", ".prt", ".asm"}:
                        raise ValueError(f"saved coordinate system evidence belongs to a non-model file {filename}")
                    read_saved_datums(proof["datums"])
                configurations = proof["configurations"]
                if not isinstance(configurations, list) or len({row["configuration"] for row in configurations}) != len(configurations):
                    raise ValueError(f"invalid saved configuration evidence for {filename}")
                value_types = {"set_dimension": (int, float), "set_variable": (int, float), "set_property": (str,),
                               "set_material": (str,), "suppress": (bool,)}
                for row in configurations:
                    configuration = row["configuration"]
                    if ((configuration is not None and (not isinstance(configuration, str) or not configuration))
                            or not isinstance(row["commands"], list)):
                        raise ValueError(f"invalid saved configuration or controls for {filename}")
                    for command in row["commands"]:
                        allowed = value_types.get(command["op"], ())
                        if (not isinstance(command["name"], str) or not command["name"]
                                or any(type(command[field]) not in allowed for field in ("expected", "actual"))):
                            raise ValueError(f"invalid saved native control for {filename}")

            entries = {row["name"]: row for row in report["models"]}
            if entries.keys() != published.keys() or len(entries) != len(report["models"]):
                raise ValueError("published files and model registry differ")
            if set(documents) & {"change_report.json", *(f"{name}.spec.json" for name in entries)}:
                raise ValueError("native manifest contains reserved report or specification paths")
            if ("native_only_models" in report) != ("specs_reusable" in report):
                raise ValueError("incomplete specification reuse status")
            native_models = report.get("native_models", {})
            native_files = set(published.values())
            for name, row in native_models.items():
                filename = row["file"]
                if (not _component(name) or name in published or filename not in documents
                        or filename in native_files or row["kind"] not in _SPEC_TYPES):
                    raise ValueError(f"invalid native continuation entry for {name}")
                native_files.add(filename)
            if "native_only_models" in report:
                native_only = report["native_only_models"]
                if (not isinstance(native_only, list)
                        or not all(isinstance(name, str) and (name in published or name in native_models) for name in native_only)
                        or len(native_only) != len(set(native_only))):
                    raise ValueError("invalid native-only model registry")
                if (not native_models.keys() <= set(native_only)
                        or report.get("specs_reusable") is not (bool(published) and not native_only)):
                    raise ValueError("invalid specification reuse status")
            else:
                if native_models:
                    raise ValueError("native continuation lacks specification reuse status")
                edits = {_logical_document(row["file"]).as_posix().casefold() for row in report.get("edits", ())}
                native_only = [name for name, filename in published.items()
                               if _logical_document(filename).as_posix().casefold() in edits]
            recorded_specs = report.get("spec_sha256")
            specs, spec_files, regen = {}, {}, {}
            for name in published:
                if not _component(name):
                    raise ValueError(f"invalid registered model name {name!r}")
                spec_file = f"{name}.spec.json"
                payload = _file(path, spec_file).read_bytes()
                digest = sha256(payload).hexdigest()
                if recorded_specs is not None and recorded_specs.get(spec_file) != digest:
                    raise ValueError(f"{spec_file} differs from its recorded SHA-256")
                spec = _SPEC_TYPES[entries[name]["kind"]].model_validate_json(payload)
                spec_name = (spec.name or f"{spec.model}_DRW") if spec.kind == "drawing" else spec.name
                if spec_name != name:
                    raise ValueError(f"{spec_file} identifies a different model")
                if entries[name]["regen"] not in {"ok", "warnings"}:
                    raise ValueError(f"{name} was not released with a valid native model")
                specs[name], spec_files[spec_file], regen[name] = spec, digest, entries[name]["regen"]
            references, external, drawing_pdfs = {}, {}, {}
            drawing_names = {published[name]: name for name, spec in specs.items() if spec.kind == "drawing"}
            native_pdfs, native_pdf_inspections = {}, {}
            for owner, row in report["release_references"].items():
                children = set(row["internal"])
                if owner not in documents or not children <= documents.keys():
                    raise ValueError(f"invalid native references for {owner}")
                refs = {Path(item) for item in row["external"]}
                for ref in refs:
                    if not ref.is_absolute() or not ref.is_file() or ref.resolve().is_relative_to(path):
                        raise ValueError(f"external native reference is unavailable: {ref}")
                    policy.check_read(ref)
                references[owner], external[owner] = children, {p.resolve() for p in refs}
                if "drawing_pdf" in row:
                    name = drawing_names.get(owner)
                    if name is None and owner in published.values():
                        raise ValueError(f"invalid companion PDF owner {owner}")
                    path_to_pdf, digest = verify_companion_pdf(path, owner, row, name)
                    pdf = path_to_pdf.relative_to(path).as_posix()
                    if pdf in documents:
                        raise ValueError(f"invalid companion PDF record for {owner}")
                    drawing_pdfs[name if name is not None else owner] = pdf, digest
                    if name is None:
                        inspection = row["drawing_pdf_inspection"]
                        if "native_sheet_sizes_mm" not in inspection:
                            raise ValueError(f"missing paper verification for {owner}")
                        native_pdfs[owner] = pdf
                        native_pdf_inspections[owner] = inspection
                elif "drawing_pdf_inspection" in row:
                    raise ValueError(f"missing companion PDF record for {owner}")
            if "published_pdfs" in report:
                listed = {name: pdf for name, (pdf, _) in drawing_pdfs.items() if name not in native_pdfs}
                if listed.keys() != set(drawing_names.values()) or report["published_pdfs"] != listed:
                    raise ValueError("published PDF list differs from the verified drawing references")
            if report.get("native_drawing_pdfs", {}) != native_pdfs:
                raise ValueError("native drawing PDF list differs from the verified drawing references")
            verified_native_drawings = {
                row["file"] for edit in report.get("edits", ()) for row in edit.get("refreshed", ())
                if "pdf_native_sha256" in row and row["file"] in documents and row["file"] not in drawing_names
            }
            if not verified_native_drawings <= native_pdfs.keys():
                raise ValueError("native drawing PDFs differ from the approved edit results")
            placeholders = report.get("placeholders", {})
            if not set(placeholders.values()) <= documents.keys():
                raise ValueError("placeholder files are missing from the native manifest")
            if any(spec.kind != "part" and published[name] not in references for name, spec in specs.items()):
                raise ValueError("release lacks verified native references for a registered assembly or drawing")
            if any(row["kind"] != "part" and row["file"] not in references for row in native_models.values()):
                raise ValueError("release lacks verified references for a native continuation model")
            snapshot = ExternalNativeReferences.read(report, path, {ref for values in external.values() for ref in values})
            if snapshot is not None:
                snapshot.verify(policy)
            external_digests = {str(ref): digest for ref, digest in snapshot.digests.items()} if snapshot else {}
            verify_drawing_regeneration(report, snapshot)
            verify_drawing_layout_evidence(report, snapshot, specs=specs)
            native_prints = verify_native_print_evidence(report, snapshot, specs=specs)
            tolerance_verifications = verify_drawing_tolerance_evidence(report, specs, snapshot)
            dimension_verifications = verify_drawing_dimension_evidence(report, snapshot, specs=specs)
            companions = dict(drawing_pdfs.values())
            calculation_files = report.get("calculation_files", {})
            verify_calculation_files(path, calculation_files)
            if companions.keys() & calculation_files.keys():
                raise ValueError("calculation deliverables collide with other companion files")
            companions.update(calculation_files)
            flat_dxfs = report.get("verified_flat_dxfs", {})
            sheet_parts = {published[name] for name, spec in specs.items() if isinstance(spec, PartSpec)
                           and spec.base.type == "sheet_metal" and name not in native_only}
            for source, proof in flat_dxfs.items():
                if source not in sheet_parts or references.get(source) or external.get(source):
                    raise ValueError(f"flat-pattern DXF needs a current self-contained sheet-metal model for {source}")
                verify_flat_dxf_artifact(path, source, proof, documents[source])
                if proof["file"] in companions:
                    raise ValueError(f"duplicate companion deliverable {proof['file']}")
                companions[proof["file"]] = proof["sha256"]
            bom_verifications = report.get("assembly_bom_verifications", {})
            for drawing, proof in bom_verifications.items():
                verify_assembly_bom_artifact(path, drawing, proof, documents, references, external, external_digests)
                artifact = proof["workbook"]
                if artifact["file"] in companions:
                    raise ValueError(f"duplicate companion deliverable {artifact['file']}")
                companions[artifact["file"]] = artifact["sha256"]
            for source, proof in report.get("verified_step_exports", {}).items():
                native = proof["native_sha256"]
                basis = proof["spec_sha256"]
                names = {filename.removesuffix(".spec.json") for filename in basis}
                verified = _reachable_documents(source, references)
                geometry = proof["geometry"]
                count = geometry["solid_count"]
                if (not names <= published.keys() or names.intersection(native_only)
                        or set(native) != verified or verified != {published[name] for name in names}
                        or any(external.get(document) for document in verified)
                        or any(documents.get(filename) != digest or not _is_digest(digest) for filename, digest in native.items())
                        or any(spec_files.get(filename) != digest or not _is_digest(digest) for filename, digest in basis.items())
                        or any(specs[name].kind == "drawing" for name in names)
                        or proof["engine"]["cad"] != "freecad"
                        or type(count) is not int or count < 1 or count != len(geometry["solids"])):
                    raise ValueError(f"STEP evidence differs from the native package or registered specifications for {source}")
                verify_step_artifact(path, source, proof)
                artifact = proof["step"]
                if artifact["file"] in companions:
                    raise ValueError(f"duplicate companion deliverable {artifact['file']}")
                companions[artifact["file"]] = artifact["sha256"]
            if companions.keys() & (documents.keys() | spec_files.keys()):
                raise ValueError("companion deliverables collide with other released files")
            return cls(path, manifest_sha256, report["target"], documents, spec_files, specs, published, set(native_only), native_models,
                       references, external, regen, placeholders, drawing_pdfs, native_pdf_inspections,
                       companions, verified_native_edits, snapshot, recorded_specs is None, history,
                       assembly_bom_verifications=bom_verifications, drawing_tolerance_verifications=tolerance_verifications,
                       drawing_dimension_verifications=dimension_verifications, native_print_verifications=native_prints,
                       verified_flat_dxfs=flat_dxfs, calculation_files=calculation_files,
                       foreign_files=[str(name) for name in report.get("foreign_files", ())])
        except (KeyError, TypeError, AttributeError, ValueError, OSError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"cannot restore release {project}/{revision}: {exc}") from exc
