"""Connect historical SolidWorks drawings to their model paths and printed drawings."""
from __future__ import annotations

import re
from collections import defaultdict
from pathlib import PureWindowsPath
from posixpath import dirname

from .records import CODE_KEYS, drawing_path_key, pick, solidworks_session_cache

_LEADING_CODE = re.compile(r"([a-z0-9]+(?:[._/-][a-z0-9]+)*)(?:\s|\Z)", re.IGNORECASE)
_VERIFIED_REVISION_BASES = {"compared_title_blocks", "compared_purchase_bom"}


def matching_drawing_links(row: dict, code: str, revision: str) -> list[dict]:
    """Apply the code and revision to the same drawing-model-PDF evidence."""
    return [
        link for link in row.get("drawing_pdf_references", ())
        if (not code or (link.get("drawing_code") or "").strip().casefold() == code)
        and (not revision or (
            link.get("basis") in _VERIFIED_REVISION_BASES
            and link.get("revision_status") != "unverified"
            and (link.get("revision") or "").strip().casefold() == revision
            and bool(link.get("title_block_comparison"))
        ))
    ]


def _has_number_text(row, code: str) -> bool:
    return code.casefold() in (line.strip().casefold() for value in row.get("texts") or () for line in value.splitlines())


def recorded_drawing_number(row: dict) -> str:
    leading = _LEADING_CODE.match(row["name"])
    code = (leading[1] if leading else pick(row.get("properties", {}), CODE_KEYS) or "").strip()
    return code if len(code) >= 5 and any(char.isdigit() for char in code) and _has_number_text(row, code) else ""


def _matches_snapshot(source: dict, snapshot: dict) -> bool:
    return all(field in snapshot and source.get(field) == snapshot[field] for field in ("size", "mtime"))


def drawing_pdf_references(records: list[dict]) -> dict[str, list[dict]]:
    """Index exact drawing-number candidates and separately retain measured title-block evidence."""
    by_name: dict[str, list[dict]] = defaultdict(list)
    by_path = {drawing_path_key(row["abs"]): row for row in records}
    for row in records:
        if row["source"] == "pdf" and row["kind"] == "drawing" and not row.get("errors"):
            by_name[row["name"].casefold()].append(row)

    links: dict[str, list[dict]] = defaultdict(list)
    for row in records:
        if (row["source"] != "solidworks" or row["kind"] != "drawing" or row.get("errors")
                or row.get("read_level") == "saved_index"):
            continue
        models = {drawing_path_key(ref): ref for ref in row.get("references") or () if PureWindowsPath(ref).is_absolute()
                  and PureWindowsPath(ref).suffix.casefold() in {".sldprt", ".sldasm"} and not solidworks_session_cache(ref)}
        if not models:
            continue
        drawing_path = drawing_path_key(row["abs"])
        directory = dirname(drawing_path)
        project = dirname(directory)
        known_pdfs = set()
        title_checks = {}

        for check in row.get("drawing", {}).get("pending_pdf_title_checks", ()):
            pdf_key = drawing_path_key(check["pdf"])
            model_key = drawing_path_key(check["model"])
            if model_key not in models or pdf_key not in by_path:
                continue
            inputs = {"drawing": row, "model": by_path.get(model_key, {}), "purchase_pdf": by_path[pdf_key]}
            if all(_matches_snapshot(source, check["source_stats"].get(role, {})) for role, source in inputs.items()):
                title_checks[pdf_key] = check["result"]

        for comparison in row.get("drawing", {}).get("title_block_comparisons", ()):
            pdf_key = drawing_path_key(comparison["purchase_pdf"])
            model_key = drawing_path_key(comparison["model"])
            pdf = by_path.get(pdf_key)
            if (pdf is None or pdf["source"] != "pdf" or pdf.get("errors")
                    or model_key not in models or not all(comparison.get(key) for key in ("code", "revision", "page"))):
                continue
            inputs = {"drawing": row, "model": by_path.get(model_key, {}), "purchase_pdf": pdf}
            snapshots = comparison.get("source_stats", {})
            if any(not _matches_snapshot(source, snapshots.get(role, {})) for role, source in inputs.items()):
                continue
            known_pdfs.add(pdf_key)
            revision_evidence = comparison.get("revision_evidence", {})
            basis = {"purchase_bom": "compared_purchase_bom", "linked_model_property": "compared_native_fields"}.get(
                revision_evidence.get("basis"), "compared_title_blocks")
            link = {"drawing": row["abs"], "model_references": list(models.values()), "pdf": pdf["abs"],
                    "drawing_code": comparison["code"], "basis": basis,
                    "revision": comparison["revision"], "page": comparison["page"],
                    "title_block_comparison": comparison}
            if basis == "compared_native_fields":
                link["revision_status"] = "unverified"
            for key in (drawing_path, pdf_key, model_key):
                if link not in links[key]:
                    links[key].append(link)

        candidates = by_name.get(row["name"].casefold(), ())
        if not candidates:
            continue
        code = recorded_drawing_number(row)
        if not code:
            continue
        for pdf in candidates:
            pdf_key = drawing_path_key(pdf["abs"])
            if pdf_key in known_pdfs:
                continue
            pdf_directory = dirname(pdf_key)
            if pdf_directory == directory:
                basis = "same_directory_and_printed_drawing_code"
            elif (len(PureWindowsPath(project).parts) >= 2 and pdf_directory.startswith(project.rstrip("/") + "/")):
                basis = "same_project_tree_and_printed_drawing_code"
            else:
                continue
            if not _has_number_text(pdf, code):
                continue
            known_pdfs.add(pdf_key)
            link = {"drawing": row["abs"], "model_references": list(models.values()), "pdf": pdf["abs"],
                    "drawing_code": code, "basis": basis, "revision_status": "unverified",
                    **({"page": 1} if len(pdf.get("drawing", {}).get("sheets", ())) == 1 else {})}
            if pdf_key in title_checks:
                link["title_block_check"] = title_checks[pdf_key]
            for key in (drawing_path, pdf_key, *models):
                links[key].append(link)
    return {key: sorted(rows, key=lambda row: ("title_block_comparison" not in row,
                                              row["basis"] != "same_directory_and_printed_drawing_code", row["pdf"]))
            for key, rows in links.items()}
