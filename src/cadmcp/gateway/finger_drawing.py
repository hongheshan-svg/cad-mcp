"""Cold, read-only evidence for a stepped finger and its two mounting holes."""
from collections import Counter
import math
from pathlib import Path

from ..changeset import _sha256
from ..detailing import VIEW_AXES, plan_part_drawing, vrange
from ..jaw_finger import finger_drawing
from ..pdf_delivery import has_pdf_signature, match_native_notes, printed_design_label, verify_planned_notes
from .clevis_drawing import _leaders, _lengths
from .station_input import _check


def _mounts(ex, top, part):
    from ..adapters.solidworks import pitch_print, plate_drawing as plate, plate_pitch
    from ..adapters.solidworks.hole_note_print import _edge_circle, _matches_rim

    hole, = part.holes
    centers = [list(instance.xyz[:2]) for instance in hole.instances]
    rows = plate._dimensions(ex, top)
    group = dict(ref=hole.name, centers=centers, diameter=hole.drill, prefix="2×", suffix=" 通")
    diameter = plate_pitch._diameter(ex, rows, group)
    callout, = (row for display, row in rows.values() if display is diameter)
    label = pitch_print.saved_label(ex, diameter, hole.name, dict(group, value=hole.drill))
    _check(sum(bool(row and row["kind"] == "diameter") for _, row in rows.values()) == 1,
           "unexpected additional finger diameter")
    targets = ex._native_annotation_targets(diameter.GetAnnotation())
    _check(len(targets) == 1, "ambiguous finger diameter attachment")
    edge = _edge_circle(ex, targets[0])
    _check(any(_matches_rim(edge, dict(center_mm=[*xy, z], axis=[0., 0., 1.], diameter_mm=hole.drill))
               for xy in centers for z in (part.bbox.zmin, part.bbox.zmax)),
           "finger diameter does not reference a mounting hole rim")
    # A sectioned drawing does not have a registered flat-plate recipe.
    # Recover both datum witnesses and all circle witnesses directly from the view.
    coords = [((x, y), hole.drill) for x, y in centers]
    saved = {}
    for orient, axis in zip("hv", VIEW_AXES["top"]):
        i = "hv".index(orient)
        origin = vrange(part.bbox, axis)[0]
        values = [0., *sorted({xy[i]-origin for xy in centers})]
        saved[orient] = []
        for value in values:
            matches = [row for display, row in rows.values()
                       if plate._matches(row, value) and plate._legacy_orientation(ex, display) == orient
                       and plate._hole_ordinate_witness(ex, display.GetAnnotation(), axis, origin, value, coords)]
            _check(len(matches) == 1, f"missing or ambiguous saved finger {orient} ordinate at {value:g} mm")
            saved[orient].append(matches[0])
    _check(sum(bool(row and row["kind"] == "ordinate") for _, row in rows.values()) == 5
           and len({r["name"] for group in saved.values() for r in group}) == 5,
           "unexpected finger ordinate count")
    pitch = saved["h"][2]["value_mm"] - saved["h"][1]["value_mm"]
    _check(abs(pitch-part.parameters["Pitch"]) <= .001, "incorrect finger mounting pitch")
    return dict(saved_mount_diameter=dict(callout, edge=edge, label=dict(label, view=top.Name, name=callout["name"])),
                saved_ordinates=saved, saved_pitch_mm=pitch)


def _titles(cells):
    return Counter(tuple(c.get(k) for k in ("page", "sheet", "name", "property", "link", "native_value"))
                   for c in cells if c["property"] in ("PartNo", "DesignedBy", "DrawnBy"))


def _print_labels(ex, views, lengths, ordinates):
    """Read the actual display baselines while the cold drawing is still open."""
    from ..adapters.solidworks import pitch_print, plate_drawing

    rows = {role: plate_drawing._dimensions(ex, views[role]) for role in ("front", "top")}
    labels = []

    def add(role, name, ref, kind, value):
        display, row = rows[role].get(plate_drawing._key(name), (None, None))
        _check(row and row["name"] == name and row["view"] == views[role].Name and row["kind"] == kind
               and row["nominal"] and row["associative"] and abs(row["value_mm"]-value) <= .000001,
               f"{ref}: finger dimension changed before measuring displayed text")
        label = pitch_print.saved_label(ex, display, ref, dict(prefix="", suffix="", value=value))
        labels.append(dict(label, view=row["view"], name=name, value_mm=value))

    for length in lengths:
        add(length["planned_view"], length["native_name"], length["ref"], "linear", length["measured_mm"])
    for orient, group in ordinates.items():
        axis = "x" if orient == "h" else "y"
        for index, row in enumerate(group):
            add("top", row["name"], f"ord:top.{axis}{index}", "ordinate", row["value_mm"])
    return labels


def _step(ex, top, part, leader):
    """Measure the two transverse shoulders and resolve the actual leader in part coordinates."""
    from ..adapters.solidworks.executor import view_notes
    from ..adapters.solidworks.part_drawing_geometry import model_line_endpoints_mm

    model = ex._qi(top.ReferencedDocument, "ModelDoc2")
    bodies = ex._qi(model, "PartDoc").GetBodies2(ex._k("swSolidBody", 0), False) or ()
    _check(len(bodies) == 1, "expected one saved finger solid")
    p = part.parameters
    x, y = p["Transition"], p["Width"]/2
    edges = []
    for raw in ex._qi(bodies[0], "Body2").GetEdges() or ():
        curve = ex._qi(ex._qi(raw, "Edge").GetCurve(), "Curve")
        if curve is not None and curve.IsLine():
            edges.append(model_line_endpoints_mm(ex, raw))

    def across(at, z):
        matches = [ends for ends in edges
                   if all(math.dist(pt, (at, side, z)) <= .001
                          for pt, side in zip(sorted(ends, key=lambda pt: pt[1]), (-y, y)))]
        _check(len(matches) == 1, f"missing or ambiguous finger edge at X={at:g}, Z={z:g}")
        return [sum(pair)/2 for pair in zip(*matches[0])]

    nose = across(-p["Nose"], 0.)
    low, high = across(x, p["Tip"]), across(x, p["Root"])
    length, tip, depth = low[0]-nose[0], low[2]-nose[2], high[2]-low[2]
    _check(abs(length-p["Nose"]-x) <= .001 and abs(tip-p["Tip"]) <= .001
           and abs(depth-p["Root"]+p["Tip"]) <= .001 and depth > 0,
           "saved finger step differs from its dimensions")
    evidence = dict(nose_mm=nose, low_mm=low, high_mm=high, step_from_nose_mm=length,
                    tip_thickness_mm=tip, depth_mm=depth)
    ann, = (a for note in view_notes(ex, top)
            if (a := ex._qi(note.GetAnnotation(), "Annotation")).GetName() == leader["name"])
    kinds = tuple(ex._annotation_entity_types(ann))
    _check(not kinds or kinds == (ex._k("swSelEDGES", 1),), "finger step leader must refer to an edge")
    target, = ex._native_annotation_targets(ann)
    # A drawing-context vertex need not be expressed in part coordinates.
    # Leave the correspondence unverified when the source edge is unavailable.
    corresponding = getattr(model.Extension, "GetCorresponding2", None)
    mapped = corresponding(target) if callable(corresponding) else None
    if mapped is not None:
        ends = model_line_endpoints_mm(ex, mapped)
        _check(any(all(math.dist(a, b) <= .001 for a, b in zip(ends, order))
                   for edge in edges for order in (edge, edge[::-1]))
               and any(math.dist(pt, (x, y, z)) <= .001 for pt in ends for z in (p["Tip"], p["Root"])),
               "finger step callout attached to a different edge")
        # The projected corner is shared by longitudinal stock edges. They
        # touch the shoulder but do not independently identify its wall.
        if all(abs(pt[0]-x) <= .001 for pt in ends):
            evidence["leader_edge_mm"] = ends
        else:
            evidence["adjacent_edge_mm"] = ends
    return evidence


def _projection(ex, section, plan, step):
    """Test the child view directly. A reversal flag alone has no absolute direction."""
    from ..adapters.solidworks.part_drawing_geometry import project_model_points_mm

    if getattr(section, "ModelToViewTransform", None) is None:
        return None
    scale, = (v.scale for v in plan.views if v.type == "front")
    a, b, c = project_model_points_mm(ex, section, [step[k] for k in ("nose_mm", "low_mm", "high_mm")])
    _check(math.dist((b[0]-a[0], b[1]-a[1]),
                     (scale*step["step_from_nose_mm"], scale*step["tip_thickness_mm"])) <= .002
           and math.dist((c[0]-b[0], c[1]-b[1]), (0., scale*step["depth_mm"])) <= .002,
           "incorrect finger section orientation or scale")
    return dict(nose_mm=a, low_mm=b, high_mm=c, scale=scale)


def _saved(ex, master, plan, lines, leaders, cells):
    from ..adapters.solidworks import plate_drawing, plate_identity, plate_sections

    _check(ex.model.IsOpenedReadOnly() and not ex.model.GetSaveFlag(),
           "expected a clean read-only finger drawing")
    _, *views = plate_drawing._native_views(ex)
    standard = [v for v in views if v.Type != 2]
    roles = plate_identity._standard_views(standard)
    _check(len(views) == 3 and len(standard) == 2 and set(roles) == {"top", "iso"},
           "unexpected saved finger projections")
    section, = (v for v in views if v.Type == 2)
    by_name = {v.Name: v for v in standard}
    by_role = {role: by_name[name] for role, (name, _) in roles.items()}
    by_role["front"] = section
    parent, cfg = roles["top"]
    bindings = dict(front=dict(name=section.Name, parent="top", parent_name=parent, configuration=cfg))
    plate_identity._check_views(ex, views, master.file.resolve(), master.spec.part_no, bindings)
    line = plate_sections.verify(ex, views, bindings, lines)["front"]
    found = _leaders(ex, by_role, leaders, master.resolved)
    step = _step(ex, by_role["top"], master.resolved, found[0])
    projection = _projection(ex, section, plan, step)
    lengths = _lengths(ex, by_role, plan)
    mounts = _mounts(ex, by_role["top"], master.resolved)
    labels = _print_labels(ex, by_role, lengths, mounts["saved_ordinates"])
    match_native_notes(plan.notes, ex.drawing_technical_notes())
    _check(_titles(ex.drawing_title_metadata_cells()) == _titles(cells),
           "saved finger title cells do not match the print")
    _check(not ex.model.GetSaveFlag() and not any(v.ReferencedDocument.GetSaveFlag() for v in standard),
           "finger drawing or master changed during readback")
    saved = dict(saved_section_line=line, saved_views={k: v.Name for k, v in by_role.items()},
                 configuration=cfg, saved_leaders=found, saved_lengths=lengths, saved_step=step,
                 saved_section_projection=projection, **mounts)
    return saved, labels


def inspect_drawing(adapter, drawing, master, result) -> dict:
    """Require saved native evidence separately from the PDF checks issued during export."""
    from ..adapters.solidworks import pitch_print, plate_identity, plate_sections
    from .finger_print import verify_mount_print

    plan = drawing.resolved
    nominal = finger_drawing(master.spec)
    expected = plan_part_drawing(nominal, master.resolved, frame_left_mm=plan.frame_left_mm)
    _check(drawing.spec == nominal and plan.notes == expected.notes,
           "incorrect finger review specification or parameterized notes")
    ops = adapter._drawing_ops(plan, master.file, master.resolved)
    lines = plate_sections.planned(plan, ops)
    export, = (op.args for op in ops if op.op == "export" and op.args["format"] == "pdf")
    leaders = [op.args for op in ops if op.op == "leader_note"]
    rendered = drawing.extra.get("rendered") or {}
    _check(export.get("required") and export.get("reopen_saved") and export.get("expected_notes") == list(plan.notes)
           and set(lines) == {"front"} and lines["front"]["label"] == "A"
           and all(abs(p[1]) <= 1e-6 for p in lines["front"]["span_mm"])
           and {v.type for v in plan.views} == {"top", "front", "iso"}
           and rendered.get("sections") == ["A"] and not rendered.get("operation_failures"),
           "incomplete finger section or drawing plan")
    callout, = (d for d in expected.dims if d.ref == "Step" and d.kind == "callout")
    _check([item["ref"] for item in leaders] == ["Step"] and rendered.get("leaders_attached") == 1
           and leaders[0]["view"] == "top" and leaders[0]["text"] == callout.text
           and math.dist(leaders[0]["at_model"], callout.at) <= .001
           and rendered.get("notes", []).count("Step") == 1, "incomplete finger step callout")
    inspection = result.get("drawing_pdf_inspection") or {}
    pdf = drawing.file.with_suffix(".pdf")

    def check_files():
        _check(all(not m.file.is_symlink() and m.file.is_file() and _sha256(m.file) == m.spec_basis_sha256
                   for m in (master, drawing)), "missing or changed native finger pair")
        _check(Path(result.get("drawing_pdf") or "") == pdf == Path(inspection.get("file") or "")
               and not pdf.is_symlink() and has_pdf_signature(pdf) and _sha256(pdf) == inspection.get("sha256"),
               "missing or changed finger review PDF")

    check_files()
    notes = verify_planned_notes(plan.notes, inspection.get("technical_note_print_checks", ()))
    _check(notes == inspection.get("planned_note_check"), "missing printed finger review notes")
    cells = inspection.get("title_metadata_print_checks", [])
    plate_identity.check_title(cells, dict(part_no=master.spec.part_no, require_title=True), printed=True)
    _check(all(c.get("page") == 1 and "".join(c.get("printed", "").split())
               == "".join(master.spec.part_no.split()) for c in cells if c["property"] == "PartNo"),
           "incorrect printed finger drawing number")
    signatures = [c for c in cells if c["property"] in ("DesignedBy", "DrawnBy")]
    _check(signatures and all(c.get("page") == 1 and c.get("status") == "verified"
                              and c.get("native_value") == "AI" and c.get("link") == f'$PRP:"{c["property"]}"'
                              and "".join(c.get("printed", "").split()) == "AI" for c in signatures),
           "missing printed AI signature")
    pending = ["section_pdf_contours_and_hatching", "step_leader_arrow_and_print", "dimension_clearance"]
    if not any(c["property"] == "DesignedBy" for c in signatures) and not any(
            printed_design_label(pdf, c) for c in signatures):
        pending.append("design_box_caption")
    sources = {master.file}
    with adapter.project_part_review(drawing.file, sources) as review:
        _check(review is not None, "cannot reopen the saved finger drawing on the pinned host")
        saved, labels = _saved(review.checked(adapter, drawing.file, sources), master, plan, lines, leaders, cells)
    if saved["saved_section_projection"] is None:
        pending.append("section_direction")
    if "leader_edge_mm" not in saved["saved_step"]:
        pending.append("step_leader_target")
    check_files()
    # One pass prevents the two origin marks or equal numbers in different
    # projections from sharing a single set of PDF glyphs.
    readings = pitch_print.verify_print(pdf, labels, inspection["sha256"])
    _check(len(readings) == len(labels) == 8 and all(
        row.get("status") == "verified" and row.get("printed") == label["text"]
        and all(row.get(k) == v for k, v in label.items()) for row, label in zip(readings, labels)),
        "incomplete finger dimension print evidence")
    mount = verify_mount_print(pdf, saved["saved_mount_diameter"]["label"], inspection["sha256"])
    check_files()
    return dict(**saved, mount_print_check=mount, signatures=signatures, planned_note_check=notes,
                pdf_sha256=inspection["sha256"], dimension_print_checks=readings, pending=pending,
                production_release=False)
