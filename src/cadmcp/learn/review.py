"""Attach the learned manufacturing evidence for imported sources to a review bundle."""
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from shutil import copyfile

from ..changeset import ChangeSession, _sha256
from ..errors import CadError
from ..native_bom import DrawingBomRow, NativeBomOccurrence
from ..pdf_delivery import inspect_native_drawing_pdf
from .store import Learned


def _source_snapshot(session: ChangeSession, relative: str, working_digest: str) -> dict:
    snapshot = session.src / relative
    expected = session.source_hashes.get(relative)
    try:
        if not expected or not snapshot.resolve().is_relative_to(session.src):
            return {"status": "snapshot_unavailable"}
        digest = _sha256(snapshot)
    except OSError:
        return {"status": "snapshot_unavailable"}
    if not digest.startswith(expected):
        return {"status": "snapshot_changed", "observed_snapshot_sha256": digest}
    row = {"source_sha256": digest}
    baseline = session.work_baselines.get(relative)
    if digest == working_digest:
        return {**row, "status": "matches_import"}
    if baseline and working_digest.startswith(baseline):
        return {**row, "status": "matches_rebound_import"}
    return {**row, "status": "workspace_changed"}


def imported_bom_sources(session: ChangeSession, adapter, root: NativeBomOccurrence, checked: dict[Path, str],
                         drawing_rows: Sequence[DrawingBomRow]) -> list[dict]:
    """Trace included native BOM occurrences through the exact files registered for import."""
    imported = sorted(session.source_paths, key=lambda relative: adapter.document_version(Path(relative).name)[1])
    by_document = {adapter.document_key(session.work / relative): relative for relative in imported}
    occurrences = defaultdict(list)
    pending = [(child, ()) for child in root.children]
    while pending:
        item, parents = pending.pop()
        path = (*parents, item.instance)
        occurrences[item.identity].append(path)
        pending.extend((child, path) for child in item.children)

    items = defaultdict(list)
    for row in drawing_rows:
        items[row.file, row.configuration].append({"item": row.item, "part_no": row.part_no, "qty": row.qty})
    snapshots = {}
    evidence = []
    for (file, config), names in sorted(occurrences.items(), key=lambda pair: (pair[0][0], pair[0][1] or "")):
        relative = by_document.get(adapter.document_key(file)) if file.is_relative_to(session.work) else None
        if relative is None:
            continue
        if file not in snapshots:
            snapshots[file] = _source_snapshot(session, relative, checked[file])
        evidence.append({"file": str(file), "source_file": session.source_paths[relative], "configuration": config,
                         "native_sha256": checked[file], **snapshots[file], "quantity": len(names),
                         "occurrence_paths": [list(path) for path in sorted(names)],
                         **({"drawing_items": sorted(items[file, config], key=lambda row: row["item"])}
                            if (file, config) in items else {})})
    return evidence


def stage_manufacturing_reviews(learned: Learned, session: ChangeSession, stage: Path,
                                drawing_models: dict[Path, set[Path]], *, assemblies: list[Path] | None = None
                                ) -> dict[Path, dict]:
    sources = {session.work / rel: (Path(original), session.src / rel) for rel, original in session.source_paths.items()}
    drawings = {work: sources[work] for work in drawing_models if work in sources}
    models = {work: {sources[model][0]: sources[model][1] for model in refs if model in sources}
              for work, refs in drawing_models.items()}
    for assembly in assemblies or ():
        if assembly in sources:
            origin, copy = sources[assembly]
            models[assembly] = {origin: copy}
    model_sources = {origin for originals in models.values() for origin in originals}
    if not (drawings or model_sources):
        return {}
    report = {}
    title_blocks, production = learned.manufacturing_review_references(
        {origin for origin, _ in drawings.values()}, model_sources)
    for work, model_copies in models.items():
        model_reviews = [_production_review(origin, copy, production[origin])
                         for origin, copy in sorted(model_copies.items()) if origin in production]
        if model_reviews:
            report[work] = {"historical_production_review": model_reviews}

    source_copies = {origin: copy for origin, copy in sources.values()}
    next_pdf = 1
    for work, (origin, drawing_copy) in drawings.items():
        for reference in title_blocks.get(origin, ()):
            model_copy = models[work].get(Path(reference["model"]))
            if model_copy is None:
                continue
            review = {"reference": reference}
            report.setdefault(work, {}).setdefault("historical_purchase_review", []).append(review)
            stats = reference.get("source_stats", {})
            hashes = reference.get("source_sha256", {})
            if not all(role in stats for role in ("drawing", "model", "purchase_pdf")):
                review["status"] = "missing_source_metadata"
                continue
            try:
                native_matches = (_matches(drawing_copy, stats["drawing"], hashes.get("drawing"))
                                  and _matches(model_copy, stats["model"], hashes.get("model")))
            except OSError as exc:
                review.update(status="native_source_unavailable", message=str(exc))
                continue
            if not native_matches:
                review["status"] = "native_source_changed"
                continue
            try:
                pdf = Path(reference["purchase_pdf"])
                source = source_copies.get(pdf, pdf)
                review["purchase_pdf"] = _stage_purchase_pdf(source, stats["purchase_pdf"], reference["page"],
                                                             stage / f"purchase-{next_pdf:03}.pdf", session,
                                                             expected_sha256=hashes.get("purchase_pdf"))
                review["status"] = "source_matched"
                next_pdf += 1
            except (CadError, OSError, ValueError) as exc:
                review.update(status="purchase_pdf_unavailable", message=str(exc))
                continue
            revision = reference.get("revision_evidence", {})
            if revision.get("basis") == "purchase_bom":
                checked = _verify_purchase_bom_revision(reference, source_copies, session)
                review["revision_source"] = checked
                if checked["status"] != "verified":
                    review["status"] = "revision_source_unverified"
    return report


def _verify_purchase_bom_revision(reference: dict, source_copies: dict[Path, Path], session: ChangeSession) -> dict:
    procurement = reference["revision_evidence"].get("procurement", {})
    file, stats, digest = (procurement.get(field) for field in ("file", "source_stats", "sha256"))
    if (not file or not stats or not digest or not procurement.get("sheet") or not procurement.get("row")
            or procurement.get("revision") != reference["revision"]):
        return {"status": "missing_source_metadata", "message": "学习记录缺少可核对的采购 BOM 来源或版次"}
    path = Path(file)
    source = source_copies.get(path, path)
    try:
        session.policy.check_read(source)
        if not _matches(source, stats, digest):
            return {"status": "source_changed", "message": "采购 BOM 的文件信息或内容校验和已变化"}
    except (CadError, OSError) as exc:
        return {"status": "source_unavailable", "message": str(exc)}
    return {"status": "verified", "sha256": digest}


def _production_review(origin: Path, copy: Path, references: list[dict]) -> dict:
    if len(references) != 1:
        return {"model": str(origin), "status": "ambiguous_model_evidence"}
    reference, = references
    review = {"model": str(origin), "reference": reference}
    expected = reference.get("source_stats")
    if not expected:
        return {**review, "status": "missing_source_metadata"}
    try:
        matched = _matches(copy, expected, reference.get("source_sha256"))
    except OSError as exc:
        return {**review, "status": "native_source_unavailable", "message": str(exc)}
    return {**review, "status": "source_matched" if matched else "native_source_changed"}


def _matches(path: Path, expected: dict, digest: str | None = None) -> bool:
    current = path.stat()
    return (expected == {"size": current.st_size, "mtime": int(current.st_mtime)}
            and (digest is None or _sha256(path) == digest))


def _stage_purchase_pdf(source: Path, expected: dict, page: int, destination: Path, session: ChangeSession,
                        *, expected_sha256: str | None = None) -> dict:
    if source.suffix.casefold() != ".pdf":
        raise ValueError("学习记录的采购图路径需要指向 PDF")
    session.policy.check_read(source)
    before = source.stat()
    if expected != {"size": before.st_size, "mtime": int(before.st_mtime)}:
        raise ValueError("采购 PDF 的文件大小或修改时间已变化")
    try:
        copyfile(source, destination)
        after = source.stat()
        if ((before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)
                or destination.stat().st_size != before.st_size):
            raise ValueError("复制期间采购 PDF 已变化")
        digest = _sha256(destination)
        if expected_sha256 is not None and digest != expected_sha256:
            raise ValueError("采购 PDF 的内容校验和已变化")
        proof = inspect_native_drawing_pdf(destination, None)
        if not 1 <= page <= proof["page_count"]:
            raise ValueError("采购 PDF 缺少学习记录的对应页")
        return {"file": destination.name, "page": page, "sha256": digest}
    except (OSError, ValueError):
        destination.unlink(missing_ok=True)
        raise
