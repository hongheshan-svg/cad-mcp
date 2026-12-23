"""Collect end-to-end MCP evidence from a licensed SolidWorks, Creo, Inventor, Siemens NX or Solid Edge worker."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import sys
import time
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from unicodedata import normalize
from uuid import uuid4

import anyio
import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from cadmcp.acceptance_case import FULL_LENGTH_PART_DRAWINGS, CommercialSubmission, WORK_ORDER_PAD_COUNTS
from cadmcp.adapters.creo.drawing import HOLE_PARAMETER_REFERENCE, require_linked_hole_note
from cadmcp.adapters.creo.files import document_name, document_version
from cadmcp.adapters.creo.shaft import BORE as CREO_BORE, SECTION as CREO_SHAFT_SECTION
from cadmcp.adapters.creo.shaft_drawing import AXIAL_PREFIX as CREO_SHAFT_LENGTH_PREFIX, OVERALL as CREO_SHAFT_TOTAL
from cadmcp.adapters.creo.shaft_drawing import VALUE_TOKEN, VIEW as CREO_SHAFT_VIEW
from cadmcp.adapters.solidworks.shaft import BORE_DIM
from cadmcp.annotation_refs import annotation_index, identified_annotation_targets, precision_annotations, verify_tolerance_frames
from cadmcp.authoring import verify_authoring_evidence
from cadmcp.commercial_evidence import (archive_file_hashes, capture_restored_work, collect_portable_evidence, copy_project_parameter_files,
                                       copy_verified_project_parameter_files, inspect_plate_hole_print, matches_project_drawing_review,
                                       verify_portable_evidence)
from cadmcp.detailing import REV_COLUMNS, VIEW_AXES
from cadmcp.drawing_quality import verify_relocated_dimension_evidence
from cadmcp.edit import check_edits, parse_edits
from cadmcp.gateway.service import make_adapter
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec, ViewSpec
from cadmcp.ir.plate_revision import native_dimension_key, plate_holes
from cadmcp.ir.resolve import resolve_part
from cadmcp.pdf_delivery import has_pdf_signature, inspect_drawing_pdf, inspect_round_hole_print, inspect_shaft_section_print
from cadmcp.release import (_reachable_documents, verify_bom_workbook, verify_drawing_dimension_evidence, verify_drawing_regeneration,
                            verify_step_artifact)
from cadmcp.step_delivery import load_step_validator, record_step_artifacts, verify_step_deliverables

ROOT = Path(__file__).resolve().parents[2]
NATIVE_ADAPTERS = {"solidworks": "com", "creo": "creoson+toolkit", "inventor": "com", "nx": "nxopen-journal",
                   "solidedge": "com"}
REQUIRED_CAPABILITIES = ("build_part.extrude", "build_assembly", "build_drawing", "native_readback",
                         "set_parameters_existing", "interference.exact", "export.step", "export.pdf")
ASSEMBLY_PLANAR_DIMENSIONS = (("linear", 80), ("linear", 50))


def _text_body(response):
    """带缩略图的工具只返回文字和图片，没有结构化结果。"""
    try:
        return json.loads(next(c.text for c in response.content if getattr(c, "type", "") == "text"))
    except (StopIteration, ValueError):
        return None


def server_env() -> dict[str, str]:
    """只给服务子进程多传 PYTHONPATH（MCP 客户端默认不传），让它与本进程用同一份 cadmcp。"""
    source = Path(importlib.util.find_spec("cadmcp").origin).resolve().parents[1]
    return {"PYTHONPATH": os.pathsep.join(filter(None, [str(source), os.environ.get("PYTHONPATH")]))}


def require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def fixture(prefix, *, pad_count=1, precision=False, surface_finish=False):
    plate_name, pad_name, assembly_name = (f"{prefix}_{name}" for name in ("plate", "pad", "fixture"))
    plate = {"name": plate_name, "part_no": "ACP-01", "title": "验收安装板", "material": "AL6061-T6",
             "surface_treatment": "阳极氧化", "parameters": {"Thickness": 8},
             "base": {"type": "extrude", "thickness": "Thickness", "profile": {"shape": "rect", "width": 80, "height": 50}},
             "features": [{"feature": "hole", "name": "Mount", "type": "simple", "size": 7,
                           "pattern": {"kind": "grid", "origin": [-25, 0], "nx": 2, "ny": 1, "dx": 50, "dy": 1}}]}
    if precision:
        plate["datums"] = [{"name": "A", "target": "face:bottom"}, {"name": "B", "target": "face:left"}]
        plate["tolerances"] = [{"type": "flatness", "value": .01, "target": "face:bottom"},
                               {"type": "parallelism", "value": .02, "target": "face:top", "datums": ["A"]},
                               {"type": "position", "value": .05, "target": "hole:Mount", "datums": ["A", "B"]}]
    if surface_finish:
        plate["roughness"] = [{"target": "face:bottom", "ra": 1.6}]
    pad = {"name": pad_name, "part_no": "ACP-02", "title": "验收垫块", "material": "AL6061-T6",
           "surface_treatment": "阳极氧化", "base": {"type": "extrude", "thickness": 6,
           "profile": {"shape": "rect", "width": 20, "height": 18}}}
    assembly = {"name": assembly_name, "part_no": "ACP-00", "title": "验收装配", "parameters": {"Seat": -8},
                "components": [{"id": "base", "source": f"part:{plate_name}"},
                               {"id": "pad", "source": f"part:{pad_name}",
                                "place": {"to": "base.CS_Origin", "offset": [0, 0, "Seat"]}}]}
    if pad_count > 1:
        assembly["components"][1]["array"] = {"count": pad_count, "step": [22, 0, 0]}
    return plate, pad, assembly


def fixed_placement_fixture(prefix, *, with_follower=False):
    plate, pad, assembly = fixture(prefix)
    carrier = assembly["components"][1]
    carrier["place"]["mode"] = "fixed"
    if with_follower:
        pad["references"] = [{"name": "CS_Passenger", "origin": [0, 0, -12]}, {"name": "CS_Rider", "origin": [0, 0, 0]}]
        assembly["components"].insert(0, {"id": "passenger", "source": f"part:{pad['name']}",
                                           "place": {"align": "CS_Rider", "to": "pad.CS_Passenger"}})
    return plate, pad, assembly


def offset_placement_fixture(prefix, *, part_datum=False):
    plate, pad, assembly = fixed_placement_fixture(prefix, with_follower=True)
    carrier = next(component for component in assembly["components"] if component["id"] == "pad")
    carrier["place"].update(mode="offset_csys", align="CS_Rider")
    if part_datum:
        plate["references"] = [{"name": "CS_Seat", "origin": [0, 0, "2*Thickness"]}]
        carrier["place"]["to"] = "base.CS_Seat"
        assembly["parameters"]["Seat"] = -24
    return plate, pad, assembly


def hollow_shaft_fixture(prefix):
    return {"name": f"{prefix}_shaft", "part_no": "ACP-03", "title": "验收空心阶梯轴", "material": "45#",
            "surface_treatment": "发黑", "parameters": {"SeatLength": 20, "BoreDiameter": 10},
            "base": {"type": "shaft", "steps": [{"length": "SeatLength", "diameter": 25},
                                                {"length": 38, "diameter": 36}, {"length": 24, "diameter": 20}],
                     "bores": [{"diameter": "BoreDiameter", "tolerance": "H7"}]}}


def file_digest(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def require_published_file(work_file, published, reference_record):
    require(published.is_file() and published.stat().st_size > 0, f"Missing or empty native file: {published}")
    source_digest, archive_digest = file_digest(work_file), file_digest(published)
    if reference_record.get("rewritten") or {"work_sha256", "sha256"} & reference_record.keys():
        operation = "Revision stamping" if reference_record.get("revision_stamped") else "Reference rewrite"
        require(reference_record.get("work_sha256") == source_digest and reference_record.get("sha256") == archive_digest,
                f"{operation} digests differ for {published}")
    else:
        require(archive_digest == source_digest, f"Published file differs from the current native model: {published}")
    return archive_digest


def inspect_work_order_shaft_print(preview, sheet_mm, views, seat, bore, *, shoulder=36):
    front = [view for view in views if view["type"] == "front"]
    require(len(front) == 1, "The hollow shaft requires one longitudinal front view")
    return inspect_shaft_section_print(preview, tuple(sheet_mm), front[0], ((seat, 25), (38, shoulder), (24, 20)), bore)


def inspect_deliverable_pdfs(report, output, *, after_edit=False):
    planned = {Path(item["path"]).resolve(): item for item in report["native_files"] if item["kind"] == "drawing"}
    references = {}
    if after_edit:
        native_edit = report["native_edit"]
        deliverables = [*native_edit.get("deliverables", []), *native_edit.get("shaft_deliverables", [])]
        planned = {document_name(path.name).casefold(): item for path, item in planned.items() if item["edited"]}
        references = {document_name(Path(item["source_file"]).name).casefold(): item["pdf_inspection"]
                      for item in report["deliverables"] if Path(item["file"]).suffix.casefold() == ".pdf"}
    else:
        deliverables = report["deliverables"]
    seen = set()
    folder = output / "pdf-previews" / ("native-edit" if after_edit else "release")
    for item in deliverables:
        file = Path(item["file"])
        if file.suffix.casefold() != ".pdf":
            continue
        source = Path(item["source_file"])
        key = document_name(source.name).casefold() if after_edit else source.resolve()
        require(key in planned and key not in seen, f"Unexpected or duplicate PDF source: {source}")
        require(file_digest(file) == item["sha256"], f"PDF changed before visual inspection: {file}")
        preview = folder / f"{file.stem}.png"
        plan = planned[key]
        reference = None
        if after_edit:
            prior = references[key]
            reference = output / prior["preview"]
            require(file_digest(reference) == prior["preview_sha256"], f"Release preview changed before comparison: {reference}")
        try:
            inspection = inspect_drawing_pdf(file, plan["sheet_size_mm"], preview, expected_views=plan["planned_views"],
                                             reference_preview=reference)
            cad = report.get("target", {}).get("cad")
            if cad in {"solidworks", "creo"} and plan.get("layout") == "shaft":
                seat, bore = (25, 12) if after_edit else (22, 10)
                inspection["longitudinal_section"] = inspect_work_order_shaft_print(
                    preview, inspection["size_mm"], plan["planned_views"], seat, bore,
                    shoulder=34 if after_edit and cad == "creo" else 36)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        item["pdf_inspection"] = {**inspection, "planned_size_mm": list(plan["sheet_size_mm"]),
                                  "preview": preview.relative_to(output).as_posix(), "preview_sha256": file_digest(preview)}
        if after_edit:
            item["pdf_inspection"]["reference_preview_sha256"] = prior["preview_sha256"]
        seen.add(key)
    if after_edit:
        require(planned and seen == planned.keys(), f"Native edit has no PDF for {sorted(planned.keys() - seen)}")
    else:
        require(seen == planned.keys(), f"Release has no PDF for {sorted(map(str, planned.keys() - seen))}")


def require_native(result, path, kind):
    require(result.get("source") == "cad" and result.get("readonly") is True and result.get("kind") == kind
            and Path(result.get("file", "")).resolve() == path.resolve(), f"Missing exact read-only CAD readback for {path}")


def planned_plate_tolerances(plate):
    if not plate.get("tolerances"):
        return []
    return [{"type": row["type"], "value_mm": row["value"], "diameter": row["zone"].startswith("Φ"),
             "datums": row["datums"], "attached": row["kind"] != "hole"}
            for row in resolve_part(PartSpec.model_validate(plate)).geotols]


def require_native_plate_tolerances(drawing, expected, *, baseline=None):
    path = Path(drawing["file"])
    require_native(drawing, path, "drawing")
    rows = drawing.get("tolerance_frames")
    try:
        verify_tolerance_frames(expected, rows)
    except ValueError as exc:
        raise RuntimeError(f"Invalid native tolerance evidence in {path}: {exc}") from exc
    if baseline is not None:
        current = annotation_index(rows)
        previous = annotation_index(baseline["frames"])
        require(current.keys() == previous.keys() and all(
            row["content"] == previous[key]["content"] and row["references"] == previous[key]["references"]
            for key, row in current.items()), f"Native tolerance frame identity or content changed in {path}")
    return {"file": str(path), "sha256": file_digest(path), "frames": rows}


def require_bbox(result, expected):
    measured = result.get("bbox_mm") or []
    require(len(measured) == 3 and all(math.isclose(a, b, abs_tol=0.1) for a, b in zip(measured, expected)),
            f"Unexpected native bounds in {result['file']}: {measured}, expected {expected} mm")


def require_through_hole_volume(part, thickness, diameter=7):
    expected = (80 * 50 - 2 * math.pi * (diameter / 2) ** 2) * thickness
    volume = part.get("volume_mm3")
    require(type(volume) in (float, int) and math.isclose(volume, expected, rel_tol=0, abs_tol=0.2),
            f"Wrong solid volume in {part['file']}: {volume}, expected {expected:.3f} mm³ for two {diameter:g} mm through holes")


def require_references(result, expected):
    paths = {Path(path).resolve() for path in result.get("references", [])}
    unresolved = result.get("unresolved_references")
    require(unresolved == [] and paths == expected,
            f"Wrong or unresolved native references in {result['file']}: {paths}, unresolved={unresolved}, expected={expected}")


def require_drawing_revisions(drawing, entries):
    fields = ("rev", "description", "date", "by")
    expected = {tuple(entry[field].replace("\r\n", "\n").strip() for field in fields) for entry in entries}
    rows = drawing.get("revision_rows")
    require(drawing.get("revision") == entries[-1]["rev"] and isinstance(rows, list)
            and len(rows) == len(expected) and all(isinstance(row, list) and len(row) == len(fields)
                                                  and all(isinstance(cell, str) for cell in row) for row in rows)
            and {tuple(cell.replace("\r\n", "\n").strip() for cell in row) for row in rows} == expected,
            f"Wrong native revision property or table in {drawing['file']}: {drawing.get('revision')!r}, {rows}")


def require_clear_assembly_measurement(evidence, assembly, parts, *, digests=None):
    if digests is None:
        digests = {path: file_digest(path) for path in (assembly, *parts)}
    loaded = {Path(path).resolve(): digest for path, digest in evidence["references"].items()}
    require(Path(evidence["file"]).resolve() == assembly and evidence["sha256"] == digests[assembly]
            and loaded == {path: digests[path] for path in parts} and not evidence["interferences"],
            f"Interference measurement did not verify the expected saved assembly and component files: {evidence}")


def require_working_drawing_pdfs(result, drawing_names, work):
    pdfs = result.get("drawing_pdfs", {})
    inspections = result.get("drawing_pdf_inspection", {})
    require(pdfs.keys() == inspections.keys() == set(drawing_names), "The edit did not verify every affected drawing PDF")
    for name, path in pdfs.items():
        pdf, proof = Path(path).resolve(), inspections[name]
        require(pdf.is_relative_to(work.resolve()) and has_pdf_signature(pdf) and file_digest(pdf) == proof["sha256"]
                and proof["page_count"] == 1 and proof["body_ink_pixels"] > 0,
                f"The work PDF does not match its print verification for {name}: {pdf}")
    return pdfs


def require_dimensions(drawing, expected):
    measured = [(row["kind"], row["value_mm"]) for row in drawing.get("dimensions", [])
                if row.get("associative") is True and row.get("nominal") is True]
    available = measured.copy()
    for kind, value in expected:
        index = next((i for i, (actual_kind, actual) in enumerate(available)
                      if actual_kind == kind and type(actual) in (float, int)
                      and math.isclose(actual, value, rel_tol=0, abs_tol=0.02)), None)
        require(index is not None,
                f"Missing associative {kind} dimension {value} mm in {drawing['file']}; measured {measured}")
        available.pop(index)


def copy_released_package(output, report):
    release = Path(report["release"]).resolve()
    output = output.resolve()
    folder = output / "released-native"
    folder.mkdir()
    for row in report["native_files"]:
        source = Path(row["path"]).resolve()
        copy = folder / source.relative_to(release)
        require(file_digest(source) == row["sha256"], f"Archive changed before delivery copy: {source}")
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, copy)
        require(file_digest(copy) == row["sha256"], f"Delivery copy differs from archive: {copy}")
        row.update(evidence_file=copy.relative_to(output).as_posix(), evidence_sha256=row["sha256"])


def verify_delivered_package(adapter, output, report):
    """Open the evidence files from their delivery directory, with the archive still present."""
    release = Path(report["release"]).resolve()
    output = output.resolve()
    folder = output / "released-native"
    kind_order = {"drawing": 0, "assembly": 1, "part": 2}
    artifacts = sorted(report["native_files"], key=lambda row: kind_order[row["kind"]])
    sources = {Path(row["path"]).resolve().relative_to(release).as_posix(): row for row in artifacts}
    require(len(sources) == len(artifacts) and artifacts, "Release has missing or duplicate native files")
    expected = {}
    for relative, row in sources.items():
        record = report["release_references"].get(relative, {})
        references = set(record.get("internal", ()))
        require(not record.get("external") and references <= sources.keys()
                and (row["kind"] == "part" or references), f"Delivery package cannot resolve dependencies for {relative}")
        expected[relative] = {(folder / ref).resolve() for ref in references}

    evidence = report["delivered_package"] = {"directory": folder.relative_to(output).as_posix(),
                                              "files": {}, "verified": False}
    copies = {}
    for relative, row in sources.items():
        source, copy = release / relative, folder / relative
        require(file_digest(source) == row["sha256"], f"Archive changed before delivery verification: {source}")
        require(file_digest(copy) == row["sha256"], f"Delivery copy differs from archive: {copy}")
        copies[copy] = source

    adapter.unload_generated(list(copies.values()))
    adapter.unload_generated(list(copies))
    rebound = adapter.bind_source_copies(copies)
    require(rebound.keys() <= copies.keys(), "CAD reported a reference rewrite outside the delivery package")
    for relative, row in sources.items():
        copy = folder / relative
        digest = file_digest(copy)
        change = rebound.get(copy)
        if change is not None:
            require(change.references > 0 and change.before_sha256 == row["sha256"] and change.after_sha256 == digest,
                    f"Reference rewrite digests differ for {copy}")
        else:
            require(digest == row["sha256"], f"Unreported native reference rewrite for {copy}")
        proof = {"file": copy.relative_to(output).as_posix(), "sha256": digest,
                 "archive_sha256": row["sha256"], "rewritten_references": change.references if change else 0}
        evidence["files"][relative] = proof
        try:
            native = adapter.read_native(copy)
            require(native.get("source") == "cad" and native.get("kind") == row["kind"]
                    and Path(native.get("file", "")).resolve() == copy, f"CAD did not open the delivered {row['kind']}: {copy}")
            if row["kind"] != "part" or expected[relative] or native.get("references") or native.get("unresolved_references"):
                require_references(native, expected[relative])
            old = report["native_readback"][row["name"]]
            if row["kind"] == "drawing":
                require(native.get("view_count") == old["view_count"], f"Delivered drawing lost native views: {copy}")
                require_dimensions(native, [(dim["kind"], dim["value_mm"]) for dim in old.get("dimensions", ())
                                            if dim.get("associative") is True and dim.get("nominal") is True])
                for field in ("revision", "revision_rows", "revision_table", "dangling"):
                    if field in old:
                        require(native.get(field) == old[field], f"Delivered drawing changed {field}: {copy}")
            else:
                require_bbox(native, old["bbox_mm"])
                if "volume_mm3" in old:
                    volume = native.get("volume_mm3")
                    require(type(volume) in (float, int) and math.isclose(volume, old["volume_mm3"], rel_tol=5e-6, abs_tol=.2),
                            f"Delivered solid volume differs from archive: {copy}")
        except Exception as exc:
            try:
                adapter.unload_generated(list(copies))
            except Exception as cleanup:
                evidence["cleanup_error"] = str(cleanup)
            proof["error"] = str(exc)
            raise
        adapter.unload_generated(list(copies))
        proof["references"] = sorted(path.relative_to(folder).as_posix() for path in expected[relative])
        proof["native_readback"] = native
        row.update(evidence_file=proof["file"], evidence_sha256=digest)

    for relative, row in sources.items():
        require(file_digest(release / relative) == row["sha256"], f"Delivery verification changed archived {relative}")
        require(file_digest(folder / relative) == row["evidence_sha256"], f"Native readback changed delivered {relative}")
    evidence["verified"] = True


CREO_HOLE_PARAMETER = "CADMCP_DIA_MOUNT"
CREO_SHAFT_EDIT = {"CADMCP_SHAFT_L1": 25, "CADMCP_SHAFT_D2": 34, CREO_BORE: 12}


def require_creo_hole_note(drawing, diameter, *, count=2):
    notes = [note for note in drawing.get("note_details", ()) if HOLE_PARAMETER_REFERENCE.search(note.get("symbolic_text", ""))]
    require(len(notes) == 1 and type(notes[0].get("id")) is int,
            f"Could not identify the native parametric hole note in {drawing['file']}: {notes}")
    try:
        require_linked_hole_note(notes[0], {"mm": diameter, "count": count, "parameter": CREO_HOLE_PARAMETER, "circular": False})
    except ValueError as error:
        raise RuntimeError(f"Invalid native hole note in {drawing['file']}: {error}") from error
    return notes[0]


def creo_hole_control(model, expected):
    candidates = [row for row in model.get("variables", ()) if row["name"] == CREO_HOLE_PARAMETER]
    require(len(candidates) == 1 and math.isclose(float(candidates[0]["value"]), expected, rel_tol=0, abs_tol=0.02),
            f"Expected {CREO_HOLE_PARAMETER} = {expected:g} mm: {candidates}")
    linked = {row["lhs"].casefold() for row in model.get("equations", [])
              if re.match(rf"{CREO_HOLE_PARAMETER}\s*\[", row["rhs"], re.IGNORECASE)}
    measured = {row["name"].casefold() for row in model.get("dimensions", []) if row["unit"] == "mm"
                and math.isclose(row["value"], expected, rel_tol=0, abs_tol=0.02)}
    require(len(linked) == 2 and linked <= measured, f"Expected two {expected:g} mm dimensions driven by {CREO_HOLE_PARAMETER}")
    return {**candidates[0], "dimensions": sorted(linked)}


def native_thickness_edit(cad, model):
    parameter = "THICKNESS" if cad == "creo" else "Thickness"
    candidates = [row for row in model.get("variables", []) if row["name"] == parameter]
    if cad == "creo":
        linked = {row["lhs"].casefold() for row in model.get("equations", [])
                  if re.match(r"THICKNESS\s*\[", row["rhs"], re.IGNORECASE)}
        matched = {row["name"].casefold() for row in model.get("dimensions", []) if row["unit"] == "mm"
                   and math.isclose(row["value"], 12, rel_tol=0, abs_tol=0.02)}
        require(len(linked & matched) == 2, "Creo thickness must drive both the extrusion and top datum")
    require(len(candidates) == 1 and math.isclose(float(candidates[0]["value"]), 12, rel_tol=0, abs_tol=0.02),
            f"Could not identify a unique 12 mm native thickness control in {cad}: {candidates}")
    edits = parse_edits([{"op": "set_variable", "name": parameter, "value": 16}])
    errors = [finding for finding in check_edits(model, edits) if finding["severity"] == "error"]
    require(not errors, f"The native thickness control is not editable: {errors}")
    return edits


def hole_control(model, name, expected):
    candidates = [row for row in model.get("dimensions", []) if row["name"].split("@")[:2] == [name, "SK_Mount"]]
    require(len(candidates) == 1 and candidates[0]["unit"] == "mm" and candidates[0]["driven"] is False
            and math.isclose(candidates[0]["value"], expected, rel_tol=0, abs_tol=0.02),
            f"Expected one {expected:g} mm native driving dimension {name} in SK_Mount: {candidates}")
    return candidates[0]


def drawing_dimension(drawing, value, kind="linear", *, view=None):
    candidates = [row for row in drawing["dimensions"] if row["kind"] == kind
                  and row["associative"] is True and row["nominal"] is True
                  and (view is None or row["view"].casefold() == view.casefold())
                  and math.isclose(row["value_mm"], value, rel_tol=0, abs_tol=0.02)]
    location = f" in native view {view}" if view is not None else ""
    require(len(candidates) == 1 and candidates[0].get("name") and candidates[0].get("view"),
            f"Expected one identifiable {value} mm {kind} dimension{location} in {drawing['file']}: {candidates}")
    return candidates[0]


def verify_updated_dimension(before, after, old, new, kind="linear"):
    original, updated = drawing_dimension(before, old, kind), drawing_dimension(after, new, kind)
    require((original["name"], original["view"]) == (updated["name"], updated["view"]),
            f"The original drawing dimension did not survive native regeneration in {after['file']}")
    return original, updated


def verify_plate_thickness_drawing(verification, before, after, role, old, new):
    original, updated = verification["before"], verification["after"]
    for captured, readback in ((original, before), (updated, after)):
        require_native(readback, Path(captured["file"]), "drawing")
        require(readback["view_count"] == len(captured["layout"]["views"]),
                f"Native view count differs for {captured['file']}")
    view = original["layout"]["roles"].get(role)
    require(view and updated["layout"]["roles"].get(role) == view, f"Missing original {role} projection in {updated['file']}")
    first = drawing_dimension(before, old, view=view)
    last = drawing_dimension(after, new, view=view)
    rows = verification["updated_dimensions"]
    require(len(rows) == 1 and native_dimension_key(first) == native_dimension_key(last)
            and rows[0]["before"] == first and rows[0]["after"] == last
            and math.isclose(rows[0]["expected_mm"], new, rel_tol=0, abs_tol=0.02),
            f"Native dimension in {view} does not match the independently read thickness edit in {updated['file']}")
    return view


def copy_thickness_pdf(source, destination, native, native_sha256, *, pdf_sha256=None):
    require(file_digest(native) == native_sha256, f"Native drawing changed while collecting the plate thickness PDF: {native}")
    require(has_pdf_signature(source), f"Invalid plate thickness PDF: {source}")
    digest = file_digest(source)
    require(pdf_sha256 is None or digest == pdf_sha256, f"Plate thickness PDF changed after verified export: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)
    require(file_digest(destination) == digest, f"Plate thickness PDF copy differs from {source}")
    return {"file": str(destination), "sha256": digest, "source_file": str(native), "source_sha256": native_sha256}


def inspect_thickness_pdfs(artifacts, verification, view, output):
    reference = None
    layouts = [verification[stage]["layout"] for stage in ("before", "after")]
    a, b = (layout["views"][view]["outline_mm"] for layout in layouts)
    left, bottom, right, top = min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])
    region = {"type": view, "origin_on_sheet": [(left + right) / 2, (bottom + top) / 2],
              "size_mm": [right - left, top - bottom]}
    for stage, layout in zip(("before", "after"), layouts, strict=True):
        artifact = artifacts[stage]
        file = Path(artifact["file"])
        require(file_digest(file) == artifact["sha256"], f"Plate thickness PDF changed before inspection: {file}")
        preview = file.with_suffix(".png")
        changes = {"reference_preview": reference, "change_view": region} if reference is not None else {}
        rendered = inspect_drawing_pdf(file, layout["size_mm"], preview, **changes)
        artifact["pdf_inspection"] = {**rendered, "preview": preview.relative_to(output).as_posix(),
                                      "preview_sha256": file_digest(preview)}
        reference = preview
    after = artifacts["after"]["pdf_inspection"]
    after["reference_preview_sha256"] = artifacts["before"]["pdf_inspection"]["preview_sha256"]
    after["view_region_mm"] = [left, bottom, right, top]


def require_solidworks_hole_diameter(drawing, value, *, count=2):
    row = drawing_dimension(drawing, value, "diameter")
    prefix = f"{count}×<MOD-DIAM>" if count > 1 else "<MOD-DIAM>"
    require(row.get("prefix", "").strip() == prefix and row.get("suffix", "").strip() == "通",
            f"Native diameter in {drawing['file']} is missing the count, diameter symbol or through-hole suffix: {row}")


def require_new_creo_iteration(original, updated, digest):
    old_name, old_version = document_version(original.name)
    new_name, new_version = document_version(updated.name)
    require(old_name.casefold() == new_name.casefold() and 0 < old_version < new_version
            and original.parent == updated.parent and file_digest(original) == digest,
            f"Creo did not write a new iteration and preserve {original}: {updated}")


def export_native_edit(adapter, source, fmt, output):
    digest = file_digest(source)
    target = output / Path(document_name(source.name)).with_suffix(f".{fmt}").name
    exported = adapter.export(source, fmt, target)
    signature = {"pdf": b"%PDF-", "step": b"ISO-10303-21;"}[fmt]
    with exported.open("rb") as stream:
        require(stream.read(len(signature)) == signature, f"Invalid edited {adapter.cad} {fmt}: {exported}")
    require(file_digest(source) == digest, f"{adapter.cad} export changed the edited source {source}")
    return {"format": fmt, "file": str(exported), "sha256": file_digest(exported),
            "source_file": str(source), "source_sha256": digest}


def exercise_native_edit(adapter, sources, output, report):
    copies = output / "native-edit"
    copies.mkdir()
    files = {role: copies / source.name for role, source in sources.items()}
    has_shaft = "shaft" in files
    require(has_shaft == ("shaft_drawing" in files), "Shaft native edit requires both the part and drawing")
    unload_order = ("assembly_drawing", "part_drawing", "assembly", "plate", "pad")
    if has_shaft:
        unload_order += ("shaft_drawing", "shaft")
    evidence = report["native_edit"] = {"directory": str(copies), "verified": False}

    def read(path, kind):
        data = adapter.read_native(path)
        require(data.get("source") == "cad" and data.get("kind") == kind
                and Path(data.get("file", "")).resolve() == path.resolve(), f"Wrong native {kind} readback for {path}")
        return data

    def saved(result, original):
        updated = Path(result.get("native_file", "")).resolve()
        require(updated.parent == original.parent.resolve()
                and document_name(updated.name).casefold() == document_name(original.name).casefold()
                and updated.is_file() and updated.stat().st_size > 0, f"Unexpected native output for {original}: {updated}")
        return updated

    def saved_edit_proof(result, model, edits):
        proof = result.get("saved_edit_verification", {})
        controls = {(row["op"], row["name"]): row for row in proof.get("commands", ())}
        expected = {(edit.op, edit.name): edit.value for edit in edits}
        require(proof.get("sha256") == file_digest(model) and controls.keys() == expected.keys()
                and all(row["expected"] == expected[key] and type(row["actual"]) in (float, int)
                        and math.isclose(row["actual"], expected[key], abs_tol=1e-6, rel_tol=0)
                        for key, row in controls.items()), f"No matching saved-control readback for {model}")
        return proof

    def read_fixture(stage, thickness, diameter=7, left_x=-25):
        # Read the assembly drawing first, before the expected assembly and parts are resident.
        assembly_drawing = read(files["assembly_drawing"], "drawing")
        evidence[stage + "_assembly_drawing"] = assembly_drawing
        require_references(assembly_drawing, {files["assembly"]})
        if adapter.cad == "creo" and "assembly_balloon_instances" in report:
            require_creo_bom(assembly_drawing, report["assembly_balloon_instances"])
        assembly = read(files["assembly"], "assembly")
        evidence[stage + "_assembly"] = assembly
        require_references(assembly, {files["plate"], files["pad"]})
        require_bbox(assembly, (80, 50, thickness + 6))
        drawing = read(files["part_drawing"], "drawing")
        evidence[stage + "_drawing"] = drawing
        require_references(drawing, {files["plate"]})
        part = read(files["plate"], "part")
        evidence[stage + "_part"] = part
        require_bbox(part, (80, 50, thickness))
        if adapter.cad in {"solidworks", "creo"}:
            require_plate_holes(part, thickness, diameter, centers=((left_x, 0), (25, 0)))
        else:
            require_through_hole_volume(part, thickness, diameter)
        return drawing, assembly_drawing

    def refresh(role, *dependencies):
        options = {"accept_native_ordinates": True} if adapter.cad == "solidworks" and role == "part_drawing" else {}
        refreshed = adapter.refresh(files[role], preload=[files[key] for key in dependencies], **options)
        evidence[role + "_regeneration"] = refreshed
        require(refreshed["status"] == "ok" and refreshed["dangling"] == 0,
                f"Native {role} refresh failed: {refreshed}")
        files[role] = saved(refreshed, files[role])

    artifacts = report["native_files"]
    order = {"drawing": 0, "assembly": 1, "part": 2}
    releases = [Path(item["path"]) for item in sorted(artifacts, key=lambda item: order[item["kind"]])]
    adapter.unload_generated(releases)
    try:
        for role, source in sources.items():
            shutil.copyfile(source, files[role])
        dependencies_by_role = {"assembly": ("plate", "pad"), "part_drawing": ("plate",), "assembly_drawing": ("assembly",)}
        if has_shaft:
            dependencies_by_role["shaft_drawing"] = ("shaft",)
        for role, dependencies in dependencies_by_role.items():
            adapter.retarget(files[role], {sources[key].name.casefold(): files[key] for key in dependencies})
        before, before_assembly = read_fixture("before", 12)
        evidence["before"] = before
        drawing_dimension(before, 12)
        drawing_dimension(before_assembly, 18)
        solidworks = adapter.cad == "solidworks"
        if solidworks:
            require_solidworks_hole_diameter(before, 7)
        else:
            evidence["hole_note_before"] = require_creo_hole_note(before, 7)
        adapter.unload_generated([files[role] for role in unload_order])

        model = adapter.inspect(files["plate"])
        edits = native_thickness_edit(adapter.cad, model)
        left = min(evidence["before_part"]["holes"], key=lambda row: row["center_mm"][0])
        if solidworks:
            horizontal = left.get("position_dimensions", {}).get("x")
            require(isinstance(horizontal, str) and "@SK_Mount" in horizontal,
                    f"The measured left hole is missing its editable X dimension: {left}")
            left_control = horizontal.split("@", 1)[0]
            datum = evidence["before_part"].get("hole_location_datum_mm")
            before_x, after_x = (25, 20) if datum is None else (-25 - datum[0], -20 - datum[0])
            for key, name, old, new in (("hole_control", left_control, before_x, after_x),
                                        ("hole_diameter_control", "Hole1Diameter", 7, 8)):
                control = hole_control(model, name, old)
                evidence[key + "_before"] = control
                change = parse_edits([{"op": "set_dimension", "name": control["name"], "value": new}])
                require(not check_edits(model, change), f"Hole control is not editable: {control}")
                edits.extend(change)
        else:
            evidence["hole_diameter_control_before"] = creo_hole_control(model, 7)
            left_control = left.get("coordinate_controls", {}).get("x")
            require(isinstance(left_control, str) and left_control.startswith("CADMCP_HOLEX_MOUNT_"),
                    f"The measured left Creo hole is missing its editable X dimension: {left}")
            change = parse_edits([{"op": "set_variable", "name": CREO_HOLE_PARAMETER, "value": 8},
                                  {"op": "set_variable", "name": left_control, "value": -20}])
            require(not check_edits(model, change), f"The Creo hole controls are not editable: {change}")
            edits.extend(change)
        evidence["edits"] = [edit.model_dump() for edit in edits]
        edited = adapter.apply_edits(files["plate"], edits)
        evidence["edit_regeneration"] = edited["regen"]
        require(edited["regen"]["status"] == "ok", f"Native part edit failed: {edited['regen']}")
        files["plate"] = saved(edited, files["plate"])
        evidence["plate_saved_edit_verification"] = saved_edit_proof(edited, files["plate"], edits)
        refresh("assembly", "plate")
        refresh("assembly_drawing", "plate", "assembly")
        refresh("part_drawing", "plate")
        evidence["drawing_regeneration"] = evidence["part_drawing_regeneration"]

        adapter.unload_generated([files[role] for role in unload_order])
        after, after_assembly = read_fixture("after", 16, 8, left_x=-20)
        first_ordinate, last_ordinate = verify_updated_dimension(before, after, 15, 20, "ordinate")
        evidence["hole_ordinate_before"], evidence["hole_ordinate_after"] = first_ordinate, last_ordinate
        if solidworks:
            model = adapter.inspect(files["plate"])
            evidence["hole_control_after"] = hole_control(model, left_control, after_x)
            evidence["hole_diameter_control_after"] = hole_control(model, "Hole1Diameter", 8)
            require_solidworks_hole_diameter(after, 8)
            evidence["hole_diameter_before"], evidence["hole_diameter_after"] = verify_updated_dimension(
                before, after, 7, 8, "diameter")
        else:
            evidence["hole_diameter_control_after"] = creo_hole_control(adapter.inspect(files["plate"]), 8)
            evidence["hole_note_after"] = require_creo_hole_note(after, 8)
            require(evidence["hole_note_before"]["id"] == evidence["hole_note_after"]["id"],
                    f"The original Creo hole note did not survive native regeneration in {after['file']}")
            require(first_ordinate.get("id") is not None and first_ordinate["id"] == last_ordinate.get("id"),
                    f"The original Creo ordinate object did not survive native regeneration in {after['file']}")
        require_dimensions(after, (("linear", 80), ("linear", 50), ("ordinate", 20),
                                   ("ordinate", 65), ("ordinate", 25)))
        require_dimensions(after_assembly, ASSEMBLY_PLANAR_DIMENSIONS)
        evidence["before_dimension"], evidence["after_dimension"] = verify_updated_dimension(before, after, 12, 16)
        evidence["before_assembly_dimension"], evidence["after_assembly_dimension"] = verify_updated_dimension(
            before_assembly, after_assembly, 18, 22)
        adapter.unload_generated([files[role] for role in unload_order])
        evidence["deliverables"] = [export_native_edit(adapter, files[role], "pdf", copies)
                                    for role in ("part_drawing", "assembly_drawing")]
        if has_shaft:
            shaft, drawing = files["shaft"], files["shaft_drawing"]

            def read_shaft(seat, bore, deviation, *, shoulder=36):
                figure = read(files["shaft_drawing"], "drawing")
                require_references(figure, {files["shaft"]})
                solid = read(files["shaft"], "part")
                if solidworks:
                    require_solidworks_shaft_section(figure, seat, bore, deviation)
                    require_stepped_shaft(solid, seat, bore)
                    require(math.isclose(solid["end_datum_mm"], seat + 62, abs_tol=0.02),
                            f"SolidWorks terminal datum is stale in {files['shaft']}")
                else:
                    require_creo_shaft_section(figure, seat, bore, deviation, shoulder=shoulder)
                    require_creo_hollow_shaft(solid, seat, bore, shoulder=shoulder)
                return figure, solid

            previous, measured = read_shaft(22, 10, 0.015)
            evidence["shaft_before"] = {"drawing": previous, "part": measured}
            previous_digests = {path: file_digest(path) for path in (shaft, drawing)}
            adapter.unload_generated([drawing, shaft])
            if solidworks:
                controls = measured["shaft_controls"]
                changes = parse_edits([{"op": "set_dimension", "name": controls[key], "value": value}
                                       for key, value in (("ShaftL1@SK_Shaft", 25), (BORE_DIM, 12))])
            else:
                changes = parse_edits([{"op": "set_variable", "name": key, "value": value}
                                       for key, value in CREO_SHAFT_EDIT.items()])
            evidence["shaft_edits"] = [change.model_dump() for change in changes]
            require(not check_edits(adapter.inspect(shaft), changes), f"{adapter.cad} shaft controls cannot be edited")
            edit = adapter.apply_edits(shaft, changes)
            evidence["shaft_edit"] = edit
            require(edit["regen"]["status"] == "ok", f"{adapter.cad} shaft edit failed: {edit}")
            files["shaft"] = saved(edit, shaft)
            evidence["shaft_saved_edit_verification"] = saved_edit_proof(edit, files["shaft"], changes)
            if solidworks:
                require(files["shaft"] == shaft, f"SolidWorks shaft was saved to a different path: {files['shaft']}")
            else:
                require_new_creo_iteration(shaft, files["shaft"], previous_digests[shaft])
            refresh("shaft_drawing", "shaft")
            if not solidworks:
                require_new_creo_iteration(drawing, files["shaft_drawing"], previous_digests[drawing])
            shaft, drawing = files["shaft"], files["shaft_drawing"]
            adapter.unload_generated([drawing, shaft])
            current, measured = read_shaft(25, 12, 0.018, shoulder=36 if solidworks else 34)
            evidence["shaft_after"] = {"drawing": current, "part": measured}
            evidence["shaft_length"] = verify_updated_dimension(previous, current, 84, 87)
            if solidworks:
                evidence["shaft_bore"] = verify_updated_dimension(previous, current, 10, 12, "diameter")
            else:
                before_notes = previous["shaft_drawing"]["diameters"]
                after_notes = current["shaft_drawing"]["diameters"]
                require({name: note["id"] for name, note in before_notes.items()}
                        == {name: note["id"] for name, note in after_notes.items()},
                        f"Creo did not preserve the original shaft diameter notes in {drawing}")
                evidence["shaft_bore"] = before_notes[CREO_BORE], after_notes[CREO_BORE]
            adapter.unload_generated([drawing, shaft])
            digests = {path: file_digest(path) for path in (shaft, drawing)}
            if not solidworks:
                rejected = adapter.apply_edits(shaft, parse_edits([{"op": "set_variable", "name": CREO_BORE, "value": 19}]))
                evidence["shaft_wall_rejection"] = rejected["regen"]
                require(rejected["regen"]["status"] == "errors" and "radial wall" in str(rejected["regen"].get("errors"))
                        and adapter.current_document(shaft) == shaft and file_digest(shaft) == digests[shaft],
                        f"Creo accepted an undersized bore wall or modified the current native iteration: {rejected}")
            evidence["shaft_deliverables"] = [export_native_edit(adapter, native, fmt, copies)
                                              for native, fmt in ((drawing, "pdf"), (shaft, "step"))]
            require({path: file_digest(path) for path in digests} == digests,
                    f"{adapter.cad} shaft exports changed the native part or drawing")
    finally:
        try:
            adapter.unload_generated([files[role] for role in unload_order])
        except Exception as exc:  # noqa: BLE001
            evidence["cleanup_error"] = repr(exc)
        for item in artifacts:
            require(file_digest(Path(item["path"])) == item["sha256"], f"Native edit modified release file {item['path']}")
    evidence["verified"] = True


def require_inventor_bom(drawing):
    rows = drawing.get("bom_rows", ())
    balloons = drawing.get("balloons", ())
    require(drawing.get("dangling") == 0 and len(rows) == len(balloons) == 2
            and {row[1]: float(row[2]) for row in rows} == {"ACP-01": 1, "ACP-02": 1}
            and sorted((row["item"], row["part_no"]) for row in balloons) == sorted((str(row[0]), row[1]) for row in rows),
            f"Inventor drawing did not retain its parts list and balloons: {drawing.get('file')}")


def require_inventor_placement(assembly, files, seat):
    components = {row["instance"]: row for row in assembly.get("components", ())}
    require(set(components) == {"base", "pad"}, f"Unexpected Inventor assembly occurrences: {components}")
    for instance, role, expected_z, grounded in (("base", "plate", 0, True), ("pad", "pad", seat, False)):
        occurrence = components[instance]
        require(Path(occurrence["file"]).resolve() == files[role].resolve()
                and occurrence["grounded"] is grounded
                and math.isclose(occurrence["transform"][2][3], expected_z, abs_tol=0.02),
                f"Wrong Inventor occurrence reference or placement for {instance}: {occurrence}")


def exercise_inventor_native_edit(adapter, sources, output, report):
    folder = output / "native-edit"
    folder.mkdir()
    files = {role: folder / source.name for role, source in sources.items()}
    dependencies = {"assembly": ("plate", "pad"), "part_drawing": ("plate",), "assembly_drawing": ("assembly",)}
    roles = {"assembly_drawing": "drawing", "assembly": "assembly", "part_drawing": "drawing", "plate": "part"}
    has_shaft = "shaft" in files
    if has_shaft:
        dependencies["shaft_drawing"] = ("shaft",)
        roles.update(shaft_drawing="drawing", shaft="part")
    evidence = report["native_edit"] = {"verified": False}

    def read_fixture(thickness, diameter, seat, shaft_length, bore, deviation, mounting_x):
        # Opening the drawing first exposes incorrect resolution of its references.
        results = {}
        for role, kind in roles.items():
            result = adapter.read_native(files[role])
            require(result.get("source") == "cad" and result.get("kind") == kind
                    and Path(result.get("file", "")).resolve() == files[role].resolve(), f"Wrong native readback for {files[role]}")
            require_references(result, {files[key] for key in dependencies.get(role, ())})
            results[role] = result
        require_inventor_bom(results["assembly_drawing"])
        require_bbox(results["assembly"], (80, 50, thickness - seat))
        require_inventor_placement(results["assembly"], files, seat)
        require_bbox(results["plate"], (80, 50, thickness))
        require_plate_holes(results["plate"], thickness, diameter,
                            centers=((mounting_x, 0), (25, 0)), field="through_holes")
        if has_shaft:
            require_stepped_shaft(results["shaft"], shaft_length, bore)
            require_inventor_shaft_section(results["shaft_drawing"], shaft_length, bore, deviation)
        return results

    try:
        for role, source in sources.items():
            shutil.copy2(source, files[role])
        for role, refs in dependencies.items():
            adapter.retarget(files[role], {files[key].name.casefold(): files[key] for key in refs})
        evidence["before"] = before = read_fixture(12, 7, -6, 22, 10, 0.015, -25)
        plate_model = adapter.inspect(files["plate"])
        position = [row["name"] for row in plate_model["variables"] if row["name"].startswith("CADMCP_HoleX_Mount_")
                    and math.isclose(row["value"], -25, rel_tol=0, abs_tol=0.02)]
        require(len(position) == 1, "Inventor must expose one original left mounting hole X control")
        updates_by_role = {"plate": {"CADMCP_Thickness": 16, "CADMCP_Dia_Mount": 8, position[0]: -20},
                           "assembly": {"Seat": -7}}
        if has_shaft:
            updates_by_role["shaft"] = {"CADMCP_ShaftL1": 25, "CADMCP_BoreD1": 12}
        for role, updates in updates_by_role.items():
            edits = parse_edits([{"op": "set_variable", "name": name, "value": value} for name, value in updates.items()])
            errors = [item for item in check_edits(adapter.inspect(files[role]), edits) if item["severity"] == "error"]
            require(not errors, f"Inventor controls are not editable for {role}: {errors}")
            edited = adapter.apply_edits(files[role], edits)
            evidence[role + "_edit"] = edited
            require(edited["regen"]["status"] == "ok", f"Inventor native edit failed for {role}: {edited}")
        for role in dependencies:
            rebuilt = adapter.refresh(files[role], preload=[files[key] for key in dependencies[role]])
            evidence[role + "_regeneration"] = rebuilt
            require(rebuilt["status"] == "ok" and rebuilt["dangling"] == 0, f"Inventor refresh failed for {role}: {rebuilt}")
        adapter.unload_generated(list(files.values()))
        evidence["after"] = after = read_fixture(16, 8, -7, 25, 12, 0.018, -20)
        require_dimensions(after["part_drawing"], (("linear", 80), ("linear", 50), ("ordinate", 20),
                                                   ("ordinate", 65), ("ordinate", 25)))
        require_dimensions(after["assembly_drawing"], ASSEMBLY_PLANAR_DIMENSIONS)
        evidence["thickness"] = verify_updated_dimension(before["part_drawing"], after["part_drawing"], 12, 16)
        evidence["hole_diameter"] = verify_updated_dimension(before["part_drawing"], after["part_drawing"], 7, 8, "diameter")
        evidence["hole_position"] = verify_updated_dimension(before["part_drawing"], after["part_drawing"], 15, 20, "ordinate")
        evidence["assembly_height"] = verify_updated_dimension(before["assembly_drawing"], after["assembly_drawing"], 18, 23)
        evidence["interference"] = adapter.measure_interference(files["assembly"])
        require(evidence["interference"] == {"interferences": []}, "Edited Inventor fixture contains native interference")
        adapter.unload_generated(list(files.values()))
        evidence["deliverables"] = [export_native_edit(adapter, files[role], "pdf", folder)
                                    for role in ("part_drawing", "assembly_drawing")]
        if has_shaft:
            previous, current = before["shaft_drawing"], after["shaft_drawing"]
            evidence["shaft_length"] = verify_updated_dimension(previous, current, 84, 87)
            evidence["shaft_bore"] = verify_updated_dimension(previous, current, 10, 12, "diameter")
            evidence["deliverables"].extend(export_native_edit(adapter, files[role], fmt, folder)
                                            for role, fmt in (("shaft", "step"), ("shaft_drawing", "pdf")))
    finally:
        try:
            adapter.unload_generated(list(files.values()))
        finally:
            for artifact in report["native_files"]:
                require(file_digest(Path(artifact["path"])) == artifact["sha256"], f"Inventor edit changed the release {artifact['path']}")
    evidence["verified"] = True


def require_plate_holes(model, thickness, diameter, *, centers=((-25, 0), (25, 0)), field="holes"):
    require_through_hole_volume(model, thickness, diameter)
    holes = sorted(model.get(field, ()), key=lambda hole: hole["center_mm"])
    require(len(holes) == len(centers) and all(
        hole["name"] == "Mount" and math.isclose(hole["diameter_mm"], diameter, abs_tol=0.02)
        and len(hole["center_mm"]) == 2 and math.dist(hole["center_mm"], center) <= 0.02
        and len(hole["depth_bounds_mm"]) == 2 and math.dist(hole["depth_bounds_mm"], (0, thickness)) <= 0.02
        for hole, center in zip(holes, centers)
    ), f"Wrong native through-hole geometry in {model['file']}: {holes}")


def require_nx_hole_label(drawing, diameter):
    row = drawing_dimension(drawing, diameter, "diameter")
    require(row.get("prefix") == "2×" and row.get("suffix") == "通",
            f"NX drawing is missing the group count or through-hole suffix in {drawing['file']}: {row}")


def balloons_match_plan(balloons, planned_instances):
    actual = {row["part_no"]: row["instance"] for row in balloons}
    return (actual == planned_instances and actual.get("ACP-01") == "base"
            and actual.get("ACP-02") in {"pad#1", "pad#2"})


def require_creo_bom(drawing, planned_instances):
    bom = drawing.get("native_bom") or {}
    rows, balloons = bom.get("rows", ()), bom.get("balloons", ())
    require(len(rows) == len(balloons) == 2
            and {row["part_no"]: (row["title"], row["qty"], row["material"]) for row in rows} == {
                "ACP-01": ("验收安装板", 1, "AL6061-T6"), "ACP-02": ("验收垫块", 1, "AL6061-T6")}
            and {(row["item"], row["part_no"]) for row in balloons} == {(row["item"], row["part_no"]) for row in rows}
            and {row["part_no"]: row["instance"] for row in balloons} == planned_instances == {"ACP-01": "base", "ACP-02": "pad"}
            and all(row["view"].casefold() == "v_front" for row in balloons),
            f"Creo drawing has no verified repeat-region BOM and instance-linked balloons: {drawing.get('file')}. "
            "Configure templates.assembly_bom_table and use a current Creo TOOLKIT bridge.")


def require_nx_bom(drawing, planned_instances):
    rows = drawing.get("parts_list", ())
    balloons = drawing.get("balloons", ())
    items = {row["part_no"]: row["item"] for row in rows}
    require(drawing.get("dangling") == 0 and len(rows) == len(balloons) == 2
            and set(items.values()) == {"1", "2"}
            and {row["part_no"]: (row["qty"], row["title"], row["material"]) for row in rows} == {
                "ACP-01": ("1", "验收安装板", "AL6061-T6"), "ACP-02": ("2", "验收垫块", "AL6061-T6")}
            and {row["part_no"]: row["item"] for row in balloons} == items
            and balloons_match_plan(balloons, planned_instances)
            and all(row["associated"] is True and row["view"] in drawing["views"] for row in balloons),
            f"NX drawing did not retain its parts list and instance-linked balloons: {drawing['file']}")


def require_fixture_placement(assembly, files, seat):
    components = {row["instance"]: row for row in assembly.get("components", ())}
    poses = {"base": ("plate", (0, 0, 0)), "pad#1": ("pad", (0, 0, seat)), "pad#2": ("pad", (22, 0, seat))}
    require(set(components) == poses.keys() and len(assembly["components"]) == len(poses),
            f"Unexpected native assembly occurrences: {components}")
    for instance, (role, origin) in poses.items():
        occurrence = components[instance]
        transform = occurrence["transform"]
        expected = [[1, 0, 0, origin[0]], [0, 1, 0, origin[1]], [0, 0, 1, origin[2]], [0, 0, 0, 1]]
        require(Path(occurrence["file"]).resolve() == files[role].resolve()
                and len(transform) == 4 and all(len(row) == 4 and math.dist(row, want) <= 0.02
                                               for row, want in zip(transform, expected)),
                f"Wrong native occurrence reference or placement for {instance}: {occurrence}")
    return components


def require_nx_placement(assembly, files, seat):
    require_fixture_placement(assembly, files, seat)
    constraints = assembly.get("constraints", ())
    require(len(constraints) == 2 and {(row["type"], row["status"], tuple(row["components"])) for row in constraints}
            == {("fix", "solved", ("base",)), ("bond", "solved", ("base", "pad#1", "pad#2"))},
            f"NX assembly did not retain its solved constraints: {constraints}")


def require_nx_hollow_shaft(model, seat, diameter):
    length = seat + 62
    require_bbox(model, (36, 36, length))
    steps = model.get("shaft_steps", ())
    expected = ((0, seat, 25), (seat, seat + 38, 36), (seat + 38, length, 20))
    require(model.get("base_type") == "shaft" and "ThroughBore" in model.get("feature_names", ())
            and len(steps) == len(expected) and all(
                len(row["axial_bounds_mm"]) == 2 and math.dist((*row["axial_bounds_mm"], row["diameter_mm"]), want) <= 0.02
                for row, want in zip(steps, expected)), f"NX lost an editable shaft feature or axial step in {model['file']}")
    holes = model.get("holes", ())
    require(len(holes) == 1, f"NX should return exactly one bore in {model['file']}: {holes}")
    hole = holes[0]
    require(hole["name"] == "BORE1" and len(hole["center_mm"]) == len(hole["depth_bounds_mm"]) == 2
            and math.dist(hole["center_mm"], (0, 0)) <= 0.02 and math.dist(hole["depth_bounds_mm"], (0, length)) <= 0.02
            and math.isclose(hole["diameter_mm"], diameter, abs_tol=0.02), f"NX shaft bore is not coaxial and through: {hole}")
    volume = sum(math.pi * (outside**2 - diameter**2) / 4 * (end - start) for start, end, outside in expected)
    require(math.isclose(model.get("volume_mm3", 0), volume, rel_tol=0, abs_tol=0.1),
            f"Wrong NX shaft volume in {model['file']}: {model.get('volume_mm3')}, expected {volume:.3f} mm³")


def require_nx_shaft_section(drawing, seat, diameter, upper_deviation):
    length = seat + 62
    sections = drawing.get("sections", ())
    require(drawing.get("views") == ["front"] and drawing.get("dangling") == 0
            and len(sections) == 1, f"Missing valid NX shaft section in {drawing['file']}: {sections}")
    section = sections[0]
    require(section["view"] == "front" and section["hatched"] is True and section["through_model"] is False
            and math.isclose(section["offset_mm"], 0, abs_tol=0.02), f"NX shaft section is not hatched through the axis: {section}")
    for height in (-diameter / 2, diameter / 2):
        intervals = sorted(edge["axial_bounds_mm"] for edge in section["walls"]
                           if math.isclose(edge["height_mm"], height, abs_tol=0.02))
        end = 0.0
        for start, stop in intervals:
            require(-0.02 <= start <= end + 0.02 and start < stop <= length + 0.02,
                    f"NX section wall contains a gap or extends past the shaft in {drawing['file']}: {intervals}")
            end = max(end, stop)
        require(math.isclose(end, length, abs_tol=0.02), f"NX section does not show the entire bore wall in {drawing['file']}: {intervals}")
    centerlines = drawing.get("centerlines", ())
    require(len(centerlines) == 1 and centerlines[0].get("name") == "shaft_axis" and centerlines[0].get("view") == "front"
            and centerlines[0].get("associative") is True and len(centerlines[0].get("axial_bounds_mm", ())) == 2
            and math.dist(centerlines[0]["axial_bounds_mm"], [0, length]) <= 0.02,
            f"NX drawing did not retain the full shaft centerline: {centerlines}")
    require_dimensions(drawing, tuple(("linear", value) for value in (seat, 38, 24, length))
                       + tuple(("diameter", value) for value in (25, 36, 20, diameter)))
    bore = drawing_dimension(drawing, diameter, "diameter")
    heights = bore.get("section_wall_heights_mm", ())
    fit = bore.get("fit", {})
    require(bore["name"] == "bore0_dia" and bore["view"] == "front" and bore.get("prefix") == "<O>" and bore.get("suffix") == "H7"
            and len(heights) == 2 and math.dist(heights, (-diameter / 2, diameter / 2)) <= 0.02
            and fit.get("code") == "H7" and fit.get("mode") == "deviations" and fit.get("decimals") == 3
            and math.isclose(fit.get("upper_mm", math.inf), upper_deviation, abs_tol=1e-6)
            and math.isclose(fit.get("lower_mm", math.inf), 0, abs_tol=1e-6),
            f"NX bore fit or wall association differs in {drawing['file']}: {bore}")
    require(drawing_dimension(drawing, length)["name"] == "overall_z", f"NX section lost its named overall length in {drawing['file']}")


def exercise_nx_native_edit(adapter, sources, output, report):
    folder = output / "native-edit"
    folder.mkdir()
    files = {role: folder / source.name for role, source in sources.items()}
    dependencies = {"assembly": ("plate", "pad"), "part_drawing": ("plate",), "assembly_drawing": ("assembly",),
                    "shaft_drawing": ("shaft",)}
    evidence = report["native_edit"] = {"directory": str(folder), "verified": False}

    def read_fixture(stage, thickness, diameter, left_x, seat, bore, bore_deviation):
        results = evidence[stage] = {}
        for role, kind in (("assembly_drawing", "drawing"), ("assembly", "assembly"),
                           ("part_drawing", "drawing"), ("plate", "part"), ("shaft_drawing", "drawing"), ("shaft", "part")):
            result = results[role] = adapter.read_native(files[role])
            require(result.get("source") == "cad" and result.get("kind") == kind
                    and Path(result.get("file", "")).resolve() == files[role].resolve(), f"Wrong NX readback for {files[role]}")
            require_references(result, {files[key] for key in dependencies.get(role, ())})
        require_nx_bom(results["assembly_drawing"], report["assembly_balloon_instances"])
        require_bbox(results["assembly"], (80, 50, thickness + 6))
        require_nx_placement(results["assembly"], files, -6)
        require_bbox(results["plate"], (80, 50, thickness))
        require_plate_holes(results["plate"], thickness, diameter, centers=((left_x, 0), (25, 0)))
        require_nx_hole_label(results["part_drawing"], diameter)
        require_dimensions(results["part_drawing"], (("linear", 80), ("linear", 50), ("ordinate", left_x + 40),
                                                     ("ordinate", 65), ("ordinate", 25)))
        require_dimensions(results["assembly_drawing"], ASSEMBLY_PLANAR_DIMENSIONS)
        require_nx_hollow_shaft(results["shaft"], seat, bore)
        require_nx_shaft_section(results["shaft_drawing"], seat, bore, bore_deviation)
        return results

    def edit_part(role, changes, evidence_key):
        edits = parse_edits([{"op": "set_variable", "name": name, "value": value} for name, value in changes])
        require(not check_edits(adapter.inspect(files[role]), edits), f"NX {role} controls are not editable")
        evidence[evidence_key] = [edit.model_dump() for edit in edits]
        edited = evidence[role + "_edit"] = adapter.apply_edits(files[role], edits)
        require(edited["regen"]["status"] == "ok" and Path(edited.get("native_file", "")).resolve() == files[role].resolve(),
                f"NX native {role} edit failed: {edited}")

    try:
        for role, source in sources.items():
            shutil.copy2(source, files[role])
        before = read_fixture("before", 12, 7, -25, 22, 10, 0.015)
        left = [row["name"] for row in adapter.inspect(files["plate"])["variables"]
                if row["name"].startswith("CADMCP_HoleX_Mount_") and math.isclose(row["value"], -25, abs_tol=0.002)]
        require(len(left) == 1, f"Expected one editable NX coordinate for the left installation hole: {left}")
        edit_part("plate", (("CADMCP_Thickness", 16), ("CADMCP_Dia_Mount", 8), (left[0], -20)), "edits")
        edit_part("shaft", (("CADMCP_ShaftL1", 25), ("CADMCP_BoreD1", 12)), "shaft_edits")
        for role in ("assembly", "assembly_drawing", "part_drawing", "shaft_drawing"):
            rebuilt = evidence[role + "_regeneration"] = adapter.refresh(files[role], preload=[files[key] for key in dependencies[role]])
            require(rebuilt["status"] == "ok" and rebuilt["dangling"] == 0
                    and Path(rebuilt.get("native_file", "")).resolve() == files[role].resolve(),
                    f"NX native {role} refresh failed: {rebuilt}")
        after = read_fixture("after", 16, 8, -20, 25, 12, 0.018)
        for key, role, old, new, kind in (("thickness", "part_drawing", 12, 16, "linear"),
                                          ("hole_diameter", "part_drawing", 7, 8, "diameter"),
                                          ("hole_x_ordinate", "part_drawing", 15, 20, "ordinate"),
                                          ("assembly_height", "assembly_drawing", 18, 22, "linear"),
                                          ("shaft_length", "shaft_drawing", 84, 87, "linear"),
                                          ("shaft_bore", "shaft_drawing", 10, 12, "diameter")):
            original, updated = verify_updated_dimension(before[role], after[role], old, new, kind)
            require(original.get("id") and original["id"] == updated.get("id"),
                    f"The original NX dimension object did not survive regeneration in {after[role]['file']}")
            evidence[key] = original, updated
        for key in ("parts_list", "balloons"):
            original, updated = (sorted(stage["assembly_drawing"][key], key=lambda row: row["item"]) for stage in (before, after))
            require(original == updated, f"NX assembly drawing changed its {key} during regeneration")
        evidence["interference"] = adapter.measure_interference(files["assembly"])
        require(evidence["interference"] == {"interferences": []}, "Edited NX fixture contains native interference")
        evidence["deliverables"] = [export_native_edit(adapter, files[role], "pdf", folder)
                                    for role in ("part_drawing", "assembly_drawing")]
        evidence["shaft_deliverables"] = [export_native_edit(adapter, files[role], fmt, folder)
                                          for role, fmt in (("shaft_drawing", "pdf"), ("shaft", "step"))]
    finally:
        for artifact in report["native_files"]:
            require(file_digest(Path(artifact["path"])) == artifact["sha256"], f"NX native edit changed the archive {artifact['path']}")
    evidence["verified"] = True


def require_solidedge_placement(assembly, files, seat):
    components = require_fixture_placement(assembly, files, seat)
    constraints = assembly.get("constraints", ())
    require(all(row.get("grounded") is True for row in components.values())
            and len(constraints) == len(components)
            and {(row["type"], row["status"], tuple(row["components"])) for row in constraints}
            == {("fix", "solved", (name,)) for name in components},
            f"Solid Edge assembly lost its solved ground relationships: {constraints}")


def require_solidedge_hole_label(drawing, diameter):
    row = drawing_dimension(drawing, diameter, "diameter")
    require((row["name"], row.get("prefix"), row.get("suffix")) == ("Mount", "2×", "通"),
            f"Solid Edge drawing did not retain its associative group diameter: {row}")


def require_solidedge_assembly_drawing(drawing, plate, pad, planned_instances):
    rows = drawing.get("parts_list", ())
    balloons = drawing.get("balloons", ())
    require(len(rows) == len(balloons) == 2
            and {tuple(row[1:]) for row in rows} == {
                ("ACP-01", "验收安装板", 1, "AL6061-T6"), ("ACP-02", "验收垫块", 2, "AL6061-T6")}
            and len({row[0] for row in rows}) == 2
            and {(row["item"], row["part_no"]) for row in balloons} == {tuple(row[:2]) for row in rows}
            and {(row["part_no"], row["file"].casefold()) for row in balloons}
            == {("ACP-01", plate.name.casefold()), ("ACP-02", pad.name.casefold())}
            and balloons_match_plan(balloons, planned_instances)
            and all(row["associative"] and row["linked_to_parts_list"] for row in balloons),
            f"Solid Edge drawing lost its native parts list or instance-linked balloons: {drawing['file']}")
    section = drawing.get("section") or {}
    hatches = section.get("hatch_boundaries", {})
    require(section.get("associative") is True and (section["view"], section["parent"], section["axis"], section["label"])
            == ("front", "top", "y", "B") and math.isclose(section["plane_mm"], 3, abs_tol=0.02)
            and hatches.keys() == {"base", "pad#1", "pad#2"} and all(count > 0 for count in hatches.values())
            and not section["excluded"], f"Solid Edge drawing lost the full assembly section: {section}")


def require_stepped_shaft(model, seat, diameter):
    length = seat + 62
    require_bbox(model, (36, 36, length))
    steps = model.get("shaft_steps", ())
    expected = ((seat, 25), (38, 36), (24, 20))
    require(model.get("base_type") == "shaft" and "Base" in model.get("feature_names", ())
            and len(steps) == len(expected)
            and all(len(row) == 2 and math.dist(row, want) <= 0.02 for row, want in zip(steps, expected)),
            f"Native CAD did not retain the editable shaft profile in {model['file']}: {steps}")
    holes = model.get("holes", ())
    require(len(holes) == 1 and holes[0]["name"] == "BORE1"
            and math.dist(holes[0]["center_mm"], (0, 0)) <= 0.02
            and math.dist((*holes[0]["depth_bounds_mm"], holes[0]["diameter_mm"]), (0, length, diameter)) <= 0.02,
            f"Native CAD did not retain the full coaxial bore in {model['file']}: {holes}")


def require_creo_hollow_shaft(model, seat, diameter, *, shoulder=36):
    length = seat + 62
    require_bbox(model, (shoulder, shoulder, length))
    shaft = model.get("shaft") or {}
    spans = shaft.get("outer_spans_mm") or []
    expected = ((25, 0, seat), (shoulder, seat, seat + 38), (20, seat + 38, length))
    require(len(spans) == len(expected) and all(math.dist(row, want) <= 0.02 for row, want in zip(spans, expected)),
            f"Invalid Creo shaft cylinder spans in {model['file']}: {spans}")
    bore = shaft.get("bore_span_mm") or []
    require(len(bore) == 3 and math.dist(bore, (diameter, 0, length)) <= 0.02,
            f"Creo shaft lost its full-length coaxial bore in {model['file']}: {bore}")
    require(math.isclose(shaft.get("end_z_mm", math.inf), length, rel_tol=0, abs_tol=0.02),
            f"Creo shaft terminal datum is stale in {model['file']}")
    steps = ((seat, 25), (38, shoulder), (24, 20))
    controls = {f"CADMCP_SHAFT_{axis}{index}": value for index, step in enumerate(steps, 1)
                for axis, value in zip("LD", step)}
    controls[CREO_BORE] = diameter
    actual = shaft.get("parameters_mm") or {}
    symbols = shaft.get("driving_dimensions") or []
    require(actual.keys() == controls.keys() and all(math.isclose(actual[k], v, rel_tol=0, abs_tol=0.02)
                                                      for k, v in controls.items())
            and len(symbols) == len(set(symbols)) == 10 and all(symbols),
            f"Creo shaft lost native driving controls in {model['file']}: {actual}, {symbols}")
    volume = math.pi / 4 * sum(span * (outer ** 2 - diameter ** 2) for span, outer in steps)
    require(math.isclose(model.get("volume_mm3", math.inf), volume, rel_tol=0, abs_tol=0.2),
            f"Wrong Creo shaft solid volume in {model['file']}, expected {volume:.3f} mm³")


def require_creo_shaft_section(drawing, seat, diameter, deviation, *, shoulder=36):
    evidence = drawing.get("shaft_drawing") or {}
    section = evidence.get("section") or {}
    require((section.get("name", "").upper(), section.get("view")) == (CREO_SHAFT_SECTION, CREO_SHAFT_VIEW)
            and all(section.get(key) is True for key in ("full", "planar", "axis_right", "view_normal"))
            and all(section.get(key) == 1 for key in ("count", "cut_bodies", "hatched_bodies")),
            f"Creo drawing lost its full hatched shaft section in {drawing['file']}: {section}")
    axial = evidence.get("axial") or {}
    lengths = {CREO_SHAFT_LENGTH_PREFIX + str(i): value for i, value in enumerate((seat, 38, 24), 1)}
    lengths[CREO_SHAFT_TOTAL] = seat + 62
    require(axial.keys() == lengths.keys(), f"Creo drawing lost the shaft length chain in {drawing['file']}")
    for name, value in lengths.items():
        row = axial[name]
        require(row.get("name", "").upper() == name and row.get("view") == CREO_SHAFT_VIEW
                and row.get("kind") == "linear" and row.get("associative") is True and row.get("nominal") is True
                and math.isclose(row.get("value_mm", math.inf), value, rel_tol=0, abs_tol=0.02),
                f"Invalid Creo shaft dimension {name} in {drawing['file']}: {row}")
    notes = evidence.get("diameters") or {}
    rims = {"CADMCP_SHAFT_D1": (25, 0), "CADMCP_SHAFT_D2": (shoulder, seat),
            "CADMCP_SHAFT_D3": (20, seat + 38), CREO_BORE: (diameter, seat + 62)}
    require(notes.keys() == rims.keys(), f"Creo drawing lost shaft diameter notes in {drawing['file']}")
    for control, (size, axial_mm) in rims.items():
        note = notes[control]
        suffix = f"H7(+{deviation:.3f}/0)" if control == CREO_BORE else ""
        raw = [row for row in drawing.get("note_details", ()) if row.get("id") == note.get("id")]
        leaders = raw[0].get("circular_leaders", ()) if len(raw) == 1 else ()
        symbolic = normalize("NFKC", raw[0].get("symbolic_text", "")).strip() if len(raw) == 1 else ""
        evaluated = normalize("NFKC", raw[0].get("text", "")).strip() if len(raw) == 1 else ""
        nominal = VALUE_TOKEN.match(evaluated)
        expected_symbolic = f"Φ&{control}:att_mdl mm {suffix}".rstrip()
        require(type(note.get("id")) is int and note.get("fit_text") == suffix
                and note.get("symbolic_text") == symbolic == expected_symbolic
                and nominal is not None and math.isclose(float(nominal[1]), size, rel_tol=0, abs_tol=0.02)
                and evaluated[nominal.end():].strip() == suffix
                and len(leaders) == 1 and leaders[0].get("view") == CREO_SHAFT_VIEW
                and math.isclose(leaders[0].get("diameter_mm", math.inf), size, rel_tol=0, abs_tol=0.02)
                and math.isclose(leaders[0].get("axial_mm", math.inf), axial_mm, rel_tol=0, abs_tol=0.02)
                and math.isclose(note.get("diameter_mm", math.inf), size, rel_tol=0, abs_tol=0.02),
                f"Creo shaft lost the linked diameter or fit for {control} in {drawing['file']}: {note}, {leaders}")
    require(len({note["id"] for note in notes.values()}) == len(notes),
            f"Creo shaft reused a diameter note in {drawing['file']}")
    return notes[CREO_BORE]


def require_shaft_section_dimensions(drawing, seat, diameter):
    section = drawing.get("section") or {}
    hatch_regions = section.get("hatch_boundaries", 0) or sum(count > 0 for count in section.get("hatch_counts", ()))
    require(drawing.get("views") == ["front"] and drawing.get("dangling") == 0
            and section.get("associative") is True and section["view"] == "front"
            and math.isclose(section["axis_offset_mm"], 0, abs_tol=0.02) and hatch_regions >= 2,
            f"Native drawing lost the longitudinal bore section: {section}")
    require_dimensions(drawing, tuple(("linear", value) for value in (seat, 38, 24, seat + 62))
                       + tuple(("diameter", value) for value in (25, 36, 20, diameter)))
    overall = drawing_dimension(drawing, seat + 62)
    require(overall.get("ref", overall["name"]) == "overall_z",
            f"Native section lost the named overall shaft length in {drawing['file']}")
    return drawing_dimension(drawing, diameter, "diameter")


def require_solidworks_shaft_section(drawing, seat, diameter, deviation):
    bore = require_shaft_section_dimensions(drawing, seat, diameter)
    fit = bore.get("fit", {})
    require((bore.get("ref"), bore.get("prefix"), bore.get("suffix")) == ("bore0_dia", "<MOD-DIAM>", f"H7(+{deviation:.3f}/0)")
            and fit.get("code") == "H7" and fit.get("mode") == "deviations"
            and math.isclose(fit.get("upper_mm", math.inf), deviation, abs_tol=1e-6)
            and math.isclose(fit.get("lower_mm", math.inf), 0., abs_tol=1e-6),
            f"SolidWorks section lost the linked H7 bore dimension or correct deviations: {bore}")
    length = seat + 62
    walls = drawing["section"].get("walls", ())
    require(len(walls) == 2 and all(math.dist(row["axial_bounds_mm"], (0, length)) <= 0.02 for row in walls)
            and math.dist(sorted(row["height_mm"] for row in walls), (-diameter / 2, diameter / 2)) <= 0.02,
            f"SolidWorks section lost both full-length bore walls: {walls}")
    centerlines = drawing.get("centerlines", ())
    require(len(centerlines) == 1 and centerlines[0]["view"] == "front" and centerlines[0]["associative"]
            and centerlines[0]["line_length_mm"] >= length - 0.02,
            f"SolidWorks section lost its full-length associative centerline: {centerlines}")


def require_solidedge_shaft_section(drawing, seat, diameter, deviation):
    bore = require_shaft_section_dimensions(drawing, seat, diameter)
    require((bore["name"], bore["view"], bore.get("prefix"), bore.get("suffix"))
            == ("bore0_dia", "front", "Φ", f"H7(+{deviation:.3f}/0)"),
            f"Solid Edge section did not retain the native bore dimension and fit: {bore}")


def require_inventor_shaft_section(drawing, seat, diameter, deviation):
    bore = require_shaft_section_dimensions(drawing, seat, diameter)
    fit = bore.get("fit", {})
    require((bore["name"], bore["view"], bore.get("prefix"), bore.get("suffix")) == ("bore0_dia", "front", "Φ", "H7")
            and fit.get("code") == "H7" and fit.get("mode") == "deviations" and fit.get("decimals") == 3
            and math.isclose(fit.get("upper_mm", math.inf), deviation, abs_tol=1e-6)
            and math.isclose(fit.get("lower_mm", math.inf), 0, abs_tol=1e-6),
            f"Inventor shaft section lost its nominal bore dimension or native fit: {bore}")
    length = seat + 62
    walls = drawing["section"].get("walls", ())
    require(len(walls) == 2 and all(math.dist(row["axial_bounds_mm"], (0, length)) <= 0.02
                                    for row in walls)
            and math.dist(sorted(row["height_mm"] for row in walls), (-diameter / 2, diameter / 2)) <= 0.02,
            f"Inventor section lost full-length bore walls: {walls}")
    centers = drawing.get("centerlines", ())
    require(len(centers) == 1 and centers[0]["associative"] and centers[0]["view"] == "front"
            and math.dist(centers[0]["axial_bounds_mm"], (0, length)) <= 0.02,
            f"Inventor section lost the associative shaft centerline: {centers}")


async def exercise_solidedge_mcp_edit(call, files, output, report):
    evidence = report["native_edit"] = {"mode": "mcp_working_documents", "verified": False, "readback": {}}
    kinds = {"plate": "part", "part_drawing": "drawing", "assembly": "assembly", "assembly_drawing": "drawing",
             "shaft": "part", "shaft_drawing": "drawing"}

    async def read_fixture(stage, thickness, diameter, seat_length, bore, deviation, mounting_x):
        docs = evidence["readback"][stage] = {}
        for role, kind in kinds.items():
            docs[role] = await call("cad_open_existing", path=str(files[role]), native_readback=True)
            require_native(docs[role], files[role], kind)
        for drawing, master in (("part_drawing", "plate"), ("assembly_drawing", "assembly"), ("shaft_drawing", "shaft")):
            require_references(docs[drawing], {files[master]})
        require_references(docs["assembly"], {files["plate"], files["pad"]})
        require_bbox(docs["plate"], (80, 50, thickness))
        require_plate_holes(docs["plate"], thickness, diameter, centers=((mounting_x, 0), (25, 0)))
        require_bbox(docs["assembly"], (80, 50, thickness + 6))
        require_solidedge_placement(docs["assembly"], files, -6)
        require_solidedge_hole_label(docs["part_drawing"], diameter)
        require_solidedge_assembly_drawing(docs["assembly_drawing"], files["plate"], files["pad"],
                                           report["assembly_balloon_instances"])
        require_stepped_shaft(docs["shaft"], seat_length, bore)
        require_solidedge_shaft_section(docs["shaft_drawing"], seat_length, bore, deviation)
        return docs

    before = await read_fixture("before", 12, 7, 22, 10, 0.015, -25)
    inspection = await call("cad_inspect_existing", file=files["plate"].name)
    positions = [row["name"] for row in inspection["variables"] if row["name"].startswith("CADMCP_HoleX_Mount_")
                 and row.get("kind") == "signed" and math.isclose(row["value"], -25, abs_tol=0.02, rel_tol=0)]
    require(len(positions) == 1, "Solid Edge must expose one original left mounting hole X control")
    edits = [
        ("plate", {"CADMCP_Thickness": 16, "CADMCP_Dia_Mount": 8, positions[0]: -20},
         ("part_drawing", "assembly", "assembly_drawing")),
        ("shaft", {"CADMCP_ShaftL1": 25, "CADMCP_BoreD1": 12}, ("shaft_drawing",)),
    ]
    for role, changes, dependents in edits:
        result = await call("cad_edit_existing", file=files[role].name,
                            edits=[{"op": "set_variable", "name": name, "value": value} for name, value in changes.items()])
        require(result["applied"] and result["rules"]["passed"]
                and {files[key].name for key in dependents} <= {
                    row["file"] for row in result["refreshed"] if row["status"] == "ok" and not row.get("dangling")},
                f"Solid Edge did not save and refresh the original native documents after editing {role}: {result}")
    after = await read_fixture("after", 16, 8, 25, 12, 0.018, -20)
    for role, label, start, end, kind in (
        ("part_drawing", "plate_thickness", 12, 16, "linear"),
        ("part_drawing", "hole_diameter", 7, 8, "diameter"),
        ("part_drawing", "hole_position", 15, 20, "ordinate"),
        ("assembly_drawing", "assembly_height", 18, 22, "linear"),
        ("shaft_drawing", "shaft_length", 84, 87, "linear"),
        ("shaft_drawing", "shaft_bore", 10, 12, "diameter"),
    ):
        evidence[label] = verify_updated_dimension(before[role], after[role], start, end, kind)
    folder = output / "native-edit"
    folder.mkdir()
    evidence["deliverables"] = []
    for role, fmt, signature in (("part_drawing", "pdf", b"%PDF-"), ("assembly_drawing", "pdf", b"%PDF-"),
                                 ("shaft_drawing", "pdf", b"%PDF-"), ("shaft", "step", b"ISO-10303-21;"),
                                 ("assembly", "step", b"ISO-10303-21;")):
        source = files[role]
        digest = file_digest(source)
        exported = Path((await call("cad_export", name=source.stem, format=fmt))["file"])
        with exported.open("rb") as handle:
            require(handle.read(len(signature)) == signature, f"Invalid {fmt} artifact: {exported}")
        saved = folder / exported.name
        shutil.copy2(exported, saved)
        require(file_digest(saved) == file_digest(exported) and file_digest(source) == digest,
                f"Solid Edge export changed the native source or evidence copy: {source}")
        evidence["deliverables"].append({"file": str(saved.resolve()), "sha256": file_digest(saved),
                                         "source_file": str(source), "source_sha256": digest, "format": fmt})
    for artifact in report["native_files"]:
        require(file_digest(Path(artifact["path"])) == artifact["sha256"], f"Solid Edge edit changed {artifact['path']}")
    evidence["verified"] = True


def read_submission(path, output, report):
    data = path.read_bytes()
    archived = output / "submitted-spec.json"
    archived.write_bytes(data)
    report["specification"] = {"source": "submitted", "file": archived.name, "sha256": hashlib.sha256(data).hexdigest()}
    return CommercialSubmission.model_validate_json(data)


def read_authored_submission(directory, output, report):
    brief = (ROOT / "docs" / "COMMERCIAL_BRIEF.md").read_text(encoding="utf-8")
    submission, origin, files = verify_authoring_evidence(directory, brief)
    bundle = output / "authoring"
    bundle.mkdir()
    for name, data in files.items():
        (bundle / name).write_bytes(data)
    (bundle / "work-order.md").write_bytes(brief.encode("utf-8"))
    accepted = origin["attempts"][-1]
    report["specification"] = {"source": "model", "file": "authoring/submission.json", "sha256": origin["submission"]["sha256"],
                               "authoring": {"cad": origin["cad"], "requested_model": origin["requested_model"],
                                             "reported_model": accepted.get("model"), "accepted_attempt": accepted["number"],
                                             "prompt_sha256": origin["prompt"]["sha256"], "file": "authoring/authoring.json",
                                             "work_order": {"file": "authoring/work-order.md", "sha256": origin["brief_sha256"]},
                                             "sha256": hashlib.sha256(files["authoring.json"]).hexdigest()}}
    return submission


async def verify_submitted_build(call, work, output, built, requested, *, force_full_length=False):
    name = requested.name or f"{requested.model}_DRW"
    require(built["name"] == name and built["kind"] == requested.kind, f"CAD built a different document for {name}")
    current = await call("cad_get_model", name=name)
    path = Path(current["file"]).resolve()
    require(current["name"] == name and current["kind"] == requested.kind
            and path == Path(built["file"]).resolve() and path.is_relative_to(work) and path.is_file(),
            f"Registered CAD document differs from the build for {name}")
    expected = requested.model_copy(update={"broken_view": False}) if force_full_length else requested
    saved = work / f"{name}.spec.json"
    require(saved.resolve() == saved and saved.is_file(), f"CAD did not save the initial specification for {name}")
    data = saved.read_bytes()
    kind = type(expected)
    require(kind.model_validate(current["spec"]) == expected == kind.model_validate_json(data),
            f"Registered or saved CAD specification differs from the submitted specification for {name}")
    archived = output / "submitted-builds" / saved.name
    archived.parent.mkdir(exist_ok=True)
    with archived.open("xb") as artifact:
        artifact.write(data)
    relative = path.relative_to(work)
    native = output / "submitted-builds" / "native" / relative
    native.parent.mkdir(parents=True, exist_ok=True)
    native_digest = file_digest(path)
    with path.open("rb") as source, native.open("xb") as copy:
        shutil.copyfileobj(source, copy)
    require(file_digest(native) == file_digest(path) == native_digest, f"Initial native build changed while copying {name}")
    return {"kind": requested.kind, "submitted_sha256": hashlib.sha256(requested.model_dump_json().encode("utf-8")).hexdigest(),
            "saved_specification": {"file": archived.relative_to(output).as_posix(), "sha256": hashlib.sha256(data).hexdigest()},
            "native_file": {"file": relative.as_posix(), "sha256": native_digest},
            "native_artifact": {"file": native.relative_to(output).as_posix(), "sha256": native_digest},
            **({"normalized_fields": {"broken_view": False}} if expected != requested else {})}


async def workflow(client, selected, output, report, submission=None, *, verify_step_exports=False):
    call = partial(mcp_call, client, report)

    listed = await call("cad_list_targets")
    target = next((value for value in listed["targets"] if value["id"] == selected), None)
    require(target is not None, f"Unavailable target {selected}: {listed['unavailable'].get(selected, 'not configured')}")
    require(NATIVE_ADAPTERS.get(target["cad"]) == target["adapter"], "Select a native SolidWorks, Creo, Inventor, Siemens NX or Solid Edge worker")
    caps = (await call("cad_get_capabilities", target=selected))["capabilities"]
    require(all(caps.get(name) in {"partial", "full"} for name in REQUIRED_CAPABILITIES),
            "Required native CAD capabilities are missing")
    require(caps.get("revise_plate_holes") in {"partial", "full"},
            "The commercial fixture requires native plate hole revision. Use holes_via: cut on SolidWorks.")
    report["target"] = target
    cad = target["cad"]
    native_release_checks = cad in {"solidworks", "creo"}
    prefix = "acp" + uuid4().hex[:8]
    pad_count = WORK_ORDER_PAD_COUNTS[cad]
    report.setdefault("specification", {"source": "submitted" if submission is not None else "fixture"})
    if submission is not None:
        if origin := report["specification"].get("authoring"):
            require(origin["cad"] == cad, f"Authoring evidence targets {origin['cad']}, selected CAD is {cad}")
        submission.check_work_order(pad_count, cad=cad)
        submitted_builds = report["submitted_builds"] = {}
        data = submission.model_dump(mode="json", exclude_unset=True)
        plate, pad, asm, shaft = (data[role] for role in ("plate", "pad", "assembly", "shaft"))
        drawing_specs = {drawing["model"]: drawing for drawing in data["drawings"].values()}
    else:
        plate, pad, asm = fixture(prefix, pad_count=pad_count, precision=native_release_checks, surface_finish=native_release_checks)
        shaft = hollow_shaft_fixture(prefix)
        drawing_specs = {spec["name"]: {"model": spec["name"], "title_block": {"designer": "CADMCP"}}
                         for spec in (plate, pad, asm, shaft)}
        if cad in {"solidworks", "creo"}:
            drawing_specs[shaft["name"]]["broken_view"] = False
        if cad == "solidedge":
            drawing_specs[asm["name"]]["sections"] = [{"kind": "full", "view": "front", "at": [3], "label": "B"}]
    if native_release_checks:
        require(caps.get("bom.native") in {"partial", "full"}, "The fixture requires native assembly BOM readback")
    expected_tolerances = planned_plate_tolerances(plate) if native_release_checks else []
    verify_precision = native_release_checks and bool(expected_tolerances or plate.get("datums") or plate.get("roughness"))
    if expected_tolerances:
        tolerance_evidence = report["plate_tolerances"] = {"expected": expected_tolerances}
    shaft_sections = {"solidworks": require_solidworks_shaft_section, "creo": require_creo_shaft_section,
                      "inventor": require_inventor_shaft_section, "nx": require_nx_shaft_section,
                      "solidedge": require_solidedge_shaft_section}
    check_shaft = {"nx": require_nx_hollow_shaft, "creo": require_creo_hollow_shaft}.get(cad, require_stepped_shaft)
    jobs = [("cad_build_part", plate), ("cad_build_part", pad), ("cad_build_assembly", asm)]
    require(caps.get("build_part.shaft") in {"partial", "full"}, f"{cad} worker lacks native shaft modeling")
    jobs.append(("cad_build_part", shaft))
    begin = await call("cad_change_begin", project=prefix, target=selected)
    work = (Path(begin["workspace"]) / "work").resolve()
    report["workspace"] = begin["workspace"]
    output_names, drawing_names, initial_files = [], {}, {}
    for tool, spec in jobs:
        built = await call(tool, spec=spec)
        require(built["regen"]["status"] != "errors" and built["rules"]["passed"], f"{spec['name']} failed design checks")
        if submission is not None:
            kind = PartSpec if tool == "cad_build_part" else AssemblySpec
            submitted_builds[built["name"]] = await verify_submitted_build(call, work, output, built, kind.model_validate(spec))
        initial_files[spec["name"]] = Path(built["file"]).resolve()
        if spec is plate:
            initial = await call("cad_open_existing", path=built["file"], native_readback=True)
            require_native(initial, Path(built["file"]), "part")
            require_bbox(initial, (80, 50, 8))
            if cad in {"solidworks", "creo", "nx", "solidedge"}:
                require_plate_holes(initial, 8, 7)
            else:
                require_through_hole_volume(initial, 8)
        elif spec is shaft:
            initial = await call("cad_open_existing", path=built["file"], native_readback=True)
            require_native(initial, Path(built["file"]), "part")
            check_shaft(initial, 20, 10)
        output_names.append(built["name"])
        drawing = await call("cad_build_drawing", spec=drawing_specs[spec["name"]])
        require(drawing["regen"]["status"] != "errors" and drawing["rules"]["passed"], f"{drawing['name']} failed drawing checks")
        if submission is not None:
            requested = DrawingSpec.model_validate(drawing_specs[spec["name"]])
            force_full_length = tool == "cad_build_part" and cad in FULL_LENGTH_PART_DRAWINGS
            # The MCP stamps newly built drawings. Keep the submitted file intact
            # and compare the registry and the saved file to the same exact stamp.
            stamped = requested.for_ai()
            proof = await verify_submitted_build(call, work, output, drawing, stamped,
                                                 force_full_length=force_full_length)
            if stamped.title_block != requested.title_block:
                proof.setdefault("normalized_fields", {})["title_block"] = stamped.title_block
            submitted_builds[drawing["name"]] = proof
        drawing_names[spec["name"]] = drawing["name"]
        if spec is shaft:
            initial_section = await call("cad_open_existing", path=drawing["file"], native_readback=True)
            require_native(initial_section, Path(drawing["file"]), "drawing")
            require_references(initial_section, {Path(built["file"]).resolve()})
            shaft_sections[cad](initial_section, 20, 10, 0.015)
        output_names.append(drawing["name"])

    preserve = native_release_checks
    resize_options = {"preserve_native": True} if preserve else {}
    resize_drawings = [drawing_names[plate["name"]], drawing_names[asm["name"]]]
    before_resize = {}
    if preserve:
        resize_evidence = report["native_plate_thickness_revision"] = {"verified": False, "pdfs": {}}
        folder = output / "plate-thickness"
        for name in resize_drawings:
            registered = await call("cad_get_model", name=name)
            extent, = [dim for dim in registered["dimensions"] if dim["ref"] == "overall_z"]
            native = Path(registered["file"])
            digest = file_digest(native)
            original = await call("cad_open_existing", path=str(native), native_readback=True)
            if name == resize_drawings[0] and expected_tolerances:
                tolerance_evidence["before_thickness"] = require_native_plate_tolerances(original, expected_tolerances)
                require(tolerance_evidence["before_thickness"]["sha256"] == digest,
                        "The baseline tolerance readback did not use the original drawing bytes")
            exported = await call("cad_export", name=name, format="pdf")
            baseline_pdf = copy_thickness_pdf(Path(exported["file"]), folder / "before" / f"{name}.pdf", native, digest)
            resize_evidence["pdfs"][name] = {"before": baseline_pdf}
            before_resize[name] = extent, original, digest
        original_assembly, original_plate, pad_file = (initial_files[spec["name"]] for spec in (asm, plate, pad))
        original_digests = {path: file_digest(path) for path in (original_assembly, original_plate, pad_file)}
        preview = await call("cad_set_parameters", name=plate["name"], updates={"Thickness": 12}, dry_run=True, **resize_options)
        dimensions = preview["native_dimension_updates"]
        require(preview["applied"] is False and preview["check_level"] == "native_baseline"
                and set(preview["planned_dependents"]) == {asm["name"], *resize_drawings} and dimensions.keys() == set(resize_drawings),
                "Plate thickness preflight did not cover the native assembly and drawings")
        for name in resize_drawings:
            expected = float(before_resize[name][0]["text"])
            require(len(dimensions[name]) == 1 and math.isclose(dimensions[name][0]["old_mm"], expected, abs_tol=.02)
                    and math.isclose(dimensions[name][0]["new_mm"], expected + 4, abs_tol=.02),
                    f"Wrong previewed associative extent for {name}")
        require_clear_assembly_measurement(preview["current_assembly_interference"][asm["name"]], original_assembly,
                                           {original_plate, pad_file}, digests=original_digests)
        require(all(file_digest(path) == digest for path, digest in original_digests.items())
                and all(file_digest(Path(native["file"])) == digest for _, native, digest in before_resize.values()),
                "Plate thickness preflight changed a saved native file")
        resize_evidence["preflight"] = preview
    resized = await call("cad_set_parameters", name=plate["name"], updates={"Thickness": 12}, **resize_options)
    names = set(resized.get("rebuilt_dependents", ()))
    require({drawing_names[plate["name"]], asm["name"], drawing_names[asm["name"]]} <= names,
            "Part change did not rebuild its assembly and drawings")
    if preserve:
        pdfs = require_working_drawing_pdfs(resized, resize_drawings, work)
        verification = resized.get("drawing_verification", {})
        assemblies = resized.get("assembly_verification", {})
        require(resized.get("preserved_native") is True and resized.get("applied") is True
                and verification.keys() == set(resize_drawings), "Plate thickness revision must verify the original native drawings")
        require(assemblies.keys() == {asm["name"]}, f"Missing plate thickness assembly measurement: {assemblies}")
        revised_assembly = Path((await call("cad_get_model", name=asm["name"]))["file"]).resolve()
        assembly_proof = assemblies[asm["name"]]
        require_clear_assembly_measurement(assembly_proof["before"], original_assembly, {original_plate, pad_file}, digests=original_digests)
        require_clear_assembly_measurement(assembly_proof["after"], revised_assembly, {Path(resized["file"]).resolve(), pad_file})
        resize_evidence.update(resized)
        for name in resize_drawings:
            registered = await call("cad_get_model", name=name)
            updated = await call("cad_open_existing", path=registered["file"], native_readback=True)
            extent, original, digest = before_resize[name]
            captured = verification[name]
            if name == resize_drawings[0] and expected_tolerances:
                require(captured.get("tolerance_frames_verified_after_save") == len(expected_tolerances),
                        "The thickness edit did not verify all native tolerance frames after save")
                tolerance_evidence["after_thickness"] = require_native_plate_tolerances(
                    updated, expected_tolerances, baseline=tolerance_evidence["before_thickness"])
                require(tolerance_evidence["after_thickness"]["sha256"] == captured["after"]["sha256"],
                        "The revised tolerance readback did not use the verified drawing bytes")
            require(captured["before"]["sha256"] == digest, f"Original drawing changed before plate thickness revision: {name}")
            value = float(extent["text"])
            view = verify_plate_thickness_drawing(captured, original, updated, extent["view"], value, value + 4)
            artifacts = resize_evidence["pdfs"][name]
            artifacts["after"] = copy_thickness_pdf(Path(pdfs[name]), folder / "after" / f"{name}.pdf",
                                                     Path(registered["file"]), captured["after"]["sha256"],
                                                     pdf_sha256=captured["pdf_sha256"])
            inspect_thickness_pdfs(artifacts, captured, view, output)
        resize_evidence["verified"] = True
    assembly_drawing = drawing_names[asm["name"]]
    if native_release_checks:
        shaft_drawing = drawing_names[shaft["name"]]
        expected_drawings = {shaft_drawing, assembly_drawing}
        work_before = {path.relative_to(work).as_posix(): file_digest(path) for path in sorted(work.rglob("*")) if path.is_file()}
        copy_project_parameter_files(work, output, "before", work_before)
        rejected = await call("cad_set_project_parameters", updates={shaft["name"]: {"SeatLength": 22}, asm["name"]: {"Seat": -4}},
                              require_clear_assemblies=True, expected_error="CHECKS_NOT_PASSED")
        require("has native interference" in rejected["error"]["message"],
                f"The deliberately intersecting placement did not reach native interference validation: {rejected}")
        restored = {path.relative_to(work).as_posix(): file_digest(path) for path in sorted(work.rglob("*")) if path.is_file()}
        require(restored == work_before, "The interference rejection did not restore the working native files, specs and PDFs")
        copy_project_parameter_files(work, output, "restored", restored)
        for name, parameter, value in ((shaft["name"], "SeatLength", 20), (asm["name"], "Seat", -8)):
            working = await call("cad_get_model", name=name)
            require(working["spec"]["parameters"][parameter] == value, f"The interference rejection did not restore {name}.{parameter}")
        report["project_interference_rollback"] = {"rejected": rejected["error"], "before_work_sha256": work_before,
                                                   "restored_work_sha256": restored}
        updates = {shaft["name"]: {"SeatLength": 22}, asm["name"]: {"Seat": -6}}
        preview = await call("cad_set_project_parameters", updates=updates, dry_run=True, require_clear_assemblies=True,
                             verify_drawing_pdfs=True, verify_drawing_dimensions=True)
        plans = preview["planned_models"]
        shaft_dimensions = plans[shaft_drawing]["plan"]["dimensions"]
        assembly_dimensions = plans[assembly_drawing]["plan"]["dimensions"]
        require(preview["applied"] is False and preview["check_level"] == "specification"
                and set(preview["planned_dependents"]) == expected_drawings
                and set(preview["planned_pdf_checks"]) == expected_drawings
                and set(preview["planned_dimension_checks"]) == expected_drawings
                and preview["planned_interference_checks"] == [asm["name"]]
                and [row["value"] for row in shaft_dimensions if row["ref"] == "step0_len"] == [22]
                and [row["value"] for row in assembly_dimensions if row["ref"] == "overall_z"] == [18],
                "Project preflight did not predict the 22 mm shaft seat and 18 mm assembly height")
        report["project_parameter_preflight"] = preview
        changed = await call("cad_set_project_parameters", updates=updates, require_clear_assemblies=True,
                             verify_drawing_pdfs=True, verify_drawing_dimensions=True)
        require(changed.get("applied") is True and type(changed.get("rollback_to")) is int
                and changed["rebuilt_order"] == preview["planned_order"]
                and len(changed["rebuilt_dependents"]) == 2 and set(changed["rebuilt_dependents"]) == expected_drawings,
                "Project parameter change did not complete one protected rebuild of both drawings")
        interference, bom = await measure_working_fixture_bom(call, asm["name"], assembly_drawing)
        proof = changed["assembly_verification"][asm["name"]]
        require(proof["method"] == "exact" and proof["count"] == 0
                and proof["native_sha256"] == interference["native_sha256"],
                "The transaction and independent native readback must verify the same collision-free assembly and components")
        pdfs = require_working_drawing_pdfs(changed, expected_drawings, work)
        report["project_drawing_pdfs"] = {name: {"file": path, **changed["drawing_pdf_inspection"][name]} for name, path in pdfs.items()}
        dimensions = changed["drawing_dimension_verifications"]
        require(dimensions.keys() == expected_drawings, "The parameter transaction did not verify every affected drawing")
        reviews = {}
        for name, reference, value in ((shaft_drawing, "step0_len", 22), (assembly_drawing, "overall_z", 18)):
            review = await call("cad_verify_drawing", name=name)
            lengths = [row for row in review["dimensions"] if row["ref"] == reference]
            require(matches_project_drawing_review(cad, dimensions[name], review)
                    and len(lengths) == 1 and math.isclose(lengths[0]["measured_mm"], value, rel_tol=0, abs_tol=.02)
                    and all(row["native_binding"] for row in review["dimensions"])
                    and review["native_sha256"] == changed["drawing_pdf_inspection"][name]["native_sha256"],
                    f"Native drawing review did not verify the expected {reference} and PDF inputs for {name}")
            reviews[name] = review
        report["project_drawing_native_checks"] = reviews
        report["project_drawing_dimension_verifications"] = dimensions
        report["project_interference_verification"] = proof
        copy_verified_project_parameter_files(work, output, report)
    else:
        changed = await call("cad_set_parameters", name=shaft["name"], updates={"SeatLength": 22})
        require(drawing_names[shaft["name"]] in changed["rebuilt_dependents"], f"{cad} shaft change did not rebuild its drawing")
        if cad in {"inventor", "nx", "solidedge"}:
            await call("cad_set_parameters", name=asm["name"], updates={"Seat": -4})
            overlap = await call("cad_check_interference", name=asm["name"])
            hits = overlap["interferences"]
            if cad == "inventor":
                require(overlap["method"] == "exact" and len(hits) == 1 and hits[0]["components"] == ["base", "pad"]
                        and math.isclose(hits[0]["volume_mm3"], 720, abs_tol=0.1),
                        f"Inventor did not detect the expected 720 mm³ overlap: {overlap}")
            else:
                require(overlap["method"] == "exact" and len(hits) == 2
                        and {frozenset(hit["components"]) for hit in hits}
                        == {frozenset(("base", "pad#1")), frozenset(("base", "pad#2"))},
                        f"{cad} did not detect both plate-pad intersections: {overlap}")
        await call("cad_set_parameters", name=asm["name"], updates={"Seat": -6})
        interference = await call("cad_check_interference", name=asm["name"])
        bom = await call("cad_export_bom", name=asm["name"], format="csv")
    require(interference["method"] == "exact" and interference["count"] == 0,
            f"The stacked fixture requires an exact interference result of zero: {interference}")
    if cad == "solidedge":
        require(all(result["checked_instances"] == 3 and not result["placeholder_instances"]
                    for result in (overlap, interference)), "Solid Edge must test all three native occurrence solids")
    require(bom["rules"]["passed"] and {row["part_no"]: row["total_qty"] for row in bom["bom"]} == {"ACP-01": 1, "ACP-02": pad_count},
            f"The fixture BOM must contain one base plate and {pad_count} pad(s)")
    gates = (await call("cad_validate"))["gates"]
    require(all(gates.values()), f"Release gates failed: {gates}")
    step_models = [asm["name"], shaft["name"]] if verify_step_exports and native_release_checks else []
    committed = await call("cad_change_commit", revision="A", by="CADMCP", verify_drawing_views=native_release_checks,
                           verify_drawing_freshness=native_release_checks, verify_assembly_bom=native_release_checks,
                           verify_native_layout=native_release_checks,
                           verify_drawing_dimensions=native_release_checks,
                           verify_drawing_tolerances=verify_precision,
                           **({"step_models": step_models} if step_models else {}))
    release = Path(committed["release"]).resolve()
    report["release"] = str(release)
    report["revision_entry"] = committed["revision_entry"]
    manifest = json.loads((release / "change_report.json").read_text(encoding="utf-8"))
    release_references = manifest["release_references"]
    report["release_references"] = release_references
    if verify_precision:
        relative = committed["published_files"][drawing_names[plate["name"]]]
        require(relative in committed.get("verified_tolerance_drawings", ())
                and "drawing_tolerance_verification" in release_references[relative],
                "Release A did not pass in-transaction native tolerance verification")
        require_archived_tolerance_attachments(release_references[relative])
    published_steps = verify_published_steps(committed, manifest, step_models) if step_models else {}
    if published_steps:
        report["published_step_exports"] = published_steps
    if submission is not None:
        baseline = {name: {"kind": row["kind"], **row["saved_specification"]} for name, row in submitted_builds.items()}
        expected = load_specification_evidence(output, baseline)
        for name, parameter, value in ((plate["name"], "Thickness", 12), (shaft["name"], "SeatLength", 22), (asm["name"], "Seat", -6)):
            spec = expected[name]
            expected[name] = spec.model_copy(update={"parameters": {**spec.parameters, parameter: value}})
        report["released_specifications"] = verify_published_specifications(
            release, manifest, output, baseline, expected, [committed["revision_entry"]])
    if native_release_checks:
        require(committed.get("specs_reusable") is True and committed.get("native_only_models") == [],
                "Release A must support revision from its registered specifications")
        report["verified_native_drawing_layouts"] = committed["verified_native_drawing_layouts"]
        report["verified_drawing_dimensions"] = committed["verified_drawing_dimensions"]
        report["published_drawing_pdfs"] = verify_published_drawing_pdfs(
            committed, manifest, drawing_names.values(), require_views=True, require_regeneration=True, require_native_layout=True,
            require_dimensions=True)
        report["published_assembly_bom"] = verify_published_assembly_bom(
            committed, manifest, output, asm["name"], assembly_drawing,
            {"ACP-01": (plate["name"], 1), "ACP-02": (pad["name"], pad_count)}, bom)

    published_paths, work_paths = {}, {}
    edited_drawings = {drawing_names[spec["name"]] for spec in (plate, asm, shaft)}
    for name in output_names:
        model = await call("cad_get_model", name=name)
        path = Path(model["file"])
        rel = Path(committed.get("published_files", {}).get(name, path.relative_to(work).as_posix()))
        published = release / rel
        digest = require_published_file(path, published, release_references.get(rel.as_posix(), {}))
        published_paths[name] = published.resolve()
        work_paths[name] = path.resolve()
        evidence = {"name": name, "kind": model["kind"], "path": str(published), "sha256": digest}
        if model["kind"] == "drawing":
            evidence["sheet_size_mm"] = model["plan"]["sheet_size"]
            evidence["layout"] = model["plan"]["layout"]
            evidence["planned_views"] = [{key: view[key] for key in ("type", "label", "origin_on_sheet", "size_mm", "scale")}
                                         for view in model["plan"]["views"]]
            evidence["edited"] = name in edited_drawings
        if name == drawing_names[asm["name"]]:
            report["assembly_balloon_instances"] = {b["part_no"]: b["instance"] for b in model["plan"]["balloons"]}
        report["native_files"].append(evidence)

    expected = {asm["name"]: [plate["name"], pad["name"]]}
    expected.update({drawing: [model] for model, drawing in drawing_names.items()})
    for name, dependencies in expected.items():
        owner = published_paths[name].relative_to(release).as_posix()
        actual = set(release_references.get(owner, {}).get("internal", ()))
        require(actual == {published_paths[dep].relative_to(release).as_posix() for dep in dependencies},
                f"Wrong release references for {owner}: {actual}")

    for path in bom["files"]:
        source = Path(path)
        shutil.copy2(source, output / source.name)
    report["bom"] = bom

    edit_roles = {"plate": plate["name"], "pad": pad["name"], "assembly": asm["name"],
                  "part_drawing": drawing_names[plate["name"]], "assembly_drawing": drawing_names[asm["name"]]}
    edit_roles.update(shaft=shaft["name"], shaft_drawing=drawing_names[shaft["name"]])
    if cad == "solidedge":
        await exercise_solidedge_mcp_edit(call, {role: work_paths[name] for role, name in edit_roles.items()}, output, report)

    # Release working documents before asking CAD to load the published files.
    await call("cad_change_begin", project=prefix + "_readback", target=selected)
    if native_release_checks:
        report["mcp_delivery"] = await exercise_mcp_delivery(call, output, release, manifest)
    formats = [(spec["name"], "step") for spec in (asm, shaft)]
    formats.extend((name, "pdf") for name in drawing_names.values())
    native_digests = {Path(item["path"]): item["sha256"] for item in report["native_files"]}
    report["deliverables"] = []
    for name, fmt in formats:
        published = published_paths[name]
        companion = report.get("published_drawing_pdfs", {}).get(name)
        if fmt == "step" and name in published_steps:
            artifact = copy_verified_step(published_steps[name], output)
        else:
            artifact = await collect_release_export(call, published, native_digests[published], "A", fmt, output, companion=companion)
        report["deliverables"].append(artifact)

    # Verify the drawing first so opening the expected model cannot mask reference resolution.
    report["native_readback"] = {}
    drawings = [
        (asm, (*ASSEMBLY_PLANAR_DIMENSIONS, ("linear", 18))),
        (plate, (("linear", 80), ("linear", 50), ("linear", 12), ("ordinate", 15), ("ordinate", 65), ("ordinate", 25))),
        (pad, (("linear", 20), ("linear", 18), ("linear", 6))),
    ]
    drawings.append((shaft, ()))
    for spec, expected_dimensions in drawings:
        name = drawing_names[spec["name"]]
        published = published_paths[name]
        drawing = await call("cad_open_existing", path=str(published), native_readback=True)
        report["native_readback"][name] = drawing
        require_native(drawing, published, "drawing")
        require_references(drawing, {published_paths[spec["name"]]})
        if cad in {"solidworks", "creo"}:
            require_drawing_revisions(drawing, [committed["revision_entry"]])
        if spec is shaft:
            shaft_sections[cad](drawing, 22, 10, 0.015)
        else:
            require(drawing.get("view_count", 0) >= 2, f"Too few native model views in {published}")
            require_dimensions(drawing, expected_dimensions)
        if spec is plate:
            if expected_tolerances:
                tolerance_evidence["release_a"] = require_native_plate_tolerances(
                    drawing, expected_tolerances, baseline=tolerance_evidence["after_thickness"])
                require(tolerance_evidence["release_a"]["sha256"] == native_digests[published],
                        "Release A tolerance readback does not match the archived native drawing")
            if cad == "solidworks":
                require_solidworks_hole_diameter(drawing, 7)
            elif cad == "inventor":
                drawing_dimension(drawing, 7, "diameter")
            elif cad == "nx":
                require_nx_hole_label(drawing, 7)
            elif cad == "solidedge":
                require_solidedge_hole_label(drawing, 7)
            else:
                require_creo_hole_note(drawing, 7)
        elif spec is asm:
            if cad == "inventor":
                require_inventor_bom(drawing)
            elif cad == "creo":
                require_creo_bom(drawing, report["assembly_balloon_instances"])
            elif cad == "nx":
                require_nx_bom(drawing, report["assembly_balloon_instances"])
            elif cad == "solidedge":
                require_solidedge_assembly_drawing(drawing, published_paths[plate["name"]], published_paths[pad["name"]],
                                                   report["assembly_balloon_instances"])
        if cad in {"nx", "solidedge"}:
            require(drawing["dangling"] == 0 and drawing["revision_rows"] == 1 and "版本 A" in drawing["notes"],
                    f"{cad} archived drawing is missing valid annotations or the A revision record: {published}")
            entry = committed["revision_entry"]
            record = release_references[published.relative_to(release).as_posix()]
            require(drawing["revision"] == entry["rev"] and drawing["revision_table"] == [
                [label for label, _ in REV_COLUMNS], [entry[key] for key in ("rev", "description", "date", "by")]]
                and drawing["revision_table_editable"] and record.get("revision_stamped") == entry["rev"],
                f"{cad} did not archive the expected title and native revision table: {published}")
        if cad == "inventor" and spec is shaft:
            require(drawing["revision_rows"] == 1 and any("版本 A" in note for note in drawing["note_texts"]),
                    f"Inventor archived shaft drawing lacks its revision record: {published}")
    models = [(asm, "assembly", (80, 50, 18)), (plate, "part", (80, 50, 12)), (pad, "part", (20, 18, 6)),
              (shaft, "part", (36, 36, 84))]
    for spec, kind, expected in models:
        name = spec["name"]
        published = published_paths[name]
        model = await call("cad_open_existing", path=str(published), native_readback=True)
        report["native_readback"][name] = model
        require_native(model, published, kind)
        if spec is shaft:
            check_shaft(model, 22, 10)
        else:
            require_bbox(model, expected)
        if kind == "assembly":
            require_references(model, {published_paths[plate["name"]], published_paths[pad["name"]]})
            if cad == "inventor":
                require_inventor_placement(model, {"plate": published_paths[plate["name"]], "pad": published_paths[pad["name"]]}, -6)
            elif cad == "nx":
                require_nx_placement(model, {"plate": published_paths[plate["name"]], "pad": published_paths[pad["name"]]}, -6)
            elif cad == "solidedge":
                require_solidedge_placement(model, {"plate": published_paths[plate["name"]], "pad": published_paths[pad["name"]]}, -6)
        else:
            require("base" in {feature.casefold() for feature in model.get("feature_names", ())},
                    f"Missing native base feature in {published}")
            if spec is plate:
                if cad in {"solidworks", "creo", "nx", "solidedge"}:
                    require_plate_holes(model, 12, 7)
                elif cad == "inventor":
                    require_plate_holes(model, 12, 7, field="through_holes")
                else:
                    require_through_hole_volume(model, 12)
    for artifact in report["native_files"]:
        require(file_digest(Path(artifact["path"])) == artifact["sha256"], f"Readback modified {artifact['path']}")

    copy_released_package(output, report)
    report["visual_review"] = ["其余零件特征与装配约束的原生编辑性", "投影、尺寸和孔标注的附着位置、明细表和打印质量"]
    report["visual_review"].append("空心轴 A 版和改版 PDF 的实体剖面线、孔腔留白、内孔标注及公差排版")
    if expected_tolerances:
        report["visual_review"].append("安装板 A、B 版 PDF 的形位公差符号、框格字形与引线排布")
    if cad == "solidedge":
        report["visual_review"].append("装配 A 版和改版 PDF 的 B-B 剖切方向、剖面线区分和气泡引线附着")
    return {role: published_paths[name] for role, name in edit_roles.items()}


async def mcp_call(client, report, tool, *, expected_error=None, **args):
    response = await client.call_tool(tool, args)
    body = response.structured_content or _text_body(response)
    report["steps"].append({"tool": tool, "args": args, "result": body if body is not None else str(response.content)})
    if checkpoint := report.get("_progress_path"):
        path = Path(checkpoint)
        temporary = path.with_suffix(".tmp")
        progress = {"status": "running", "mcp_calls": len(report["steps"]), "last_tool": tool,
                    "last_ok": body.get("ok") if isinstance(body, dict) else False,
                    "time": datetime.now(timezone.utc).isoformat()}
        temporary.write_text(json.dumps(progress, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
    if expected_error is not None:
        require(not response.is_error and isinstance(body, dict) and body.get("ok") is False
                and body.get("error", {}).get("code") == expected_error, f"{tool} did not return {expected_error}: {body}")
        return body
    require(not response.is_error and isinstance(body, dict) and body.get("ok"), f"{tool} failed: {body}")
    return body


async def collect_release_export(call, published, digest, revision, fmt, output, *, companion=None):
    exported = await call("cad_export_release", path=str(published), format=fmt)
    source = Path(exported["file"])
    require(Path(exported["source_file"]) == published and exported["source_sha256"] == digest
            and exported["revision"] == revision, f"Unexpected native source for {source}")
    if companion is not None:
        comparison = exported.get("pdf_comparison", {})
        page_count = comparison.get("page_count", 0)
        require(comparison.get("rendered_pages_match") is True and comparison.get("archived_pdf_sha256") == companion["sha256"]
                and type(page_count) is int and page_count > 0 and page_count == exported.get("pdf_inspection", {}).get("page_count"),
                f"Re-exported PDF has no matching archive comparison for {published}")
        if "drawing_regeneration_verification" in companion:
            require(exported.get("drawing_regeneration_verification") == companion["drawing_regeneration_verification"],
                    f"Re-exported PDF has no matching drawing regeneration evidence for {published}")
    signature = {"step": b"ISO-10303-21;", "pdf": b"%PDF-"}[fmt]
    with source.open("rb") as stream:
        require(stream.read(len(signature)) == signature, f"Invalid {fmt} artifact: {source}")
    copied = output / source.name
    shutil.copy2(source, copied)
    require(file_digest(copied) == exported["sha256"], f"Exported artifact digest differs for {copied}")
    return {**exported, "file": str(copied.resolve())}


def verify_published_drawing_pdfs(commit, manifest, drawing_names, *, require_views=False, require_regeneration=False,
                                  require_native_layout=False, require_dimensions=False):
    root = Path(commit["release"]).resolve()
    expected = set(drawing_names)
    references = manifest["release_references"]
    published = commit.get("published_pdfs", {})
    require(published.keys() == expected, f"Release has the wrong companion PDF set: {sorted(published)}")
    verified_views = commit.get("verified_drawing_views", {})
    if require_views:
        require(verified_views.keys() == expected, "Release did not verify planned views for all companion PDFs")
    if require_native_layout:
        layouts = sorted(commit["published_files"][name] for name in expected)
        require(layouts and commit.get("verified_native_drawing_layouts") == manifest.get("verified_native_drawing_layouts") == layouts,
                "Release did not verify native view outlines for all companion PDFs")
    if require_dimensions:
        dimensions = sorted(commit["published_files"][name] for name in expected)
        require(dimensions and commit.get("verified_drawing_dimensions") == dimensions
                and set(verify_drawing_dimension_evidence(manifest, require_working=True)) == set(dimensions),
                "Release did not verify working and archived dimension bindings for all companion PDFs")
    regeneration = {}
    if require_regeneration:
        drawings = sorted(commit["published_files"][name] for name in expected)
        require(drawings and commit.get("regenerated_drawings") == manifest.get("regenerated_drawings") == drawings,
                "Release did not verify native regeneration for all companion PDFs")
        try:
            regeneration = verify_drawing_regeneration(manifest)
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise RuntimeError(f"Invalid release drawing regeneration evidence: {exc}") from exc
        _revision_hashes(root, manifest)
    evidence = {}
    for name, relative in published.items():
        native = commit["published_files"][name]
        source = (root / native).resolve()
        pdf = (root / relative).resolve()
        record = references[native].get("drawing_pdf")
        require(pdf.is_relative_to(root) and pdf.parent == source.parent and pdf.name == f"{name}.pdf"
                and has_pdf_signature(pdf) and record == {"file": relative, "sha256": file_digest(pdf)},
                f"Invalid companion PDF for the released drawing {source}")
        comparison = references[native].get("archived_pdf_verification", {})
        inspection = references[native].get("drawing_pdf_inspection", {})
        require(comparison.get("rendered_pages_match") is True and comparison.get("archived_pdf_sha256") == record["sha256"]
                and comparison.get("native_drawing_sha256") == file_digest(source)
                and type(comparison.get("page_count")) is int and comparison["page_count"] > 0
                and comparison["page_count"] == inspection.get("page_count"),
                f"Release has no matching comparison from the final native drawing {source}")
        evidence[name] = {"file": str(pdf), "sha256": record["sha256"], "source_file": str(source),
                          "archived_pdf_verification": comparison}
        if require_views:
            views = inspection.get("printed_views", [])
            plan = inspection.get("planned_views", [])
            require(views and len(views) == len(plan) and [view["view"] for view in views] == verified_views[name],
                    f"Release has incomplete printed view evidence for {source}")
            evidence[name]["printed_views"] = views
        if require_regeneration:
            evidence[name]["drawing_regeneration_verification"] = regeneration[native]
        if require_native_layout:
            evidence[name]["native_drawing_layout"] = references[native]["native_drawing_layout"]
    return evidence


def verify_published_steps(commit, manifest, model_names):
    root = Path(commit["release"]).resolve()
    published = manifest["published_files"]
    owners = {name: published[name] for name in model_names}
    step_files = commit.get("published_steps", {})
    proofs = manifest.get("verified_step_exports", {})
    require(step_files.keys() == proofs.keys() == set(owners.values())
            and all(commit["published_files"].get(name) == owner for name, owner in owners.items()),
            "Release did not verify the requested STEP exports")
    references = {name: row["internal"] for name, row in manifest["release_references"].items()}
    evidence = {}
    for name, owner in owners.items():
        proof = proofs[owner]
        step = proof["step"]
        scope = _reachable_documents(owner, references)
        models = {model for model, relative in published.items() if relative in scope}
        native = {relative: manifest["native_sha256"][relative] for relative in scope}
        specs = {f"{model}.spec.json": manifest["spec_sha256"][f"{model}.spec.json"] for model in models}
        geometry = proof["geometry"]
        count = geometry.get("solid_count")
        require(step_files[owner] == step["file"] and proof["engine"]["cad"] == "freecad"
                and type(count) is int and count > 0 and count == len(geometry.get("solids", ()))
                and native == proof["native_sha256"] and specs == proof["spec_sha256"]
                and scope == {published[model] for model in models}
                and not any(manifest["release_references"].get(relative, {}).get("external") for relative in scope),
                f"Published STEP evidence does not match the archived design for {name}")
        verify_step_artifact(root, owner, proof)
        evidence[name] = {"file": str(root / step["file"]), "sha256": step["sha256"], "source_file": str(root / owner),
                          "source_sha256": native[owner], "revision": manifest["revision"], "format": "step",
                          "verification": proof}
    return evidence


async def measure_working_fixture_bom(call, assembly, drawing):
    assembly_file = (await call("cad_get_model", name=assembly))["file"]
    drawing_file = (await call("cad_get_model", name=drawing))["file"]
    interference = await call("cad_check_interference", file=assembly_file)
    bom = await call("cad_export_bom", name=assembly, drawing=drawing_file, format="csv")
    observed = bom.get("drawing_bom_verification", {})
    hashes = bom.get("native_sha256", {})
    require(bom.get("bom_source") == "cad" and len(hashes) == 3 and str(Path(assembly_file).resolve()) in hashes
            and hashes == interference.get("native_sha256")
            and Path(observed.get("file", "")).resolve() == Path(drawing_file).resolve()
            and observed.get("sha256") == file_digest(Path(drawing_file))
            and all(file_digest(Path(path)) == digest for path, digest in hashes.items()),
            f"The native BOM, drawing and interference measurement do not match the saved fixture {assembly}")
    return interference, bom


def verify_published_assembly_bom(commit, manifest, output, assembly_name, drawing_name, parts, working_bom, *, previous=None):
    root = Path(commit["release"]).resolve()
    published = manifest["published_files"]
    drawing, assembly = published[drawing_name], published[assembly_name]
    proofs, workbooks = manifest.get("assembly_bom_verifications", {}), commit.get("published_boms", {})
    require(proofs.keys() == workbooks.keys() == {drawing} and commit["published_files"] == published,
            "Release did not verify exactly the requested fixture assembly BOM")
    proof = proofs[drawing]
    workbook = proof["workbook"]
    references = manifest["release_references"]
    expected_rows = {number: (published[name], qty) for number, (name, qty) in parts.items()}
    component_files = {file for file, _ in expected_rows.values()}
    native = {relative: manifest["native_sha256"][relative] for relative in {drawing, assembly, *component_files}}
    require(workbooks[drawing] == workbook["file"] and proof["assembly"] == assembly
            and set(references[drawing]["internal"]) == {assembly} and set(references[assembly]["internal"]) == component_files
            and not any(references.get(relative, {}).get("external") for relative in native)
            and proof["native_sha256"] == native and not proof["external_native_sha256"]
            and proof["configuration"] == working_bom["configuration"]
            and all(file_digest(root / relative) == digest for relative, digest in native.items()),
            "Archived assembly BOM evidence does not match the native fixture references")

    rows = proof["rows"]
    working_rows = working_bom["drawing_bom_verification"]["rows"]

    def comparable(rows):
        return [(row["item"], row["part_no"], row["qty"], document_name(Path(row["file"]).name).casefold(),
                 row["title"], row["material"]) for row in rows]

    require(len(rows) == len(expected_rows) and {row["part_no"]: (row["file"], row["qty"]) for row in rows} == expected_rows
            and comparable(rows) == comparable(working_rows),
            "Published BOM rows do not match the fixture drawing and saved components")
    if previous is not None:
        require(comparable(rows) == comparable(previous["verification"]["rows"]),
                "The B hole revision changed the A assembly BOM item numbers or components")
    verify_bom_workbook(root, drawing, proof)
    source = root / workbook["file"]
    copied = output / workbook["file"]
    copied.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, copied)
    verify_bom_workbook(output.resolve(), drawing, proof)
    return {**workbook, "archive_file": str(source), "drawing": drawing, "verification": proof}


def copy_verified_step(evidence, output):
    source = Path(evidence["file"])
    copied = output / source.name
    shutil.copy2(source, copied)
    require(file_digest(copied) == evidence["sha256"] and file_digest(Path(evidence["source_file"])) == evidence["source_sha256"],
            f"Verified STEP file or native source changed for {source}")
    return {**evidence, "file": str(copied.resolve()), "archive_file": str(source)}


def _revision_hashes(folder, manifest):
    hashes = archive_file_hashes(manifest)
    require(hashes and all(file_digest(folder / file) == digest for file, digest in hashes.items()),
            f"Archive differs from its recorded file hashes: {folder}")
    return {**hashes, "change_report.json": file_digest(folder / "change_report.json")}


SPECIFICATION_TYPES = {"part": PartSpec, "assembly": AssemblySpec, "drawing": DrawingSpec}


def load_specification_evidence(output, records):
    root = output.resolve()
    specs = {}
    for name, row in records.items():
        path = root / row["file"]
        require(path.resolve() == path and path.is_relative_to(root) and path.name == f"{name}.spec.json",
                f"Invalid specification evidence path for {name}")
        data = path.read_bytes()
        require(hashlib.sha256(data).hexdigest() == row["sha256"], f"Specification evidence changed for {name}")
        specs[name] = SPECIFICATION_TYPES[row["kind"]].model_validate_json(data)
    return specs


def verify_published_specifications(archive, manifest, output, previous, expected, revision_history, *, preserved_views=None):
    revision = revision_history[-1]["rev"]
    filenames = {f"{name}.spec.json" for name in expected}
    require(manifest["revision"] == revision and manifest["revision_history"] == revision_history
            and manifest["published_files"].keys() == expected.keys() == previous.keys()
            and manifest["spec_sha256"].keys() == filenames,
            f"Release {revision} specification inventory or history differs from the work order")
    validated = {}
    for name, spec in expected.items():
        if isinstance(spec, DrawingSpec):
            title = dict(spec.title_block, revision=revision)
            if (designer := revision_history[-1]["by"]) and not title.get("designer"):
                title["designer"] = designer
            spec = spec.model_copy(update={"title_block": title, "revisions": revision_history})
        filename = f"{name}.spec.json"
        source = archive / filename
        require(source.resolve() == source and source.is_file(), f"Missing archived specification for {name}")
        data = source.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        require(manifest["spec_sha256"][filename] == digest, f"Archived specification checksum differs for {name}")
        actual = type(spec).model_validate_json(data)
        normalized = actual != spec and preserved_views is not None and name in preserved_views
        if normalized:
            spec = spec.model_copy(update={"views": preserved_views[name]})
        require(actual == spec,
                f"Release {revision} specification for {name} has changes outside the work order")
        validated[name] = filename, data, digest, normalized

    folder = output / "specifications" / revision
    folder.mkdir(parents=True)
    proof = {}
    for name, (filename, data, digest, normalized) in validated.items():
        path = folder / filename
        path.write_bytes(data)
        proof[name] = {"kind": previous[name]["kind"], "file": path.relative_to(output).as_posix(),
                       "sha256": digest, "previous_sha256": previous[name]["sha256"],
                       **({"native_views_recorded": True} if normalized else {})}
    return proof


def revised_plate_specification(spec: PartSpec, group: str, index: int, y: float) -> PartSpec:
    features = []
    for feature in spec.features:
        if feature.feature == "hole" and feature.name == group:
            prior_x, _ = feature.position_overrides.get(index, (None, None))
            overrides = {**feature.position_overrides, index: (prior_x, y)}
            feature = feature.model_copy(update={"position_overrides": overrides})
        features.append(feature)
    return spec.model_copy(update={"features": features})


def require_relocated_drawing_prints(manifest, proofs, file_hashes):
    drawings = {name: row for name, row in manifest["release_references"].items() if "drawing_pdf" in row}
    require(drawings and proofs.keys() == drawings.keys(), "Relocated files did not verify every archived drawing print")
    for name, drawing in drawings.items():
        archive = drawing["drawing_regeneration_verification"]
        proof = proofs[name]
        require(proof["rendered_pages_match"] is True and proof["page_count"] == archive["page_count"]
                and proof["pdf"] == drawing["drawing_pdf"] and file_hashes[proof["pdf"]["file"]] == proof["pdf"]["sha256"]
                and proof["native_sha256"] == {item: file_hashes[item] for item in archive["native_sha256"]},
                f"Relocated drawing print evidence does not match the native inputs for {name}")


def require_relocated_assembly_boms(manifest, proofs, file_hashes):
    archived = manifest.get("assembly_bom_verifications", {})
    require(proofs.keys() == archived.keys(), "Relocated files did not verify every archived assembly BOM")
    for name, archive in archived.items():
        proof = proofs[name]
        require(all(proof[field] == archive[field] for field in ("assembly", "configuration", "rows", "workbook"))
                and not proof["external_native_sha256"]
                and proof["native_sha256"] == {item: file_hashes[item] for item in archive["native_sha256"]}
                and file_hashes[proof["workbook"]["file"]] == proof["workbook"]["sha256"],
                f"Relocated assembly BOM evidence does not match the native inputs for {name}")


def require_archived_tolerance_attachments(drawing):
    rows = precision_annotations(drawing["drawing_tolerance_verification"], frames="native_frames")
    require(identified_annotation_targets(rows) == sum(row["references"] for row in rows),
            "CAD could not identify every tolerance leader attachment on the approved drawing")


def require_relocated_tolerances(manifest, proofs, file_hashes):
    def frame_content(rows):
        return annotation_index([{key: value for key, value in row.items() if key != "targets"} for row in rows])

    archived = {name: row["drawing_tolerance_verification"] for name, row in manifest["release_references"].items()
                if "drawing_tolerance_verification" in row}
    require(proofs.keys() == archived.keys(), "Relocated files did not verify every archived tolerance drawing")
    for name, archive in archived.items():
        proof = proofs[name]
        archived_rows = precision_annotations(archive, frames="native_frames")
        observed_rows = precision_annotations(proof, frames="native_frames")
        identified = identified_annotation_targets(archived_rows)
        require(all(proof[field] == archive[field] for field in ("expected_frames", "spec_sha256", "external_native_sha256"))
                and proof.get("expected_datum_labels") == archive.get("expected_datum_labels")
                and proof.get("expected_surface_finishes") == archive.get("expected_surface_finishes")
                and frame_content(observed_rows) == frame_content(archived_rows)
                and proof["archive_attachment_targets"] == identified and proof["verified_attachment_targets"] >= identified
                and proof["archive_native_sha256"] == archive["native_sha256"]
                and proof["native_sha256"] == {item: file_hashes[item] for item in archive["native_sha256"]},
                f"Relocated drawing tolerances do not match the archived frames and native inputs for {name}")


def verify_delivery_artifacts(result, manifest, hashes):
    root = Path(result["directory"]).resolve()
    path = root / "delivery_report.json"
    require(Path(result["report"]).resolve() == path and Path(result["prepared_at"]).resolve() == root,
            "MCP returned a delivery report for a different directory")
    stored = json.loads(path.read_text(encoding="utf-8"))
    require(result == {"ok": True, "directory": str(root), "report": str(path), **stored}
            and stored["project"] == manifest["project"] and stored["revision"] == manifest["revision"]
            and stored["archive_manifest_sha256"] == hashes["change_report.json"],
            "MCP delivery report does not identify the verified archive")
    require(stored["files"].keys() == hashes.keys() - {"change_report.json"}, "Delivered file list differs from the archive")
    actual = {}
    for relative, row in stored["files"].items():
        path = (root / relative).resolve()
        require(path.is_relative_to(root) and row["archive_sha256"] == hashes[relative] and file_digest(path) == row["sha256"],
                f"Delivered file or archive checksum differs for {relative}")
        if relative in manifest["native_sha256"]:
            refs = manifest["release_references"].get(relative, {})
            require(not refs.get("external") and row["references"] == sorted(refs.get("internal", ())),
                    f"Delivered native references differ for {relative}")
        else:
            require(row["sha256"] == hashes[relative], f"Delivery changed an archived companion file: {relative}")
        actual[relative] = row["sha256"]
    require_relocated_drawing_prints(manifest, stored["drawing_print_verifications"], actual)
    verify_relocated_dimension_evidence(verify_drawing_dimension_evidence(manifest),
                                         stored.get("drawing_dimension_verifications", {}), actual)
    require_relocated_assembly_boms(manifest, stored.get("assembly_bom_verifications", {}), actual)
    require_relocated_tolerances(manifest, stored.get("drawing_tolerance_verifications", {}), actual)
    return actual


async def exercise_mcp_delivery(call, output, archive, manifest):
    hashes = _revision_hashes(archive, manifest)
    packet = await call("cad_pack_release", project=manifest["project"], revision=manifest["revision"])
    sent = verify_delivery_artifacts(packet, manifest, hashes)
    folder = output / "delivery"
    folder.mkdir()
    pack_report = folder / "pack.json"
    shutil.copyfile(packet["report"], pack_report)
    pack_digest = file_digest(pack_report)
    package = Path(packet["directory"])
    transferred = package.with_name(package.name + "-transfer")
    require(not transferred.exists(), f"Delivery transfer directory already exists: {transferred}")
    package.rename(transferred)
    receipt = await call("cad_receive_delivery", path=str(transferred))
    verify_delivery_artifacts(receipt, manifest, hashes)
    require(Path(receipt["directory"]).resolve() != transferred.resolve()
            and receipt["source_delivery_report_sha256"] == pack_digest
            and file_digest(transferred / "delivery_report.json") == pack_digest
            and all(file_digest(transferred / name) == digest == receipt["files"][name]["received_sha256"]
                    for name, digest in sent.items()), "Receipt does not match the unchanged transferred package")
    receive_report = folder / "receive.json"
    shutil.copyfile(receipt["report"], receive_report)
    receive_digest = file_digest(receive_report)
    require(receive_digest == file_digest(Path(receipt["report"])), "Saved acceptance report differs from the receipt")
    require(_revision_hashes(archive, manifest) == hashes, "Delivery changed a file in the published archive")
    return {"transferred_directory": str(transferred), "received_directory": receipt["directory"],
            "pack_report": pack_report.relative_to(output).as_posix(),
            "receive_report": receive_report.relative_to(output).as_posix(),
            "receive_report_sha256": receive_digest, "archive_manifest_sha256": hashes["change_report.json"]}


async def exercise_published_reissue(client, selected, output, report, sources):
    """Resume A from disk, revise the registered installation plate and verify the B package."""
    call = partial(mcp_call, client, report)
    archive = Path(report["release"])
    manifest = json.loads((archive / "change_report.json").read_text(encoding="utf-8"))
    original = _revision_hashes(archive, manifest)
    specification_baseline = report["released_specifications"] if "submitted_builds" in report else None
    expected_specs = {}
    if specification_baseline is not None:
        require(manifest["spec_sha256"] == {f"{name}.spec.json": row["sha256"] for name, row in specification_baseline.items()},
                "Release A specifications differ from the verified submission lineage")
        expected_specs = load_specification_evidence(output, specification_baseline)
    project = manifest["project"]
    cad = report["target"]["cad"]
    native_release_checks = cad in {"solidworks", "creo"}
    folder = (output / "revision-b").resolve()
    folder.mkdir()
    evidence = report["reissue"] = {"base_revision": "A", "revision": "B", "verified": False}
    by_path = {Path(row["path"]).resolve(): row["name"] for row in report["native_files"]}
    archived_names = {path.relative_to(archive).as_posix(): name for path, name in by_path.items()}
    archived_paths = {name: path for path, name in by_path.items()}
    names = {role: by_path[path.resolve()] for role, path in sources.items()}
    step_models = [names[role] for role in ("assembly", "shaft")] if report.get("published_step_exports") else []
    base = {"base_delivery": report["mcp_delivery"]["received_directory"]} if native_release_checks else {"base_revision": "A"}
    resumed = await call("cad_change_begin", project=project, target=selected, **base)
    require(resumed.get("base_revision") == "A" and resumed.get("spec_sha256_verified") is True
            and set(resumed["restored_models"]) == set(by_path.values()),
            "B reissue did not restore the complete, hash-verified A release")
    evidence["workspace"] = resumed["workspace"]
    work = Path(resumed["workspace"]).resolve() / "work"
    restored = {name: await call("cad_get_model", name=name) for name in resumed["restored_models"]}
    if specification_baseline is not None:
        require(expected_specs.keys() == restored.keys() and all(type(spec).model_validate(restored[name]["spec"]) == spec
                                                                  for name, spec in expected_specs.items()),
                "Restored CAD specifications differ from the approved A release")
    working = {Path(model["file"]).resolve(): file_digest(Path(model["file"])) for model in restored.values()}
    require(all(path.is_relative_to(work) for path in working), "Restored A document is outside the B workspace")
    if native_release_checks:
        delivery = report["mcp_delivery"]
        require(resumed.get("base_delivery") == {"delivery_report_sha256": delivery["receive_report_sha256"],
                                                "archive_manifest_sha256": delivery["archive_manifest_sha256"]},
                "B reissue was started from a different delivery")
        companions = manifest["published_pdfs"]
        restored_pdfs = resumed.get("restored_pdfs", {})
        require(restored_pdfs.keys() == companions.keys(), "B reissue did not restore every published A drawing PDF")
        for name, relative in companions.items():
            restored_pdf = Path(restored_pdfs[name]).resolve()
            require(restored_pdf == work / relative and file_digest(restored_pdf) == original[relative],
                    f"Restored drawing PDF differs from the archive: {restored_pdf}")
            working[restored_pdf] = original[relative]
        evidence["restored_pdfs"] = restored_pdfs
        prints = resumed.get("restored_drawing_print_verifications", {})
        require_relocated_drawing_prints(manifest, prints, {path.relative_to(work).as_posix(): digest for path, digest in working.items()})
        evidence["restored_drawing_print_verifications"] = prints
        boms = resumed.get("restored_assembly_bom_verifications", {})
        restored_workbooks = resumed.get("restored_bom_workbooks", {})
        require(restored_workbooks.keys() == manifest["assembly_bom_verifications"].keys(),
                "B reissue did not restore the verified A workbook")
        workbook_root = work.parent / "out" / "base-delivery"
        bom_inputs = {path.relative_to(work).as_posix(): digest for path, digest in working.items()}
        for name, path in restored_workbooks.items():
            workbook = manifest["assembly_bom_verifications"][name]["workbook"]["file"]
            require(Path(path).resolve() == workbook_root / workbook and not (work / workbook).exists(),
                    f"The base workbook is outside its reference folder or inside the new release workset: {path}")
            bom_inputs[workbook] = file_digest(Path(path))
        require_relocated_assembly_boms(manifest, boms, bom_inputs)
        evidence["restored_assembly_bom_verifications"] = boms
        tolerances = resumed.get("restored_drawing_tolerance_verifications", {})
        require_relocated_tolerances(manifest, tolerances, bom_inputs)
        if tolerances:
            evidence["restored_drawing_tolerance_verifications"] = tolerances
        dimensions = resumed.get("restored_drawing_dimension_verifications", {})
        verify_relocated_dimension_evidence(verify_drawing_dimension_evidence(manifest), dimensions, bom_inputs)
        if dimensions:
            evidence["restored_drawing_dimension_verifications"] = dimensions
        evidence["restored_work_sha256"] = capture_restored_work(output, work, manifest, bom_inputs)
    spec = PartSpec.model_validate(restored[names["plate"]]["spec"])
    holes = plate_holes(resolve_part(spec))
    right = [key for key, (center, _) in holes.items() if math.dist(center, (25, 0)) <= .005]
    require(len(right) == 1, "Restored plate does not identify the right mounting hole")
    group, index = right[0]
    move = {"name": names["plate"], "moves": [{"group": group, "index": index, "y": 5}]}
    required_dependents = {names[role] for role in ("part_drawing", "assembly", "assembly_drawing")}
    preflight = evidence["preflight"] = await call("cad_move_plate_holes", **move, dry_run=True)
    require(not preflight["applied"] and set(preflight["planned_dependents"]) == required_dependents
            and all(file_digest(path) == digest for path, digest in working.items()),
            "B preflight changed a restored file or missed a dependent")
    edited = evidence["edit"] = await call("cad_move_plate_holes", **move)
    require(edited["applied"] and set(edited["rebuilt_dependents"]) == required_dependents,
            "B hole revision did not update the registered drawing and assembly dependents")
    if cad in {"solidworks", "creo"}:
        assemblies = edited.get("assembly_verification", {})
        require_working_drawing_pdfs(edited, {names["part_drawing"], names["assembly_drawing"]}, work)
        if tolerance := report.get("plate_tolerances"):
            name = names["part_drawing"]
            current = Path((await call("cad_get_model", name=name))["file"]).resolve()
            proof = edited.get("drawing_verification", {}).get(name, {})
            require(proof.get("tolerance_frames_verified_after_save") == len(tolerance["expected"])
                    and Path(proof.get("file", "")).resolve() == current and proof.get("sha256") == file_digest(current),
                    "The hole revision did not verify the plate drawing's native tolerance frames before publication")
        require(assemblies.keys() == {names["assembly"]}, f"B reissue lacks assembly interference evidence: {assemblies}")
        original_assembly, original_plate, pad_file = (Path(restored[names[role]]["file"]).resolve()
                                                       for role in ("assembly", "plate", "pad"))
        revised_assembly = Path((await call("cad_get_model", name=names["assembly"]))["file"]).resolve()
        assembly_proof = assemblies[names["assembly"]]
        require_clear_assembly_measurement(assembly_proof["before"], original_assembly, {original_plate, pad_file}, digests=working)
        require_clear_assembly_measurement(assembly_proof["after"], revised_assembly, {Path(edited["file"]).resolve(), pad_file})
    if native_release_checks:
        checked, bom = await measure_working_fixture_bom(call, names["assembly"], names["assembly_drawing"])
        require(bom["rules"]["passed"], "B fixture failed native BOM checks")
        evidence["working_bom"] = bom
    else:
        checked = await call("cad_check_interference", name=names["assembly"])
    require(checked["method"] == "exact" and checked["count"] == 0, "B fixture failed native interference checks")
    require(all((await call("cad_validate"))["gates"].values()), "B release gates failed")
    commit = await call("cad_change_commit", revision="B", description="安装板右孔 Y 坐标改为 5 mm", by="CADMCP",
                        verify_drawing_views=native_release_checks, verify_drawing_freshness=native_release_checks,
                        verify_assembly_bom=native_release_checks, verify_native_layout=native_release_checks,
                        verify_drawing_dimensions=native_release_checks,
                        verify_drawing_tolerances=bool(manifest.get("verified_tolerance_drawings")),
                        **({"step_models": step_models} if step_models else {}))
    released = Path(commit["release"]).resolve()
    record = json.loads((released / "change_report.json").read_text(encoding="utf-8"))
    if manifest["published_files"][names["part_drawing"]] in manifest.get("verified_tolerance_drawings", ()):
        relative = commit["published_files"][names["part_drawing"]]
        require(relative in commit.get("verified_tolerance_drawings", ())
                and "drawing_tolerance_verification" in record["release_references"][relative],
                "Release B did not pass in-transaction native tolerance verification")
        require_archived_tolerance_attachments(record["release_references"][relative])
    require(record.get("base_revision") == "A" and record.get("revision") == "B" and record.get("project") == project
            and set(commit["published_files"]) == set(restored), "B release has wrong lineage or missing documents")
    final_hashes = _revision_hashes(released, record)
    evidence.update(release=str(released), release_references=record["release_references"],
                    native_files=[], native_readback={}, deliverables=[])
    published_steps = verify_published_steps(commit, record, step_models) if step_models else {}
    if published_steps:
        evidence["published_step_exports"] = published_steps
    if native_release_checks:
        require(commit.get("specs_reusable") is True and record.get("specs_reusable") is True
                and record.get("native_only_models") == [], "Release B must retain its registered specifications")
        restore_events = [entry for entry in record["history"] if entry["op"] == "restore_delivery"]
        restore_facts = {"drawing_print_verifications": prints, "assembly_bom_verifications": boms,
                         **({"drawing_tolerance_verifications": tolerances} if tolerances else {}),
                         **({"drawing_dimension_verifications": dimensions} if dimensions else {})}
        require(record.get("base_delivery") == resumed["base_delivery"] and len(restore_events) == 1
                and restore_events[0].get("result") == restore_facts,
                "B release did not record the native drawing and BOM evidence of the received A release")
        evidence["verified_native_drawing_layouts"] = commit["verified_native_drawing_layouts"]
        evidence["verified_drawing_dimensions"] = commit["verified_drawing_dimensions"]
        evidence["published_drawing_pdfs"] = verify_published_drawing_pdfs(
            commit, record, [name for name, model in restored.items() if model["kind"] == "drawing"],
            require_views=True, require_regeneration=True, require_native_layout=True, require_dimensions=True)
        evidence["published_assembly_bom"] = verify_published_assembly_bom(
            commit, record, folder, names["assembly"], names["assembly_drawing"],
            {"ACP-01": (names["plate"], 1), "ACP-02": (names["pad"], WORK_ORDER_PAD_COUNTS[cad])},
            bom, previous=report["published_assembly_bom"])
    copied_manifest = folder / "change_report.json"
    shutil.copy2(released / "change_report.json", copied_manifest)
    require(file_digest(copied_manifest) == final_hashes["change_report.json"], "B evidence manifest differs from the archive")
    published = {name: (released / relative).resolve() for name, relative in commit["published_files"].items()}
    evidence["assembly_source"] = str(published[names["assembly"]])
    if published_steps:
        evidence["shaft_source"] = str(published[names["shaft"]])
    for name, path in published.items():
        current = await call("cad_get_model", name=name)
        relative = path.relative_to(released).as_posix()
        require(relative in record["native_sha256"], f"B release lacks a recorded native file: {path}")
        digest = require_published_file(Path(current["file"]), path, record["release_references"].get(relative, {}))
        artifact = {"name": name, "kind": current["kind"], "path": str(path), "sha256": digest}
        if current["kind"] == "drawing":
            artifact.update(sheet_size_mm=current["plan"]["sheet_size"], planned_views=current["plan"]["views"])
        evidence["native_files"].append(artifact)
    current_plate = PartSpec.model_validate_json((released / f"{names['plate']}.spec.json").read_bytes())
    require(plate_holes(resolve_part(current_plate)) == {**holes, (group, index): ((25, 5), holes[group, index][1])},
            "B archived specifications do not retain the requested hole move")
    if specification_baseline is not None:
        plate_name, drawing_name = names["plate"], names["part_drawing"]
        expected_specs[plate_name] = revised_plate_specification(expected_specs[plate_name], group, index, move["moves"][0]["y"])
        drawing = expected_specs[drawing_name]
        planned_views = next(row["planned_views"] for row in report["native_files"] if row["name"] == drawing_name)
        configured = {view.type: view for view in drawing.views}
        native_views = [configured.get(view["type"]) or ViewSpec(type=view["type"]) for view in planned_views
                        if view["type"] in VIEW_AXES or view["type"] in {"iso", "flat_pattern"}]
        evidence["released_specifications"] = verify_published_specifications(
            released, record, output, specification_baseline, expected_specs, [report["revision_entry"], commit["revision_entry"]],
            preserved_views={drawing_name: native_views})

    # Close the generated B workset before reading or exporting the archived B files.
    await call("cad_change_begin", project=project + "_b_readback", target=selected)
    if native_release_checks:
        evidence["mcp_delivery"] = await exercise_mcp_delivery(call, folder, released, record)
    formats = [("part_drawing", "pdf"), ("assembly_drawing", "pdf"), ("assembly", "step")]
    if published_steps:
        formats.append(("shaft", "step"))
    for role, fmt in formats:
        path = published[names[role]]
        companion = evidence.get("published_drawing_pdfs", {}).get(names[role])
        if fmt == "step" and names[role] in published_steps:
            artifact = copy_verified_step(published_steps[names[role]], folder)
        else:
            artifact = await collect_release_export(call, path, final_hashes[path.relative_to(released).as_posix()], "B", fmt, folder,
                                                    companion=companion)
        evidence["deliverables"].append(artifact)

    for row in sorted(evidence["native_files"], key=lambda item: {"drawing": 0, "assembly": 1, "part": 2}[item["kind"]]):
        name, path = row["name"], Path(row["path"])
        result = await call("cad_open_existing", path=str(path), native_readback=True)
        require_native(result, path, row["kind"])
        relative = path.relative_to(released).as_posix()
        reference_record = record["release_references"].get(relative, {})
        refs = {(released / ref).resolve() for ref in reference_record.get("internal", ())}
        old_relative = archived_paths[name].relative_to(archive).as_posix()
        old_refs = report["release_references"].get(old_relative, {}).get("internal", ())
        require(not reference_record.get("external") and refs == {published[archived_names[ref]] for ref in old_refs},
                f"B changed the registered reference graph for {name}")
        if row["kind"] in {"drawing", "assembly"}:
            require_references(result, refs)
        baseline = report["native_readback"][name]
        if row["kind"] == "drawing":
            require(result["view_count"] == baseline["view_count"] and not result.get("dangling")
                    and reference_record.get("revision_stamped") == "B",
                    f"B drawing lost native views or revision stamping: {path}")
            if cad in {"solidworks", "creo"}:
                require_drawing_revisions(result, [report["revision_entry"], commit["revision_entry"]])
            else:
                if "revision" in result:
                    require(result["revision"] == "B", f"Wrong native revision displayed in {path}")
                rows = result.get("revision_rows")
                if rows is not None:
                    require(rows == 2 if isinstance(rows, int) else {entry[0] for entry in rows} == {"A", "B"},
                            f"B drawing did not preserve both revision entries: {path}")
            if name == names["part_drawing"]:
                require_dimensions(result, (("linear", 80), ("linear", 50), ("linear", 12), ("ordinate", 15),
                                            ("ordinate", 65), ("ordinate", 25), ("ordinate", 30)))
                if cad == "solidworks":
                    require_solidworks_hole_diameter(result, 7)
                    verify_updated_dimension(baseline, result, 7, 7, "diameter")
                elif cad == "creo":
                    before = require_creo_hole_note(baseline, 7)
                    after = require_creo_hole_note(result, 7)
                    require(before["id"] == after["id"], f"B did not keep the original Creo hole callout: {path}")
                if tolerance := report.get("plate_tolerances"):
                    evidence["plate_tolerances"] = require_native_plate_tolerances(
                        result, tolerance["expected"], baseline=tolerance["release_a"])
                    require(evidence["plate_tolerances"]["sha256"] == final_hashes[relative],
                            "Release B tolerance readback does not match the archived native drawing")
            else:
                require_dimensions(result, [(dim["kind"], dim["value_mm"]) for dim in baseline.get("dimensions", ())
                                            if dim.get("associative") is True and dim.get("nominal") is True])
                if name == names["assembly_drawing"] and cad == "creo":
                    require_creo_bom(result, report["assembly_balloon_instances"])
                    require(result["native_bom"] == baseline["native_bom"], f"B did not preserve the original Creo BOM and balloons: {path}")
                if name == names["assembly_drawing"] and cad == "solidworks":
                    bom = result.get("native_bom", {})
                    require(bom.get("tables") and bom.get("balloons") and all(row["occurrences"] for row in bom["balloons"])
                            and bom == baseline.get("native_bom"),
                            f"B did not preserve the original SolidWorks BOM and balloon occurrences: {path}")
        elif name == names["plate"]:
            require_plate_holes(result, 12, 7, centers=((-25, 0), (25, 5)),
                                field="through_holes" if cad == "inventor" else "holes")
        else:
            require_bbox(result, baseline["bbox_mm"])
        evidence["native_readback"][name] = result

    require(_revision_hashes(archive, manifest) == original, "B reissue changed an archived A file")
    require(_revision_hashes(released, record) == final_hashes, "B export or native readback changed an archived B file")
    evidence["archive_a_sha256"] = original
    copy_released_package(folder, evidence)
    return evidence


def inspect_reissued_pdfs(report, sources, output):
    reissue = report["reissue"]
    old_drawings = {Path(item["path"]): item for item in report["native_files"] if item["kind"] == "drawing"}
    old_pdf = {Path(item["source_file"]): item["pdf_inspection"] for item in report["deliverables"]
               if Path(item["file"]).suffix.casefold() == ".pdf"}
    new_drawings = {item["name"]: item for item in reissue["native_files"] if item["kind"] == "drawing"}
    new_pdf = {Path(item["source_file"]): item for item in reissue["deliverables"] if Path(item["file"]).suffix.casefold() == ".pdf"}
    for role in ("part_drawing", "assembly_drawing"):
        source = sources[role]
        original = old_drawings[source]
        drawing = new_drawings[original["name"]]
        item = new_pdf[Path(drawing["path"])]
        file = Path(item["file"])
        require(file_digest(file) == item["sha256"], f"B PDF changed before inspection: {file}")
        previous = old_pdf[source]
        reference = output / previous["preview"]
        require(file_digest(reference) == previous["preview_sha256"], f"A PDF preview changed before comparison: {reference}")
        preview = file.parent / "pdf-previews" / (file.stem + ".png")
        rendered = inspect_drawing_pdf(file, drawing["sheet_size_mm"], preview, expected_views=drawing["planned_views"],
                                       reference_preview=reference if role == "part_drawing" else None)
        item["pdf_inspection"] = {**rendered, "preview": preview.relative_to(output).as_posix(),
                                  "preview_sha256": file_digest(preview)}
        if role == "part_drawing":
            item["pdf_inspection"]["reference_preview_sha256"] = previous["preview_sha256"]
            if report.get("target", {}).get("cad") in {"solidworks", "creo"}:
                item["pdf_inspection"]["hole_contours"] = {
                    "before": inspect_plate_hole_print(reference, previous["size_mm"], original["planned_views"],
                                                       right_y=0, excluded_y=5),
                    "after": inspect_plate_hole_print(preview, rendered["size_mm"], drawing["planned_views"],
                                                      right_y=5, excluded_y=0),
                }


async def run(args, report):
    submission = None
    if args.author_evidence:
        submission = read_authored_submission(args.author_evidence, args.output, report)
    elif args.submission:
        submission = read_submission(args.submission, args.output, report)
    command = ["-m", "cadmcp.cli", "serve", "--stdio", "--node-config", str(args.node_config.resolve()),
               "--workspace", str(args.workspace.resolve())]
    if args.step_validator_config:
        command.extend(("--step-validator-config", str(args.step_validator_config.resolve())))
    params = StdioServerParameters(command=sys.executable, args=command, cwd=ROOT, env=server_env())
    async with stdio_client(params) as pipes, ClientSession(*pipes) as client:
        await client.initialize()
        try:
            sources = await workflow(client, args.target, args.output, report, submission,
                                     verify_step_exports=args.step_validator_config is not None)
        except RuntimeError as exc:
            report["error"] = str(exc)
            return
    inspect_deliverable_pdfs(report, args.output)
    config = yaml.safe_load(args.node_config.read_text(encoding="utf-8"))
    worker = next(worker for worker in config["workers"] if worker["id"] == args.target)
    adapter = make_adapter(worker)
    verify_delivered_package(adapter, args.output, report)
    if adapter.cad != "solidedge":
        exercise = {"inventor": exercise_inventor_native_edit, "nx": exercise_nx_native_edit}.get(adapter.cad, exercise_native_edit)
        exercise(adapter, sources, args.output.resolve(), report)
    inspect_deliverable_pdfs(report, args.output, after_edit=True)
    async with stdio_client(params) as pipes, ClientSession(*pipes) as client:
        await client.initialize()
        reissue = await exercise_published_reissue(client, args.target, args.output, report, sources)
    verify_delivered_package(adapter, args.output / "revision-b", reissue)
    inspect_reissued_pdfs(report, sources, args.output)
    require(all(file_digest(Path(report["release"]) / relative) == digest
                for relative, digest in reissue["archive_a_sha256"].items()), "A files changed during B delivery verification")
    reissue["verified"] = True
    record_step_artifacts(report, sources, args.output)
    if args.step_validator_config:
        try:
            report["step_inspection"] = verify_step_deliverables(report, args.output, load_step_validator(args.step_validator_config))
        except Exception as exc:
            report["step_inspection"] = {"status": "failed", "error": str(exc)}
            raise
    if adapter.cad in {"solidworks", "creo"}:
        report["portable_evidence"] = collect_portable_evidence(args.output, report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node-config", required=True, type=Path)
    parser.add_argument("--target", required=True)
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path, help="new directory for JSON evidence and exported files")
    specification = parser.add_mutually_exclusive_group()
    specification.add_argument("--submission", type=Path, help="submitted JSON for docs/COMMERCIAL_BRIEF.md")
    specification.add_argument("--author-evidence", type=Path, help="verified output directory from scripts/author_commercial.py")
    parser.add_argument("--step-validator-config", type=Path, help="independent FreeCAD worker config for STEP reimport")
    args = parser.parse_args()
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    report = {"time": datetime.now(timezone.utc).isoformat(), "steps": [], "native_files": [],
              "_progress_path": str(args.output / "progress.json")}
    started = time.monotonic()
    try:
        anyio.run(run, args, report)
        if "portable_evidence" in report:
            report["portable_verification"] = verify_portable_evidence(args.output, {**report, "status": "evidence_collected"})
    except Exception as exc:
        report["error"] = repr(exc)
    report["mcp_calls"] = len(report["steps"])
    report["elapsed_seconds"] = round(time.monotonic() - started, 3)
    report["status"] = "failed" if "error" in report else "evidence_collected"
    checkpoint = Path(report.pop("_progress_path"))
    progress = {"status": report["status"], "mcp_calls": report["mcp_calls"],
                "elapsed_seconds": report["elapsed_seconds"], "time": datetime.now(timezone.utc).isoformat()}
    if "error" in report:
        progress["error"] = report["error"]
    temporary = checkpoint.with_suffix(".tmp")
    temporary.write_text(json.dumps(progress, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(checkpoint)
    path = args.output / "acceptance.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(path)
    return 1 if "error" in report else 0


if __name__ == "__main__":
    raise SystemExit(main())
