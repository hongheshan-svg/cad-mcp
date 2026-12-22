"""Build one mounting coupon in an existing, idle SW 2024 change."""
from pathlib import Path
import re

from ..link_gauge import link_gauge_job
from ..pdf_delivery import printed_design_label
from .checked_build import CheckedBuild
from .drive_project import _json
from . import sw_trial_pair
from .station_input import _check


def _request(queue, change_id, rehearse):
    """prepare has authenticated the queue. Still limit this runner to the exact coupon."""
    _check(isinstance(queue, dict) and re.fullmatch("[0-9a-f]{64}", queue.get("plan_sha256", "")),
           "missing coupon plan digest")
    request = CheckedBuild(change_id=change_id, steps=queue["steps"], dry_run=False, rehearse=rehearse)
    _check([(s.spec.kind, s.spec.name) for s in request.steps] ==
           [("part", "LinkMountGauge"), ("drawing", "LinkMountGauge_Review")],
           "expected just the mounting coupon and its review drawing")
    part = request.steps[0].spec
    p = part.parameters
    _check(set(p) == {"Length", "Width", "Thick", "Pitch", "Bore", "Recess", "SeatDepth"},
           "invalid coupon parameters")
    job = link_gauge_job(part_no=part.part_no, material=part.material, length_mm=p["Length"],
                         width_mm=p["Width"], thickness_mm=p["Thick"], pitch_mm=p["Pitch"],
                         bore_mm=p["Bore"], counterbore_mm=p["Recess"], depth_mm=p["SeatDepth"])
    _check(request.steps == CheckedBuild(change_id=change_id, steps=job["steps"]).steps,
           "coupon geometry, drawing or acceptance expectations changed")
    report = queue.get("preflight") or {}
    docs = report.get("documents", [])
    _check(report.get("status") == "compiled" and report.get("errors") == 0
           and [(d["kind"], d["name"]) for d in docs] == [(s.spec.kind, s.spec.name) for s in request.steps]
           and docs[1].get("designer") == "AI" and docs[1].get("model") == part.name
           and all(docs[1]["operations"].get(k) == 1 for k in ("section_cut", "hole_tags", "hole_table", "export"))
           and _json(docs[1].get("section_scope")) == _json(job["section_scope"]),
           "expected a compiled coupon drawing sectioning both counterbores")
    return request


def _section(ex, master, saved, lines, count):
    """Check the saved section, independently of the operation's creation log."""
    from ..adapters.solidworks import plate_drawing, plate_identity, plate_sections

    _check(ex.model.IsOpenedReadOnly() and not ex.model.GetSaveFlag(),
           "expected a clean, read-only saved coupon drawing")
    sheet, *views = plate_drawing._native_views(ex)
    parents = [v for v in views if v.Name == saved["view"]]
    children = [v for v in views if v.Type == 2]
    _check(len(views) == count and len(parents) == len(children) == 1
           and set(saved["saved_owners"].values()) <= {sheet.Name, saved["view"]},
           "missing section or wrong saved hole label owner")
    parent, child = parents[0], children[0]
    bindings = dict(front=dict(name=child.Name, parent="top", parent_name=parent.Name,
                               configuration=parent.ReferencedConfiguration))
    plate_identity._check_views(ex, views, master.file.resolve(), master.spec.part_no, bindings)
    section = plate_sections.verify(ex, views, bindings, lines)["front"]
    _check(not ex.model.GetSaveFlag() and not parent.ReferencedDocument.GetSaveFlag(),
           "coupon drawing or referenced part changed during section review")
    return section


def _drawing(adapter, drawing, master, result):
    from ..adapters.solidworks import plate_identity, plate_sections

    # The measured template margin can differ from the planning margin.
    ops = adapter._drawing_ops(drawing.resolved, master.file, master.resolved)
    export, = (op.args for op in ops if op.op == "export" and op.args["format"] == "pdf")
    table = export["expected_hole_table"]
    labels = [t["text"] for t in table["tags"]]
    rows = [list(row) for row in table["rows"]]
    rendered = drawing.extra.get("rendered", {})
    inspection = result.get("drawing_pdf_inspection") or {}
    saved = inspection.get("saved_hole_table") or {}
    pdf = inspection.get("hole_table_print") or {}
    tags = pdf.get("view_tags") or {}
    _check(export["reopen_saved"] and rendered.get("sections") == ["A"]
           and len(rows) == 2 and rendered.get("hole_table_rows") == rows
           and saved.get("rows") == 2 and saved.get("verified_labels") == labels and saved.get("view")
           and len(labels) == 3 and set(saved.get("saved_owners", {})) == set(labels),
           "incomplete saved coupon table, hole labels or section")
    _check(pdf.get("status") == "verified" and pdf.get("verified") == 2 and pdf.get("failed_tags") == []
           and tags.get("verified") == 3 and tags.get("failures") == {}
           and set(tags.get("bounds_mm", {})) == set(labels), "missing printed coupon rows or labels")
    notes = inspection.get("planned_note_check") or {}
    _check(notes.get("status") == "verified" and notes.get("page") == 1
           and notes.get("lines") == len(export["expected_notes"]), "missing printed trial restrictions")
    cells = inspection.get("title_metadata_print_checks", [])
    plate_identity.check_title(cells, dict(part_no=master.spec.part_no, require_title=True), printed=True)
    signatures = [c for c in cells if c["property"] in ("DesignedBy", "DrawnBy")]
    _check(signatures and all(c.get("status") == "verified" and c.get("native_value") == "AI"
                              and c.get("page") == 1 and c.get("link") == f'$PRP:"{c["property"]}"'
                              and "".join(c.get("printed", "").split()) == "AI" for c in signatures),
           "missing printed AI signature")
    pending = ["individual_bore_faces", "section_pdf_contours_and_hatching"]
    if not any(c["property"] == "DesignedBy" for c in signatures) and not any(
            printed_design_label(Path(result["drawing_pdf"]), c) for c in signatures):
        pending.append("design_box_caption")
    placement = tags.get("placement_review") or {}
    if placement.get("status") != "no_hit":
        pending.append("hole_tag_clearance")
    lines = plate_sections.planned(drawing.resolved, ops)
    _check(set(lines) == {"front"} and lines["front"]["label"] == "A", "missing planned full section A")
    refs = {master.file}
    with adapter.project_part_review(drawing.file, refs) as review:
        _check(review is not None, "could not reopen saved coupon drawing on the pinned host")
        section = _section(review.checked(adapter, drawing.file, refs), master, saved, lines,
                           len(drawing.resolved.views))
    return dict(saved_section_line=section, saved_hole_table=saved, hole_table_rows=rows,
                hole_table_print=pdf, planned_note_check=notes, signatures=signatures, pending=pending)


def _part(adapter, spec, result, queue):
    p = spec.parameters
    x, y = p["Length"]/2, p["Width"]/2
    bounds = result["measured"].get("bbox_bounds_mm", [])
    _check(len(bounds) == 6 and all(abs(a-b) <= .001 for a, b in zip(
        bounds, [-x, x, -y, y, 0, p["Thick"]])), "incorrect saved coupon extents")
    return dict(saved_bounds_mm=bounds)


def build(service, change_id, pid, rehearse, prepare, verify):
    result = sw_trial_pair.build(service, change_id, pid, rehearse, prepare, verify, validate=_request,
                                 inspect_part=_part, inspect_drawing=_drawing, key="gauge_review")
    return dict(result, gauge_only=True)
