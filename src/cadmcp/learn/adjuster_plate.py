"""Recover stock first, then compare the actual relief to the editable job."""
import base64
import hashlib
import math

from ..adjuster_plate import register, stepped_spec, stock_spec, trial_use, with_slot
from ..drawing_scope import spec_digest
from ..ir.resolve import resolve_part
from ..selection_order import screening_only
from ..traverse_trial import _walls
from .adjuster_relief import trial_relief
from .step_pair import _bounds, _read
from .trial_plate import export_plate


def _check(part, raw, matrix, *, include_step=False):
    export = export_plate
    if part.base.profile.shape == "polygon":
        from .stepped_plate import export_stepped_plate

        export = export_stepped_plate
    result = export(resolve_part(part), raw, source_to_part=matrix)
    if not include_step or not result["passed"]:
        result.pop("step_base64")
    if not result["source_checked"]:
        raise ValueError("missing reference for STEP comparison")
    return result


@screening_only
def design_plate(q, load, revised=None):
    raw = load(q.relief.board)
    board = _read(raw)
    bounds = _bounds(board)
    transform = register(bounds)
    measured = None
    if q.stock_kind == "stepped_polygon":
        from .plate_bore_map import plate_bore_map
        from .stepped_plate import perimeter

        measured = plate_bore_map(board)
        stock = stepped_spec(q, transform, measured, *perimeter(board))
    else:
        stock = stock_spec(q, bounds, _walls(board, 2))
    initial = _check(stock, raw, transform)
    report = dict(status="hold", input_sha256=spec_digest(q.model_dump(mode="json")),
                  stock=initial, issues=[], uses=[], native_verified=False, thread_verified=False,
                  assembly_verified=False, strength_verified=False)
    if measured is not None:
        report.update(openings=measured, registered_threads=[t.model_dump(mode="json") for t in q.threads])
    if not initial["passed"]:
        report["issues"].append("unrecovered_stock")
        return report
    relief = trial_relief(q.relief, lambda ref: raw if ref == q.relief.board else load(ref))
    report["relief"] = relief
    selected = next((r for r in relief["candidates"] if r["cutter_mm"] == q.relief.export_cutter_mm), None)
    if not selected or not selected["verified"]:
        report["issues"] = relief["issues"] or (selected and selected["issues"]) or ["no_verified_trial"]
        return report
    payload = selected["trial"]
    modified = base64.b64decode(payload.pop("step_base64"), validate=True)
    if hashlib.sha256(modified).hexdigest() != payload["sha256"]:
        raise ValueError("relief STEP digest mismatch")
    part = with_slot(stock, transform, selected)
    final = report["rebuilt"] = _check(part, modified, transform, include_step=True)
    if not final["passed"] or not math.isclose(initial["volume_mm3"]-final["volume_mm3"],
                                               selected["removed_mm3"], abs_tol=1e-5, rel_tol=1e-8):
        report["issues"].append("relief_geometry_mismatch")
        final.pop("step_base64", None)
        return report
    if revised is not None:
        check = report["revised"] = _check(part, load(revised), None)
        if not check["passed"]:
            report["issues"].append("revised_geometry_mismatch")
            final.pop("step_base64")
            return report
    if measured is not None:
        from ..slot_insets import screen_insets

        report["web_study"] = screen_insets(resolve_part(part))
    use = trial_use(q, part)
    report["uses"] = [dict(source=use.source, quantity=use.quantity, part=part.model_dump(mode="json"),
                           drawing=use.drawing.planning_payload(), issues=[])]
    return report
