"""Translate the shared drawing plan and verify the native NX annotations."""
from __future__ import annotations

import re
from math import isclose, isfinite
from pathlib import Path
from xml.etree import ElementTree as ET

from ...detailing import (BOM_COLS, REV_COLUMNS, VIEW_AXES, bom_display, continuous_shaft_axis_layout, dim_text_pos, notes_origin,
                          revision_rows, revision_table_origin, vc)
from ...errors import CAPABILITY_UNSUPPORTED, NATIVE_ERROR, CadError
from .broken_view import add_shaft_breaks, check_broken_view, read_shaft_breaks, shaft_break_witnesses, shaft_breaks_match
from .fit import fit_xml, native_fit, native_fit_matches, shaft_fit, shaft_fit_requirements
from .shaft import read_shaft, shaft_drawing_bore


_SHAFT_DIMENSION = re.compile(r"step\d+_(?:len|dia)\Z")
_BORE_DIMENSION = "bore0_dia"


def _values(values):
    return " ".join(map(str, values))


def compile_drawing(plan, model, model_file, version):
    shaft = plan.layout == "shaft" and plan.model_kind == "part"
    sections = [v for v in plan.views if v.full_section]
    bored_shaft = shaft and len(model.shaft_bores) == 1 and model.shaft_bores[0]["through"] and not model.shaft_bores[0]["kw"]
    kinds = {"linear", "diameter"} if shaft else {"linear", "ordinate", "callout"}
    if (plan.model_kind not in {"part", "assembly"} or plan.layout not in {"standard", "shaft"} or not plan.views
            or plan.sections or plan.asm_section or plan.hole_table or plan.axes
            or any(v.type not in {*VIEW_AXES, "iso"} or (v.breaks and not shaft) or v.detail or v.local_sections for v in plan.views)
            or any(d.kind not in kinds for d in plan.dims)):
        raise CadError(CAPABILITY_UNSUPPORTED, "NX supports standard plate, straight shaft and arrangement drawings")
    if sections and (not bored_shaft or [v.type for v in sections] != ["front"]):
        raise CadError(CAPABILITY_UNSUPPORTED, "NX longitudinal section needs a shaft with one plain concentric through bore")
    if sections and sections[0].breaks:
        raise CadError(CAPABILITY_UNSUPPORTED, "NX longitudinal shaft sections need an unbroken view", hint="指定 broken_view=false 画全长")
    if plan.layout == "shaft" and (not shaft or [v.type for v in plan.views] != ["front"]
            or bool(model.shaft_bores) != bool(sections)
            or any(d.ref != "overall_z" and not _SHAFT_DIMENSION.fullmatch(d.ref)
                   and not (sections and d.ref == _BORE_DIMENSION) for d in plan.dims)
            or model.datums or model.geotols or model.roughness
            or any(isclose(a[1], b[1], rel_tol=0, abs_tol=0.002) for a, b in zip(model.shaft_steps, model.shaft_steps[1:]))):
        raise CadError(CAPABILITY_UNSUPPORTED, "NX shaft drawings need visible shoulders and supported shaft dimensions")
    label_y, shift = {}, 0.0
    if shaft and plan.shaft_axis:
        layout = continuous_shaft_axis_layout(plan, model)
        if layout is None:
            raise CadError(CAPABILITY_UNSUPPORTED, "NX could not fit the shaft dimensions around its continuous centerline",
                           hint="尝试更大图幅")
        label_y, shift = layout
    if any(not row["instances"] or row["qty"] != len(row["instances"]) or row.get("standard")
           or bom_display(row)[4] != (row.get("material") or "") for row in plan.bom):
        raise CadError(CAPABILITY_UNSUPPORTED, "NX parts lists require model-backed rows with part number, title and material attributes")
    if plan.balloons and plan.views[0].type not in VIEW_AXES:
        raise CadError(CAPABILITY_UNSUPPORTED, "NX needs an orthographic primary view for assembly balloons")

    b = model.bbox
    midpoint = tuple((getattr(b, f"{axis}min") + getattr(b, f"{axis}max")) / 2 for axis in "xyz")
    request = ET.Element("build_drawing", source=str(model_file), package=str(model_file.parent), version=version,
                         part_no=plan.title_block["part_no"], title=plan.title_block["name"], sheet=plan.sheet,
                         size=_values(plan.sheet_size), scale=str(plan.scale), projection=plan.projection, midpoint=_values(midpoint))
    views = {v.type: v for v in plan.views}
    for view in plan.views:
        x, y = view.origin_on_sheet
        entry = ET.SubElement(request, "view", kind=view.type, origin=_values((x, y - shift)), scale=str(view.scale),
                             axes="z -y" if shaft else " ".join(VIEW_AXES.get(view.type, ())),
                             **({"model_view": "Right", "shaft": "true"} if shaft else {}))
        if view.breaks:
            add_shaft_breaks(entry, view, model)
        if view.full_section:
            # Leave model-space room for native edits. Readback still checks the new full length.
            extra = max(0.0, 10 * view.scale - 3)
            boundary = [(px + (-extra if px < x else extra), py - shift + (-extra if py < y else extra))
                        for px, py in view.full_section["boundary"]]
            section = ET.SubElement(entry, "shaft_section", floor=_values(view.full_section["cut_points"][0]))
            for point in boundary:
                ET.SubElement(section, "corner", point=_values(point))
    if shaft:
        ET.SubElement(request, "centerline", name="shaft_axis", view="front", axial_bounds=_values((b.zmin, b.zmax)),
                      extension=str(3 * plan.views[0].scale))
    if plan.bom:
        width = sum(width for _, width in BOM_COLS)
        _, notes_y = notes_origin(plan)
        bottom = max(73, notes_y + 5 * len(plan.notes) + 5)
        origin = plan.sheet_size[0] - 5 - width, bottom
        if origin[0] < 5 or bottom + 7 * (len(plan.bom) + 1) > plan.sheet_size[1] - 5:
            raise CadError(CAPABILITY_UNSUPPORTED, "NX parts list does not fit on the planned drawing sheet")
        table = ET.SubElement(request, "bom", origin=_values(origin))
        for label, width in BOM_COLS:
            ET.SubElement(table, "column", label=label, width=str(width))
        for row in sorted(plan.bom, key=lambda row: row["item"]):
            values = dict(zip(("item", "part_no", "title", "qty", "material"), map(str, bom_display(row))))
            entry = ET.SubElement(table, "row", **values)
            for instance in row["instances"]:
                ET.SubElement(entry, "component", instance=instance)
    for balloon in plan.balloons:
        ET.SubElement(request, "balloon", item=str(balloon["item"]), instance=balloon["instance"],
                      part_no=balloon["part_no"], anchor=_values(balloon["anchor"]),
                      origin=_values(balloon["pos"]), view=plan.views[0].type)

    expected = {}
    for dim in plan.dims:
        extra = dim.extra or {}
        fields = {"view": dim.view, "ref": dim.ref}
        fit = None
        if dim.kind in {"linear", "diameter"} and extra.get("sheet_pts") and dim_text_pos(extra) is not None:
            kind, value = dim.kind, dim.value
            x, y = dim_text_pos(extra)
            points = extra["sheet_pts"]
            if views[dim.view].breaks:
                points = shaft_break_witnesses(dim, views[dim.view], model, points)
            first, second = ((_x, _y - shift) for _x, _y in points)
            fields.update(origin=_values((x, label_y.get(dim.ref, y) - shift)), axis=extra["orient"],
                          first=_values(first), second=_values(second),
                          pitch=str(bool(extra.get("pitch"))).lower())
            if shaft and kind == "diameter":
                fields.update(prefix="<O>", shaft_diameter="true")
                bore = dim.ref == _BORE_DIMENSION
                if bore:
                    fields["section_edge"] = "true"
                if fit_spec := extra.get("fit"):
                    fit = shaft_fit(fit_spec["code"], fit_spec["show_deviations"], value, bore=bore)
                    fields["suffix"] = fit["code"]
            if shaft and extra.get("reference"):
                fields.update(prefix="(", suffix=")")
        elif dim.kind == "ordinate" and dim.at is not None and "ordinate_datum_corner" in extra and dim_text_pos(extra) is not None:
            kind, value = "ordinate", dim.value
            fields.update(origin=_values(dim_text_pos(extra)), axis=extra["orient"],
                          datum=_values(extra["ordinate_datum_corner"]), point=_values(_sheet_point(views[dim.view], midpoint, dim.at)),
                          arc=str(bool(extra.get("ordinate_arc"))).lower())
        elif dim.kind == "callout" and extra.get("through_diameter") and dim.at is not None:
            hole = extra["through_diameter"]
            kind, value = "diameter", hole["mm"]
            fields.update(origin=_values(extra["label"]["text_at"]), point=_values(_sheet_point(views[dim.view], midpoint, dim.at)),
                          prefix=f"{hole['count']}×" if hole["count"] > 1 else "", suffix=" 通")
        else:
            raise CadError(CAPABILITY_UNSUPPORTED, f"NX cannot translate planned drawing annotation {dim.ref}")
        annotation = ET.SubElement(request, "dimension", kind=kind, **fields)
        if kind == "ordinate" and fields["arc"] == "true" and dim.view in {"top", "bottom"} and plan.model_kind == "part":
            binding = _plate_ordinate(model, dim, fields["axis"])
            if binding is not None:
                members, point = binding
                annotation.set("plate_ordinate", members)
                annotation.set("model_point", _values(point))
        if fit:
            fit_xml(annotation, "fit", fit)
        expected[dim.ref] = (kind, dim.view, value)

    tb = plan.title_block
    title = [tb["name"], f"图号 {tb['part_no']}    比例 {tb['scale']}    {tb['projection']}",
             f"材料 {tb['material']}    {tb['sheet']}",
             f"设计 {tb['designer']}    校对 {tb['checker']}    审核 {tb['approver']}    {tb['date']}"]
    if tb.get("revision"):
        title.append(f"版本 {tb['revision']}")
    _note(request, "title", (plan.sheet_size[0] - 175, 48), title)
    x, y = notes_origin(plan)
    notes = list(plan.notes)
    if tb.get("surface_finish"):
        notes.insert(0, f"其余表面 {tb['surface_finish']}")
    if notes:
        _note(request, "requirements", (x, y + 5 * (len(notes) - 1)), notes)
    revisions = revision_rows(plan)
    if revisions:
        _add_revision_table(request, plan, revisions)
    return request, expected, {v.type for v in plan.views}, len(revisions)


def _sheet_point(view, midpoint, position):
    model_center = [vc(midpoint, axis) for axis in VIEW_AXES[view.type]]
    return [origin + (value - mid) * view.scale for origin, value, mid in zip(view.origin_on_sheet, position, model_center)]


def _plate_ordinate(model, dim, orient):
    axes = VIEW_AXES[dim.view]
    index = int(orient == "v")
    axis = axes[index]
    centers = [(f"Hole_{group_index}_{hole_index}", tuple(vc(hole.xyz, ax) for ax in axes), hole.xyz)
               for group_index, group in enumerate(model.holes, 1) for hole_index, hole in enumerate(group.instances, 1)]
    point = next((xyz for _, center, xyz in centers if all(isclose(a, b, rel_tol=0, abs_tol=0.002)
                                                        for a, b in zip(center, dim.at))), None)
    if point is None:
        return None
    coordinate = dim.at[index]
    members = [name for name, projected, _ in centers if isclose(projected[index], coordinate, rel_tol=0, abs_tol=0.002)]
    return _values((axis, coordinate - dim.value, *members)), point


def _note(request, kind, origin, lines):
    note = ET.SubElement(request, "note", kind=kind, origin=_values(origin))
    for line in lines:
        ET.SubElement(note, "line").text = line


def _add_revision_table(request, plan, revisions):
    table = ET.SubElement(request, "revision_table", origin=_values(revision_table_origin(plan)))
    for label, width in REV_COLUMNS:
        ET.SubElement(table, "column", label=label, width=str(width))
    for revision in revisions:
        row = ET.SubElement(table, "row")
        for key in ("rev", "description", "date", "by"):
            ET.SubElement(row, "cell").text = revision.get(key, "").replace("\r\n", "\n")


def _lines(note):
    return [line.text or "" for line in note.findall("line")]


def _title_note(result):
    title = result.findall("note[@kind='title']")
    if len(title) != 1 or not title[0].get("id"):
        raise CadError(NATIVE_ERROR, "NX release needs one identifiable native title note")
    return title[0]


def compile_plate_drawing_revision(staged, previous, plan, model, source, version):
    drawing, expected, views, revisions = compile_drawing(plan, model, source, version)
    new = drawing.findall("dimension[@plate_ordinate]")
    old = previous.findall("dimension[@plate_ordinate]")
    current = {row.get("kind") for row in previous.findall("view")}
    old_ordinate_views = {row.get("view") for row in old}
    new_ordinate_views = {row.get("view") for row in new}
    if old_ordinate_views != new_ordinate_views or current != views:
        raise CadError(CAPABILITY_UNSUPPORTED, "NX plate revision requires existing managed ordinates and unchanged drawing views",
                       hint=f"views {sorted(current)} → {sorted(views)}, ordinate views {sorted(old_ordinate_views)} → {sorted(new_ordinate_views)}")
    request = ET.Element("revise_plate_drawing", source=str(staged), master=str(source))
    for row in new:
        row.set("nominal", str(expected[row.attrib["ref"]][2]))
        request.append(row)
    return request, (source, expected, views, revisions, drawing)


def check_plate_drawing_revision(before, after, drawing):
    report = check_drawing(after, *drawing, preserve_text=True)
    planned = drawing[-1]
    if {row.attrib["ref"]: row.attrib["plate_ordinate"] for row in planned.findall("dimension[@plate_ordinate]")} != {
            row.attrib["ref"]: row.attrib["plate_ordinate"] for row in after.findall("dimension[@plate_ordinate]")}:
        raise CadError(NATIVE_ERROR, "NX plate revision did not retain all planned hole coordinate associations")

    def unchanged(result):
        ordinates = {row.get("id") for row in result.findall("dimension[@plate_ordinate]")}
        plain = {row.get("id") for row in result.findall("dimension") if row.get("id") not in ordinates}
        # Native dimensions outside the plan are user-authored. Keep their identity and position.
        manual = [row for row in result.findall("native_dimension") if row.get("id") not in ordinates | plain]
        managed = [row for row in result.findall("dimension") if row.get("id") in plain]
        other = [row for tag in ("note", "view", "native_table", "revision_table") for row in result.findall(tag)]
        return sorted(ET.tostring(row, encoding="unicode") for row in [*manual, *managed, *other])

    if unchanged(before) != unchanged(after):
        raise CadError(NATIVE_ERROR, "NX plate revision changed existing drawing annotations outside the hole coordinates")
    return report


def compile_release_stamp(plan, path, original):
    request = ET.Element("stamp_drawing", source=str(path), legacy_heading="更改记录")
    title = _title_note(original)
    lines = _lines(title)
    version = f"版本 {plan.title_block['revision']}"
    positions = [i for i, line in enumerate(lines) if i >= 4 and line.startswith("版本 ")]
    if len(positions) > 1:
        raise CadError(NATIVE_ERROR, "NX title note has multiple revision lines")
    if positions:
        lines[positions[0]] = version
    else:
        lines.append(version)
    if designer := plan.title_block.get("designer"):
        blank_designer = "设计     校对 "
        if len(lines) >= 4 and lines[3].startswith(blank_designer):
            lines[3] = f"设计 {designer}    校对 {lines[3][len(blank_designer):]}"
    update = ET.SubElement(request, "title", id=title.attrib["id"])
    for line in lines:
        ET.SubElement(update, "line").text = line
    _add_revision_table(request, plan, revision_rows(plan))
    return request


def _revision_matrix(table, *, evaluated=False):
    if table is None:
        return []
    requested = table.find("column") is not None

    def cells(row):
        if row is None:
            return []
        return [(cell.text or "") if requested else cell.findtext("displayed" if evaluated else "raw", default="")
                for cell in row.findall("cell")]

    if requested:
        header = [column.attrib["label"] for column in table.findall("column")]
    else:
        header = cells(table.find("header"))
    return [header, *(cells(row) for row in table.findall("row"))]


def check_revision_table(result, request):
    expected = _revision_matrix(request.find("revision_table"))
    tables = result.findall("revision_table")
    actual = tables[0] if len(tables) == 1 else None
    if (len(tables) != int(bool(expected)) or actual is not None
            and (not actual.get("id") or _revision_matrix(actual) != expected
                 or _revision_matrix(actual, evaluated=True) != expected or not _editable_revision_table(actual))):
        raise CadError(NATIVE_ERROR, "NX native revision table contents did not persist")


def _editable_revision_table(table):
    if table is None:
        return False
    cells = table.findall("./*/cell")
    return bool(cells) and all(cell.get("editable") == "true" for cell in cells)


def verify_release_stamp(original, saved, request):
    check_revision_table(saved, request)
    title = _title_note(saved)
    expected = request.find("title")
    if title.get("id") != expected.get("id") or _lines(title) != _lines(expected):
        raise CadError(NATIVE_ERROR, "NX native title revision did not persist")
    old_table = original.find("revision_table")
    if old_table is not None:
        new_table = saved.find("revision_table")
        if any(old_table.get(key) != new_table.get(key) for key in ("id", "origin")):
            raise CadError(NATIVE_ERROR, "NX replaced or moved the existing revision table")
    if saved.find("note[@kind='revisions']") is not None:
        raise CadError(NATIVE_ERROR, "NX retained a superseded revision note")

    def content(result):
        drawing = read_drawing(result)
        for key in ("notes", "note_details", "revision", "revision_rows", "revision_table", "revision_table_editable"):
            drawing.pop(key)
        notes = sorted((note.get("id", ""), note.get("kind", ""), note.get("origin", ""),
                        [] if note.get("kind") == "title" else _lines(note))
                       for note in result.findall("note") if note.get("kind") != "revisions")
        objects = sorted((node.tag, sorted(node.attrib.items())) for tag in ("view", "native_dimension", "native_table", "component")
                         for node in result.findall(tag))
        return drawing, notes, objects

    if content(original) != content(saved):
        raise CadError(NATIVE_ERROR, "NX lost or changed existing drawing annotations or references while stamping")


def _read_shaft_sections(result):
    try:
        sections = [{"view": node.attrib["view"], "offset_mm": float(node.attrib["offset"]),
                     "hatched": node.get("hatched") == "true", "through_model": node.get("through_model") == "true",
                     "walls": [{"height_mm": float(edge.attrib["height"]),
                                "axial_bounds_mm": [float(n) for n in edge.attrib["axial_bounds"].split()]}
                               for edge in node.findall("wall")]}
                    for node in result.findall("shaft_section")]
        for section in sections:
            if not isfinite(section["offset_mm"]) or any(
                    len(wall["axial_bounds_mm"]) != 2 or not all(isfinite(n) for n in (wall["height_mm"], *wall["axial_bounds_mm"]))
                    or wall["axial_bounds_mm"][0] >= wall["axial_bounds_mm"][1] for wall in section["walls"]):
                raise ValueError("invalid section geometry")
    except (KeyError, ValueError) as exc:
        raise CadError(NATIVE_ERROR, "NX returned invalid shaft section geometry") from exc
    return sections


def _section_matches(sections, bore, bounds):
    if bore is None:
        return not sections
    if len(sections) != 1:
        return False
    section = sections[0]
    tolerance = 0.025
    if (section["view"] != "front" or abs(section["offset_mm"]) > tolerance
            or not section["hatched"] or section["through_model"]):
        return False
    for height in (-bore / 2, bore / 2):
        intervals = sorted(wall["axial_bounds_mm"] for wall in section["walls"]
                           if abs(wall["height_mm"] - height) <= tolerance)
        end = bounds[0]
        for start, finish in intervals:
            if start > end + tolerance or start < bounds[0] - tolerance or finish > bounds[1] + tolerance:
                return False
            end = max(end, finish)
        if end < bounds[1] - tolerance:
            return False
    return True


def _shaft_geometry_errors(result, dimensions, centerlines, broken_views, sections):
    if result.get("shaft") != "true":
        return len(centerlines) + len(broken_views) + len(sections)
    model = result.find("shaft_model")
    steps = read_shaft(model)["shaft_steps"] if model is not None else []
    if (not steps or [step["index"] for step in steps] != list(range(1, len(steps) + 1))
            or any(isclose(a["diameter_mm"], b["diameter_mm"], rel_tol=0, abs_tol=0.002) for a, b in zip(steps, steps[1:]))):
        return 1
    axis = [steps[0]["axial_bounds_mm"][0], steps[-1]["axial_bounds_mm"][1]]
    values = {f"step{step['index'] - 1}_{suffix}": (kind, step[key]) for step in steps
              for suffix, kind, key in (("len", "linear", "length_mm"), ("dia", "diameter", "diameter_mm"))}
    values["overall_z"] = ("linear", axis[1] - axis[0])
    bore = shaft_drawing_bore(model, axis)
    if bore is not None:
        values[_BORE_DIMENSION] = ("diameter", bore)
    refs = result.get("shaft_dimensions", "").split()
    reference_dimensions = set(result.get("shaft_reference_dimensions", "").split())
    measured = {dim["name"]: dim for dim in dimensions}
    if sorted(refs) != sorted(measured) or len(measured) != len(dimensions):
        return 1
    try:
        fits = shaft_fit_requirements(result, steps, bore)
    except CadError:
        return 1
    if not fits.keys() <= measured.keys():
        return 1
    errors = int(not shaft_breaks_match(result, broken_views, steps)) + int(not _section_matches(sections, bore, axis))
    for ref, dim in measured.items():
        labels = ("(", ")") if ref in reference_dimensions else ("<O>" if dim["kind"] == "diameter" else "", "")
        fit = fits.get(ref)
        if fit is not None:
            labels = ("<O>", fit[1]["code"])
        if (ref not in values or dim["kind"] != values[ref][0] or dim["view"] != "front"
                or not isclose(dim["value_mm"], values[ref][1], rel_tol=0, abs_tol=0.025)
                or (dim.get("prefix", ""), dim.get("suffix", "")) != labels
                or (not native_fit_matches(fit[1], dim.get("fit")) if fit else "fit" in dim)):
            errors += 1
        if ref == _BORE_DIMENSION and bore is not None:
            walls = dim.get("section_wall_heights_mm", [])
            if len(walls) != 2 or not all(isclose(a, b, rel_tol=0, abs_tol=0.025) for a, b in zip(walls, (-bore / 2, bore / 2))):
                errors += 1
    if len(centerlines) != 1:
        return errors + 1
    line = centerlines[0]
    if (line["name"] != "shaft_axis" or line["view"] != "front" or not line["associative"]
            or len(line["axial_bounds_mm"]) != 2 or any(not isclose(a, b, rel_tol=0, abs_tol=0.025)
                                                      for a, b in zip(line["axial_bounds_mm"], axis))):
        errors += 1
    return errors


def add_fit_refresh(request, prior):
    model = prior.find("shaft_model")
    if model is None:
        return
    dimensions = {annotation.attrib["ref"]: annotation for annotation in prior.findall("dimension")}
    steps = read_shaft(model)["shaft_steps"]
    bounds = [steps[0]["axial_bounds_mm"][0], steps[-1]["axial_bounds_mm"][1]] if steps else []
    bore = shaft_drawing_bore(model, bounds)
    for ref, (nominal, expected) in shaft_fit_requirements(prior, steps, bore).items():
        annotation = dimensions.get(ref)
        if annotation is not None and not native_fit_matches(expected, native_fit(annotation)):
            fit_xml(request, "update_fit", expected, ref=ref, nominal=str(nominal))


def read_drawing(result):
    views = [v.attrib["kind"] for v in result.findall("view")]
    dimensions = []
    for annotation in result.findall("dimension"):
        value = float(annotation.attrib["value"])
        if not isfinite(value):
            raise CadError(NATIVE_ERROR, "NX drawing returned a non-finite dimension")
        fit = native_fit(annotation)
        dimensions.append({"name": annotation.attrib["ref"], "kind": annotation.attrib["kind"], "view": annotation.attrib["view"],
                           "value_mm": value, "associative": annotation.get("associative") == "true"
                           and annotation.get("plate_ordinate_valid", "true") == "true",
                           "nominal": annotation.get("nominal") == "true", **({"fit": fit} if fit is not None else {}),
                           **{key: annotation.attrib[key] for key in ("id", "prefix", "suffix") if key in annotation.attrib}})
        if annotation.get("ref") == _BORE_DIMENSION:
            try:
                dimensions[-1]["section_wall_heights_mm"] = list(map(float, annotation.get("section_wall_heights", "").split()))
            except ValueError as exc:
                raise CadError(NATIVE_ERROR, "NX returned invalid bore dimension associations") from exc
    notes = result.findall("note")
    native_table = result.find("revision_table")
    revision_table = _revision_matrix(native_table)
    revisions = (len(revision_table) - 1 if revision_table else
                 sum(max(0, len(_lines(note)) - 1) for note in notes if note.get("kind") == "revisions"))
    title = result.find("note[@kind='title']")
    title_lines = _lines(title) if title is not None else []
    revision = next((line.removeprefix("版本 ") for line in title_lines[4:] if line.startswith("版本 ")), "")
    tables = result.findall("bom")
    parts_list = [dict(row.attrib) for row in result.findall("bom/row")]
    balloons = [{**entry.attrib, "associated": entry.get("associated") == "true"} for entry in result.findall("balloon")]
    centerlines = [{"name": line.attrib["name"], "view": line.attrib["view"], "associative": line.get("associative") == "true",
                    "axial_bounds_mm": [float(pos) for pos in line.get("axial_bounds", "").split()]}
                   for line in result.findall("centerline")]
    broken_views = read_shaft_breaks(result)
    sections = _read_shaft_sections(result)
    callouts = {row["part_no"]: row["item"] for row in parts_list}
    dangling = sum(not d["associative"] for d in dimensions)
    dangling += _shaft_geometry_errors(result, dimensions, centerlines, broken_views, sections)
    dangling += sum(not b["associated"] or (bool(tables) and callouts.get(b["part_no"]) != b["item"]) for b in balloons)
    if (len(tables) != int(result.get("parts_lists_expected", "0")) or len(tables) > 1
            or len(balloons) != int(result.get("balloons_expected", "0"))
            or any(table.get("linked") != "true" for table in tables)
            or len(callouts) != len(parts_list) or len(set(callouts.values())) != len(parts_list)):
        dangling += 1
    return {"kind": "drawing", "source": "cad", "views": views, "view_count": len(views), "dimensions": dimensions,
            "notes": [line for note in notes for line in _lines(note)],
            "note_details": [{"id": note.get("id", ""), "kind": note.get("kind", ""), "lines": _lines(note)} for note in notes],
            "revision": revision, "revision_rows": revisions, "revision_table": revision_table,
            "revision_table_editable": _editable_revision_table(native_table),
            "parts_list": parts_list, "balloons": balloons, "centerlines": centerlines, "broken_views": broken_views, "sections": sections,
            "dangling": dangling}


def check_drawing(result, model, expected, views, revisions, request, *, preserve_text=False):
    report = read_drawing(result)
    actual_sources = [Path(c.attrib["source"]).resolve() for c in result.findall("component")]
    if actual_sources != [model] or set(report["views"]) != views or report["view_count"] != len(views):
        raise CadError(NATIVE_ERROR, "NX drawing did not retain its model link and all planned views")
    if (request.find("centerline") is not None) != (result.get("shaft") == "true"):
        raise CadError(NATIVE_ERROR, "NX drawing did not retain the planned shaft centerline")
    planned_breaks = request.findall("view/break")
    if len(planned_breaks) != sum(len(view["breaks"]) for view in report["broken_views"]):
        raise CadError(NATIVE_ERROR, "NX drawing did not retain the planned view breaks")
    if planned_breaks:
        check_broken_view(report["broken_views"][0], request.find("view[break]"))
    if len(request.findall("view/shaft_section")) != len(report["sections"]):
        raise CadError(NATIVE_ERROR, "NX drawing did not retain the planned longitudinal section")
    dimensions = report["dimensions"]
    if (len(expected) != len(dimensions) or {d["name"] for d in dimensions} != expected.keys()
            or (not preserve_text and report["revision_rows"] != revisions)):
        raise CadError(NATIVE_ERROR, "NX drawing did not retain all planned dimensions and revisions")
    notes = lambda root: sorted((note.get("kind", ""), _lines(note)) for note in root.findall("note") if note.get("kind"))
    if not preserve_text:
        if notes(result) != notes(request):
            raise CadError(NATIVE_ERROR, "NX drawing text differs from the title, notes, or revision record in the plan")
        check_revision_table(result, request)
    if sorted(report["parts_list"], key=lambda row: row["item"]) != sorted(
            (row.attrib for row in request.findall("bom/row")), key=lambda row: row["item"]):
        raise CadError(NATIVE_ERROR, "NX drawing parts-list values differ from the planned assembly BOM")
    expected_balloons = [{**{key: row.attrib[key] for key in ("item", "instance", "part_no", "view")}, "associated": True}
                         for row in request.findall("balloon")]
    if sorted(report["balloons"], key=lambda row: row["item"]) != sorted(expected_balloons, key=lambda row: row["item"]):
        raise CadError(NATIVE_ERROR, "NX drawing balloons point to different occurrences or display different item numbers")
    annotations = {dim.attrib["ref"]: dim for dim in request.findall("dimension")}
    for row in dimensions:
        kind, view, value = expected[row["name"]]
        if (row["kind"] != kind or row["view"] != view or not row["associative"] or not row["nominal"]
                or not isclose(row["value_mm"], value, rel_tol=0, abs_tol=0.025)):
            raise CadError(NATIVE_ERROR, f"NX did not retain the nominal associative dimension {row['name']}: {row}")
        original = annotations[row["name"]]
        labels = original.get("prefix", ""), original.get("suffix", "").strip()
        if (row.get("prefix", "").strip(), row.get("suffix", "").strip()) != labels:
            label = "shaft dimension" if result.get("shaft") == "true" else "hole"
            raise CadError(NATIVE_ERROR, f"NX drawing changed the native {label} label for {row['name']}")
        fit_spec = original.find("fit")
        if fit_spec is not None:
            wanted = shaft_fit(fit_spec.attrib["code"], fit_spec.get("mode") == "deviations", value, bore=row["name"] == _BORE_DIMENSION)
            if not native_fit_matches(wanted, row.get("fit")):
                raise CadError(NATIVE_ERROR, f"NX did not retain the native fit deviations for {row['name']}")
    if report["dangling"]:
        raise CadError(NATIVE_ERROR, "NX drawing contains missing or detached native annotations")
    return report
