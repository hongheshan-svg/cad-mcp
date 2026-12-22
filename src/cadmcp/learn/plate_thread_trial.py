"""Prepare an isolated editable through-tap hypothesis from paired plate evidence."""
from copy import deepcopy
import math

from ..errors import CadError
from ..ir import DrawingSpec, PartSpec
from ..ir.resolve import resolve_part
from ..plate_layout import _layout
from ..rules import check_part
from .counterbore_symbols import compare_rims, registered_view
from .purchase_leaders import compare_leaders
from .thread_symbols import compare_symbols


def trial_part(draft):
    result = dict(status="hold", native_verified=False, production_release=False, thread_confirmed=False)
    review = draft["source_review"]
    layout = draft.get("layout_check")
    checks = (layout or {}).get("pdf_reference", {})
    if layout and (layout["status"] != "nominal_pattern_match" or checks.get("issues")
                   or checks.get("thread_symbols", {}).get("status") != "candidate_match"):
        return dict(result, reason="reference_conflict")
    if (review.get("title_code_evidence") != "a4_title_cells" or review.get("variants")
            or draft["registration"]["status"] != "unique"
            or set(review["issues"])-{"cell_title_requires_review", "missing_model_name",
                                     "thread_assignment_unresolved"}):
        return dict(result, reason="source_conflict_or_unsupported")
    threads = review["pdf_threads"]
    if len(threads) != 1:
        return dict(result, reason="single_thread_group_required")
    t = threads[0]
    if (t.get("evidence") != "aligned_chinese_through" or t.get("grade") != "6H"
            or not t["thru_marked"] or t["pitch_candidate_mm"] is not None
            or len(t["pilot_groups"]) != 1 or t["pilot_count"] != t["count"]):
        return dict(result, reason="incomplete_through_thread_evidence")
    _, view = registered_view(draft, review)
    if view is None or (review["pdf_seats"] and compare_rims(review, view)["status"] != "candidate_match"):
        return dict(result, reason="view_or_rims_unresolved")

    part, drawing = deepcopy(draft["part"]), deepcopy(draft["drawing"])
    part["name"] += "_TapTrial"
    part["part_no"] = part["name"]
    part["title"] = "贯穿螺纹试算件"
    drawing["model"] = part["name"]
    drawing["title_block"].update(designer="AI", revision="TRIAL")
    props = part["properties"]
    props["CADMCP_REVIEW"] = "hold"
    notes = drawing["notes"]
    for index, note in enumerate(notes):
        if note.startswith("原图标注 "):
            notes[index] = props[f"CADMCP_NOTE_{index}"] = (
                f"试算 {t['count']}×M{t['nominal_mm']:g}-6H 通，粗牙假设，核螺距、加工面和牙深。")
    target = t["pilot_groups"][0]
    for n, feature in enumerate(part["features"], 1):
        if feature["feature"] != "hole":
            continue
        if feature["name"] == target:
            if feature["type"] != "simple" or feature.get("depth") != "through":
                return dict(result, reason="unsupported_pilot")
            feature.update(type="tapped", size=f"M{t['nominal_mm']:g}")
        if "positions" in feature:
            feature["positions"] = [list(p) for p in feature["positions"]]
        for i, pair in enumerate(feature.get("positions", []), 1):
            for j, axis in enumerate("XY"):
                key = f"H{n}P{i}{axis}"
                if isinstance(pair[j], str):
                    continue  # Keep existing parameter expressions and their dependencies.
                if key in part["parameters"] or not isinstance(pair[j], (int, float)):
                    return dict(result, reason="coordinate_parameter_conflict")
                part["parameters"][key] = pair[j]
                pair[j] = key
    try:
        edited = resolve_part(PartSpec.model_validate(part))
        box = edited.bbox
        if box.ymax-box.ymin > box.xmax-box.xmin and drawing.get("orientation", "auto") == "auto":
            drawing["orientation"] = "portrait"
        DrawingSpec.model_validate(drawing)
        _, sites, _ = _layout(edited)
        findings = check_part(edited)
    except (CadError, ValueError, ArithmeticError) as exc:
        return dict(result, reason="invalid_trial", detail=str(exc))
    scale, origin, hits = view
    new = {(s["group"], s["index"]): s for s in sites}
    mapped = {}
    for i, old in hits.items():
        site = new.get((old["group"], old["index"]))
        if site is None or any(site[k] != old[k] for k in ("xy_mm", "drill_mm", "recess_mm", "recess_face")):
            return dict(result, reason="pilot_or_geometry_changed")
        mapped[i] = site
    if len(mapped) != len(sites) or not math.isclose(edited.volume_mm3, draft["volume_mm3"], abs_tol=1e-6):
        return dict(result, reason="geometry_changed")
    trial_view = scale, origin, mapped
    symbols = compare_symbols(edited, review, trial_view)
    leaders = compare_leaders(edited, review, trial_view)
    if symbols["status"] != "candidate_match" or not leaders or any(
            row["status"] != "candidate_match" for row in leaders):
        return dict(result, reason="symbols_or_leaders_unresolved")
    if any(f["severity"] == "error" for f in findings):
        return dict(result, reason="design_rule_error", findings=findings)
    if any(f["rule"] == "R002" for f in findings):
        if len(notes) < 8:
            notes.append("孔边距预筛报警，须复核余壁及载荷。")
        else:
            notes[7] = "孔边距预筛报警，其他差异详见复核记录。"
        props[f"CADMCP_NOTE_{len(notes)-1}"] = notes[-1]
    return dict(result, part=part, drawing=drawing, findings=findings, thread_group=target,
                symbols=symbols, leaders=leaders, volume_mm3=edited.volume_mm3,
                pitch_basis="metric_coarse_trial", source_code=review["title"]["code"])
