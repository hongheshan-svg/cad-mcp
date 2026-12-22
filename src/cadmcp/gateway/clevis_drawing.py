"""Read-only SW evidence for the trial clevis drawing and its six leaders."""
from collections import Counter
import json
import math
from pathlib import Path

from ..changeset import _sha256
from ..drawing_quality import (OVERALL_BINDINGS, native_drawing_lengths, planned_drawing_lengths,
                               verify_drawing_length_measurements)
from ..pdf_delivery import has_pdf_signature, printed_design_label, verify_planned_notes
from .station_input import _check


def _lengths(ex, views, plan):
    from ..adapters.solidworks.executor import drawing_dimension_id

    planned = planned_drawing_lengths(plan)
    props = ex.model.Extension.CustomPropertyManager("")
    status, raw, value, evaluated, linked = props.Get6(OVERALL_BINDINGS, False)
    _check(status == 2 and raw == value and evaluated and not linked, "unresolved clevis dimensions")
    bindings = json.loads(value)
    _check(set(planned) == set(bindings) == {"overall_x", "overall_y", "overall_z"}
           and all(bindings[k]["view"] == views[d["view"]].Name for k, d in planned.items()),
           "missing or displaced clevis overall dimensions")
    dims = [dict(row, native_id=drawing_dimension_id(row["name"]))
            for view in views.values() for row in ex._native_view_dimensions(view)]
    measured = native_drawing_lengths(planned, dims, overall_bindings=bindings)
    verify_drawing_length_measurements(planned, measured)
    _check(all(abs(d["measured_mm"]-d["planned_mm"]) <= .001 for d in measured),
           "saved clevis dimensions differ from the drawing plan")
    return measured


def _leaders(ex, views, leaders, part):
    from ..adapters.solidworks.executor import view_notes
    from ..adapters.solidworks.hole_note_print import _leader_circle, _matches_rim, _text

    # The two ears can have identical text in the same view. Preserve the
    # multiplicity without assigning either saved note to a guessed ear.
    groups = {}
    for item in leaders:
        groups.setdefault((item["view"], _text(item["text"]).strip()), []).append(item["ref"])
    matched = []
    for role, view in views.items():
        for note in view_notes(ex, view):
            text = _text(note.GetText()).strip()
            refs = groups.get((role, text))
            if not refs:
                continue
            ann = ex._qi(note.GetAnnotation(), "Annotation")
            _check(ex._native_annotation_visible(ann) and ann.GetName() and ann.GetLeaderCount() == 1
                   and len(ex._native_annotation_targets(ann)) == 1
                   and (not ann.Layer or ex.model.GetLayerManager().GetLayer(ann.Layer).Printable),
                   "hidden, dangling or ambiguous clevis leader")
            row = dict(view=view.Name, role=role, name=ann.GetName(), text=text, refs=refs)
            if refs in (["Mounts"], ["Axle"]):
                hole, = (h for h in part.holes if h.name == refs[0])
                is_axle = refs == ["Axle"]
                circle = _leader_circle(ex, ann)
                diameter = hole.drill if is_axle else hole.cbore[0]
                axis = [1., 0., 0.] if is_axle else [0., 0., 1.]
                # The mount symbol represents both bores, but its arrow is
                # registered on a specific opening in the compiled view.
                at = next(item["at_model"] for item in leaders if item["ref"] == refs[0])
                targets = [i for i in hole.instances if math.dist(i.uv, at) <= diameter/2+.001]
                _check(len(targets) == 1 and _matches_rim(circle, dict(
                    center_mm=targets[0].xyz, diameter_mm=diameter, axis=axis)),
                    "clevis hole leader does not point to its opening")
                row["circle"] = circle
            matched.append(row)
    _check(len({(r["view"], r["name"]) for r in matched}) == len(leaders)
           and Counter((r["role"], r["text"]) for r in matched) == {k: len(v) for k, v in groups.items()},
           "missing or duplicated saved clevis leader")
    return matched


def _saved(ex, master, plan, lines, leaders):
    from ..adapters.solidworks import plate_drawing, plate_identity, plate_sections

    _check(ex.model.IsOpenedReadOnly() and not ex.model.GetSaveFlag(),
           "expected a clean read-only clevis drawing")
    _, *views = plate_drawing._native_views(ex)
    standard = [v for v in views if v.Type != 2]
    roles = plate_identity._standard_views(standard)
    _check(len(views) == len(plan.views) == 4 and len(standard) == 3
           and set(roles) == {"top", "right", "iso"}, "unexpected saved clevis projections")
    section, = (v for v in views if v.Type == 2)
    by_name = {v.Name: v for v in standard}
    by_role = {role: by_name[name] for role, (name, _) in roles.items()}
    by_role["front"] = section
    parent, cfg = roles["top"]
    bindings = dict(front=dict(name=section.Name, parent="top", parent_name=parent, configuration=cfg))
    plate_identity._check_views(ex, views, master.file.resolve(), master.spec.part_no, bindings)
    line = plate_sections.verify(ex, views, bindings, lines)["front"]
    found = _leaders(ex, by_role, leaders, master.resolved)
    lengths = _lengths(ex, by_role, plan)
    _check(not ex.model.GetSaveFlag() and not any(v.ReferencedDocument.GetSaveFlag() for v in standard),
           "clevis drawing or master changed during readback")
    return dict(saved_section_line=line, saved_views={k: v.Name for k, v in by_role.items()},
                configuration=cfg, saved_leaders=found, saved_lengths=lengths)


def inspect_drawing(adapter, drawing, master, result) -> dict:
    """Verify the saved part reference, A-A, native annotations and bound PDF evidence."""
    from ..adapters.solidworks import plate_identity, plate_sections

    plan = drawing.resolved
    ops = adapter._drawing_ops(plan, master.file, master.resolved)
    lines = plate_sections.planned(plan, ops)
    export, = (op.args for op in ops if op.op == "export" and op.args["format"] == "pdf")
    leaders = [op.args for op in ops if op.op == "leader_note"]
    refs = {op["ref"] for op in leaders}
    rendered = drawing.extra.get("rendered") or {}
    _check(drawing.spec.model == master.spec.name and export.get("required") and export.get("reopen_saved")
           and not export.get("expected_hole_table") and export.get("expected_notes") == list(plan.notes)
           and set(lines) == {"front"} and lines["front"]["label"] == "A"
           and all(abs(p[1]) <= 1e-6 for p in lines["front"]["span_mm"])
           and {v.type for v in plan.views} == {"top", "right", "front", "iso"}
           and rendered.get("sections") == ["A"] and not rendered.get("operation_failures"),
           "incomplete clevis section or drawing plan")
    _check(refs == {"Mounts", "Axle", "Fork", "EarLeft", "EarRight", "EarTips"}
           and len(leaders) == rendered.get("leaders_attached") == len(refs)
           and all(rendered.get("notes", []).count(k) == 1 for k in refs),
           "incomplete clevis leader creation")
    inspection = result.get("drawing_pdf_inspection") or {}
    pdf = drawing.file.with_suffix(".pdf")
    _check(Path(result.get("drawing_pdf") or "") == pdf == Path(inspection.get("file") or "")
           and not pdf.is_symlink() and has_pdf_signature(pdf) and _sha256(pdf) == inspection.get("sha256"),
           "missing or changed clevis review PDF")
    notes = verify_planned_notes(export["expected_notes"], inspection.get("technical_note_print_checks", ()))
    _check(notes == inspection.get("planned_note_check"), "missing printed clevis review notes")
    cells = inspection.get("title_metadata_print_checks", [])
    plate_identity.check_title(cells, dict(part_no=master.spec.part_no, require_title=True), printed=True)
    _check(all(c.get("page") == 1 and "".join(c.get("printed", "").split())
               == "".join(master.spec.part_no.split()) for c in cells if c["property"] == "PartNo"),
           "incorrect printed clevis drawing number")
    signatures = [c for c in cells if c["property"] in ("DesignedBy", "DrawnBy")]
    _check(signatures and all(c.get("page") == 1 and c.get("status") == "verified"
                              and c.get("native_value") == "AI" and c.get("link") == f'$PRP:"{c["property"]}"'
                              and "".join(c.get("printed", "").split()) == "AI" for c in signatures),
           "missing printed AI signature")
    pending = ["section_pdf_contours_and_hatching", "section_direction", "noncircular_leader_targets",
               "other_leader_print_and_clearance", "ordinate_dimensions_and_printed_values"]
    if not any(c["property"] == "DesignedBy" for c in signatures) and not any(
            printed_design_label(pdf, c) for c in signatures):
        pending.append("design_box_caption")
    sources = {master.file}
    with adapter.project_part_review(drawing.file, sources) as review:
        _check(review is not None, "cannot reopen the saved clevis drawing on the pinned host")
        saved = _saved(review.checked(adapter, drawing.file, sources), master, plan, lines, leaders)
    mount, = (r for r in saved["saved_leaders"] if r["refs"] == ["Mounts"])
    checks = inspection.get("hole_note_print_checks", [])
    _check(len(checks) == 1 and checks[0].get("page") == 1 and checks[0].get("status") == "verified"
           and all(checks[0].get(k) == mount[k] for k in ("name", "view", "text"))
           and checks[0].get("frame_status") != "outside_frame" and checks[0].get("layout_status") != "crossing",
           "missing, displaced or obscured printed counterbore callout")
    if any(checks[0].get(k) != "clear" for k in ("frame_status", "layout_status")):
        pending.append("mount_callout_clearance")
    _check(_sha256(pdf) == inspection["sha256"], "clevis PDF changed during saved drawing review")
    return dict(**saved, signatures=signatures, planned_note_check=notes, pdf_sha256=inspection["sha256"],
                mount_print_check=checks[0], pending=pending, production_release=False)
