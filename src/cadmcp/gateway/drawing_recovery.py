"""Rebind a reviewed, unchanged part sheet to an independently recovered SW part."""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory

from .. import output_areas
from ..adapters.base import BuildResult
from ..changeset import _sha256
from ..drawing_review import pending_native_drawings
from ..drawing_set import check_design_signature, reviewed_sheet
from ..errors import CadError, CHECKS_NOT_PASSED
from .resume import records_state
from ..ir import DrawingSpec, PartSpec
from ..pdf_delivery import compare_drawing_pdf
from .part_recovery import _file
from .project_progress import _verified_model
from .station_input import _bytes


def _require(ok, reason):
    if not ok:
        raise CadError(CHECKS_NOT_PASSED, "drawing recovery: " + reason)


def _same_drawing_spec(path, spec):
    # Equal default values can select different views or tolerance rules.
    saved = DrawingSpec.model_validate_json(_file(path).read_bytes())
    return saved == spec and saved.implicit_layout_fields() == spec.implicit_layout_fields()


def _sheet_info(sheet, name, pdf, spec, part):
    _, info = reviewed_sheet({"drawings": [sheet]}, name, "part")
    _require(sheet["basis"] == "registered_plan" and not pending_native_drawings([sheet])
             and _sha256(_file(pdf)) == info["pdf_sha256"],
             "requires a registered part drawing with unchanged PDF")
    check_design_signature(pdf, sheet, info)
    title = info["title"]
    _require(not info["pending"] and title["PartNo"] == part.spec.part_no
             and title["Description"] == part.spec.title and title["Revision"] == spec.title_block.get("revision"),
             "unconfirmed design signature, printed identity or revision")
    if spec.title_block.get("QuantityLayout") == "GBAboveDescription":
        _require(info.get("single_assembly_quantity") == spec.title_block.get("Quantity"),
                 "printed quantity differs from the requested sheet")
    return info


def _source(session, record, spec, part, name):
    session.policy.check_read(Path(record.file))
    review = _file(Path(record.file))
    report = json.loads(_bytes(review, 32 << 20, record.sha256))
    previous = report["change_id"]
    _require(re.fullmatch(r"c-[0-9]{8}-[0-9]{6}-[a-f0-9]{4}", previous) and previous != session.id
             and report["project"] == session.project and report["target"] == session.target_id,
             "expected a different change in the same project and target")
    root = session.policy.workspace_root / previous
    work, out = output_areas.work_and_out(root)
    _require(review.name == "review.json" and review.parent.parent == out
             and record.drawing == name, "unexpected review path or drawing name")
    sheet, = [row for row in report["drawings"] if row["name"] == name]
    drawing = _file(work / (name + ".SLDDRW"))
    original = _file(work / part.file.name)
    leaf = sheet["pdf"]["file"]
    _require(leaf and not any(c in leaf for c in "/\\:"), "expected sibling PDF filename")
    pdf = review.parent / leaf
    _require(pdf.parent == review.parent and pdf.suffix.lower() == ".pdf"
             and str(drawing) == sheet["file"] and str(drawing) not in report["pending_native_drawings"],
             "unexpected sheet path or incomplete review")
    sidecar = _file(drawing.with_suffix(".spec.json"))
    original_spec = _file(original.with_suffix(".spec.json"))
    for path in (drawing, original, sidecar, original_spec, pdf):
        session.policy.check_read(path)
    info = _sheet_info(sheet, name, pdf, spec, part)
    _require(info["model"] == str(original) and _sha256(original) == info["model_sha256"] == part.spec_basis_sha256
             and _sha256(drawing) == info["drawing_sha256"], "drawing or referenced part changed")
    _require(PartSpec.model_validate_json(original_spec.read_bytes()) == part.spec
             and _same_drawing_spec(sidecar, spec),
             "part or drawing spec changed")
    return drawing, original, pdf, sidecar, info


@records_state
def restore_part_drawing(service, record, spec):
    session = service._session()
    target = service._target(session.target_id)
    adapter = target.adapter
    models = service.models[session.id]
    created = []
    with target.lock:
        try:
            _require(service._session() is session and not session.committed and not session.base_revision
                     and not session.base_delivery and adapter.cad == "solidworks" and adapter.tracks_native_specs,
                     "expected a new SolidWorks change")
            name = service._name_of(spec)
            _require(spec == spec.for_ai(), "expected an AI drawing")
            _require(not any(n.casefold() == name.casefold() for n in (*models, *session.restored_native_models))
                     and not any(p.name.casefold().startswith(name.casefold()+".") for p in session.work.iterdir()),
                     "name already in use")
            part = models.get(spec.model)
            receipt = _verified_model(spec.model, models)
            _require(part.kind == "part" and not part.deps and _file(part.file) == session.work / (part.name + ".SLDPRT")
                     and receipt["sha256"] == part.spec_basis_sha256,
                     "expected an unchanged standalone part")
            current_spec = _file(part.file.with_suffix(".spec.json"))
            _require(PartSpec.model_validate_json(current_spec.read_bytes()) == part.spec,
                     "current part spec differs from its registered model")
            old, original, pdf, sidecar, info = _source(session, record, spec, part, name)
            service.drawing_pool.require_document_headroom(adapter, operation="readback")
            _require(service._session() is session and not session.committed, "session changed while waiting")
            _verified_model(spec.model, models, receipt)
            for src in (sidecar, old):
                dest = session.work / src.name
                _require(dest.resolve() == dest, "redirected destination")
                with src.open("rb") as source, dest.open("xb") as out:
                    created.append(dest)
                    shutil.copyfileobj(source, out)
            plan, drawing = created
            _require(_sha256(_file(drawing)) == info["drawing_sha256"] and _same_drawing_spec(plan, spec),
                     "copy mismatch")
            replaced = adapter.retarget(drawing, {}, by_path={original: part.file})
            pending = dict(models)
            restored = BuildResult(_file(drawing), dict(status="ok", errors=[], warnings=[]))
            result = service._build_model(session, target, pending, spec, restored=restored)
            service._check_rebuild(result)
            model = pending[name]
            inputs = service._registered_drawing_inputs(session, adapter, model, pending)
            native = service._verify_working_drawing_lengths(
                session, adapter, model, inputs, capture_revision_content=True, review_annotations=True)
            with TemporaryDirectory(dir=session.out) as folder:
                fresh = Path(folder) / "check.pdf"
                _, printing = service._verify_project_drawing_pdf(
                    session, adapter, model, inputs, {drawing, part.file}, destination=fresh, review_content=True)
                sheet = dict(name=name, file=str(drawing), basis="registered_plan",
                             native=dict(native, status="verified"), pdf=dict(printing, status="verified"))
                current = _sheet_info(sheet, name, fresh, spec, part)
                _require(current["model"] == str(part.file) and current["model_sha256"] == receipt["sha256"]
                         and current["drawing_sha256"] == model.spec_basis_sha256
                         and current["title"] == info["title"], "rebound drawing content or references changed")
                comparison = compare_drawing_pdf(pdf, fresh, solidworks_replay=True)
                _require(_sha256(fresh) == current["pdf_sha256"] and _sha256(_file(pdf)) == info["pdf_sha256"],
                         "print changed during comparison")
            _verified_model(spec.model, models, receipt)
            for path in (current_spec, original.with_suffix(".spec.json")):
                _require(PartSpec.model_validate_json(_file(path).read_bytes()) == part.spec, "part spec changed")
            for path in (plan, sidecar):
                _require(_same_drawing_spec(path, spec), "drawing spec changed")
            _require(service._session() is session and not session.committed and name not in models
                     and _sha256(_file(drawing)) == model.spec_basis_sha256
                     and _sha256(_file(Path(record.file))) == record.sha256
                     and _sha256(_file(old)) == info["drawing_sha256"] and _sha256(_file(original)) == receipt["sha256"],
                     "session or files changed")
            result["restored_from"] = dict(review_sha256=record.sha256, source_drawing_sha256=info["drawing_sha256"],
                                           native_sha256=model.spec_basis_sha256, part_sha256=receipt["sha256"],
                                           references_replaced=replaced, rebuilt=False, comparison=comparison)
            session.log("restore_part_drawing", result["restored_from"], {"name": name, "rules": result["rules"]})
            models[name] = model
            created.clear()
            return result
        except (OSError, ValueError, TypeError, KeyError, IndexError) as exc:
            raise CadError(CHECKS_NOT_PASSED, f"drawing recovery failed: {exc}") from exc
        finally:
            for path in reversed(created):
                path.unlink(missing_ok=True)
