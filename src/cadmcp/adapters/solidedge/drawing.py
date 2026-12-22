"""Solid Edge Draft translation and native annotation verification."""
from __future__ import annotations

import json
import math
from collections import Counter
from dataclasses import replace
from pathlib import Path

from ...detailing import BOM_COLS, REV_COLUMNS, VIEW_AXES, balloon_edge_anchor, dim_text_pos, notes_origin, vc
from ...errors import CAPABILITY_UNSUPPORTED, NATIVE_ERROR, CadError
from .adapter import GEOMETRY_TOLERANCE, MM, _items
from .assembly import occurrence_source, verify_package
from .revision import other_tables, read_table, write_table

# Solid Edge Draft ViewOrientationConstants and FrameworkSupport DimStatusConstants.
ORIENTATIONS = {"top": 1, "right": 2, "left": 3, "front": 4, "bottom": 5, "back": 6, "iso": 9}
DESIGNED_PART = 0
DESIGNED_ASSEMBLY = 0
TOP_LEVEL = 0  # PartsListType.igTopLevel
UPPER_LEFT = 0  # TableAnchorPoint.igUpperLeft
BALLOON_CIRCLE = 1  # DimBalloonTypeConstants.igDimBalloonCircle
PROFILE_VALID = 0  # ProfileValidationStatus.igProfileStatusValid
LEFT_PROFILE_SIDE, RIGHT_PROFILE_SIDE = 1, 2
SHOW_PART, SECTION_PART = 0, 2  # ModelMemberDisplayTypeConstants
BOM_FIELDS = ("Item Number|G", "PartNo/CP|G", "Title/CP|G", "Quantity|G", "Material/CP|G")
DIMENSION_ATTACHED = {3, 4}
UNICODE_ATTRIBUTE = 64
MARKER = "CADMCP_Draft"
TOLERANCE_MM = 0.025
PICK_TOLERANCE_MM = 0.1
PROPERTY_TEXT_LENGTH = 180
DESIGNER_BOX = "title_designer"
REVISION_BOX = "title_revision"
LEGACY_REVISION = "revision_note"


def validate_plan(plan):
    if plan.layout == "shaft":
        from .shaft_drawing import validate

        validate(plan)
        return
    kinds = {"linear"} if plan.model_kind == "assembly" else {"linear", "ordinate", "callout"}
    if (plan.model_kind not in {"part", "assembly"} or plan.layout != "standard" or not plan.views or plan.sections
            or plan.hole_table or any(v.type not in ORIENTATIONS or v.breaks or v.detail or v.full_section or v.local_sections
                                     for v in plan.views)
            or any(d.kind not in kinds
                   or (d.kind == "linear" and d.ref not in {"overall_x", "overall_y", "overall_z"})
                   or (d.kind == "callout" and not (d.extra or {}).get("through_diameter")) for d in plan.dims)):
        raise CadError(CAPABILITY_UNSUPPORTED, "Solid Edge Draft supports standard plate and assembly views, overall dimensions, and plain plate through-hole annotations")
    section = plan.asm_section
    if section and (plan.model_kind != "assembly" or section["view"] != "front" or section["parent"] != "top"
                    or section["axis"] != "y" or len(section.get("cut_points", ())) != 2 or not section.get("cut_line")
                    or section["bearings"]):
        raise CadError(CAPABILITY_UNSUPPORTED, "Solid Edge Draft requires a straight full assembly section with a top parent view")


def _tag(object_, value):
    object_.AttributeSets.Add(MARKER).Add("name", UNICODE_ATTRIBUTE).Value = value


def _tag_value(object_):
    try:
        return str(object_.AttributeSets.Item(MARKER).Item("name").Value)
    except Exception:
        return ""


def _mm(xy):
    return tuple(value / MM for value in xy)


def _sheet_point(com, view, xyz):
    model = tuple(value * MM for value in xyz)
    uv = com.values(view, "ModelToView", *model, sizes=(0, 0))
    return _mm(com.values(view, "ViewToSheet", *uv, sizes=(0, 0)))


def _make_view(com, sheet, link, view, midpoint, assembly):
    x, y = view.origin_on_sheet
    args = (link, ORIENTATIONS[view.type], view.scale, x * MM, y * MM)
    if assembly:
        native = sheet.DrawingViews.AddAssemblyView(*args, DESIGNED_ASSEMBLY)
    else:
        native = sheet.DrawingViews.AddPartView(*args, DESIGNED_PART)
    return _place_view(com, native, view, midpoint)


def _axes_match(com, native, view_type, scale, model_point, axes=None):
    x, y = _sheet_point(com, native, model_point)
    for index, axis in enumerate(axes or VIEW_AXES[view_type]):
        xyz = list(model_point)
        xyz["xyz".index(axis[-1])] += -1 if axis.startswith("-") else 1
        expected = (x + scale, y) if index == 0 else (x, y + scale)
        if math.dist(_sheet_point(com, native, xyz), expected) > 0.001:
            return False
    return True


def _place_view(com, native, view, midpoint, axes=None):
    _tag(native, view.type)
    if view.type == "iso":
        return native
    x, y = view.origin_on_sheet
    model_center = _sheet_point(com, native, midpoint)
    origin = com.values(native, "GetOrigin", sizes=(0, 0))
    native.SetOrigin(origin[0] + (x - model_center[0]) * MM, origin[1] + (y - model_center[1]) * MM)
    if math.dist(_sheet_point(com, native, midpoint), (x, y)) > PICK_TOLERANCE_MM:
        raise CadError(NATIVE_ERROR, f"Solid Edge could not place the planned {view.type} drawing view")
    if not _axes_match(com, native, view.type, view.scale, midpoint, axes):
        raise CadError(NATIVE_ERROR, f"Solid Edge {view.type} projection differs from the planned axes")
    return native


def _graphics(com, native, planned, assembly, cut=False):
    lines = [(line, com.values(line, "GetStartPoint", sizes=(0, 0)), com.values(line, "GetEndPoint", sizes=(0, 0)))
             for line in _items(native.DVLines2d)]
    if not lines:
        raise CadError(NATIVE_ERROR, f"Solid Edge found no projected edges in {planned.type}")
    x, y = planned.origin_on_sheet
    w, h = planned.size_mm
    bounds = (x - w / 2, x + w / 2, y - h / 2, y + h / 2)
    if cut:
        x0, y0, x1, y1 = _mm(com.values(native, "Range", sizes=(0,) * 4))
        reference = (x0, x1, y0, y1)
    else:
        reference = bounds

    def view_to_sheet(point):
        return _mm(com.values(native, "ViewToSheet", *point, sizes=(0, 0)))

    def extents(convert):
        xx, yy = zip(*(convert(p) for _, start, end in lines for p in (start, end)))
        return min(xx), max(xx), min(yy), max(yy)

    def discrepancy(convert):
        return max(abs(a - b) for a, b in zip(extents(convert), reference))

    convert = min((_mm, view_to_sheet), key=discrepancy)
    actual = extents(convert)
    if (not all(math.isfinite(n) for n in actual)
            or (not cut and discrepancy(convert) > PICK_TOLERANCE_MM)
            or (cut and any((a - b) * side > PICK_TOLERANCE_MM
                            for a, b, side in zip(actual, bounds, (-1, 1, -1, 1))))):
        raise CadError(NATIVE_ERROR, f"Solid Edge projection bounds differ from the planned {planned.type} view")
    edges = [(line, convert(start), convert(end)) for line, start, end in lines]
    circles = [] if assembly else [(circle, convert(com.values(circle, "GetCenterPoint", sizes=(0, 0))))
                                   for collection in (native.DVCircles2d, native.DVArcs2d) for circle in _items(collection)]
    return edges, circles


def _point_candidate(points, wanted, label):
    candidates = [(math.dist(xy, wanted), obj) for obj, xy in points]
    if not candidates:
        raise CadError(NATIVE_ERROR, f"Solid Edge found no projected geometry for {label}")
    distance, obj = min(candidates, key=lambda row: row[0])
    if distance > PICK_TOLERANCE_MM:
        raise CadError(NATIVE_ERROR, f"Solid Edge could not attach {label} to its planned projected point")
    return obj


def _placed_dimension(sheet, dim, planned, graphics, midpoint, assembly):
    edges, circles = graphics
    extra = dim.extra or {}
    axis = int(extra.get("orient") == "v")
    normal = 1 - axis
    if dim.kind == "callout":
        target = tuple(origin + (coord - vc(midpoint, direction)) * planned.scale
                       for origin, coord, direction in zip(planned.origin_on_sheet, dim.at, VIEW_AXES[dim.view]))
        native = sheet.Dimensions.AddRadialDiameter(_point_candidate(circles, target, dim.ref).Reference)
        hole = extra["through_diameter"]
        native.PrefixString = f"{hole['count']}×" if hole["count"] > 1 else ""
        native.SuffixString = " 通"
        x, y = extra["label"]["text_at"]
        native.SetTextOffsets((x - target[0]) * MM, (y - target[1]) * MM)
        return native, ["diameter", dim.view, hole["mm"], hole["count"]]

    textpos = dim_text_pos(extra)
    if dim.kind == "linear":
        first, second = extra["sheet_pts"]
        spans = [(obj, a) for obj, a, b in edges if abs(a[normal] - b[normal]) <= PICK_TOLERANCE_MM
                 and all(abs(actual - expected) <= PICK_TOLERANCE_MM for actual, expected in
                         zip(sorted((a[axis], b[axis])), sorted((first[axis], second[axis]))))]
        if spans:
            line, anchor = min(spans, key=lambda row: abs(row[1][normal] - textpos[normal]))
            native = sheet.Dimensions.AddLength(line.Reference)
            related = 1
        elif assembly:
            def pick(wanted):
                candidates = [(obj, point) for obj, a, b in edges for point in (a, b)
                              if abs(wanted[axis] - point[axis]) <= PICK_TOLERANCE_MM]
                if not candidates:
                    raise CadError(NATIVE_ERROR, f"Solid Edge found no projected endpoint for {dim.ref}")
                obj, point = min(candidates, key=lambda row: abs(textpos[normal] - row[1][normal]))
                return (obj.Reference, point[0] * MM, point[1] * MM, 0.0, True), point

            a, anchor = pick(first)
            b, _ = pick(second)
            native = sheet.Dimensions.AddDistanceBetweenObjects(*a, *b)
            native.MeasurementAxisDirection = bool(axis)
            related = 2
        else:
            raise CadError(NATIVE_ERROR, f"Solid Edge found no full-length edge to dimension {dim.ref}")
        native.TrackDistance = (textpos[normal] - anchor[normal]) * MM
        return native, ["linear", dim.view, dim.value, related]

    datum = extra["ordinate_datum_corner"]
    endpoints = [(obj, xy) for obj, first, second in edges for xy in (first, second)]
    corner = _point_candidate(endpoints, datum, dim.ref)
    origin = (corner.Reference, datum[0] * MM, datum[1] * MM, 0.0, True)
    if dim.value == 0 and not extra["ordinate_arc"]:
        native = sheet.Dimensions.AddCoordinateOrigin(*origin)
    else:
        point = tuple(origin + (coord - vc(midpoint, direction)) * planned.scale
                      for origin, coord, direction in zip(planned.origin_on_sheet, dim.at, VIEW_AXES[dim.view]))
        circle = _point_candidate(circles, point, dim.ref)
        native = sheet.Dimensions.AddCoordinate(*origin, circle.Reference, point[0] * MM, point[1] * MM, 0.0, True)
    native.MeasurementAxisDirection = bool(axis)
    native.TrackDistance = (textpos[normal] - datum[normal]) * MM
    return native, ["ordinate", dim.view, dim.value, 0]


def _text_box(sheet, text, x, y, role=None):
    box = sheet.TextBoxes.Add(x * MM, y * MM, 0)
    box.Text = text
    if role is not None:
        _tag(box, role)


def _write_notes(doc, sheet, plan):
    tb = plan.title_block
    title = [tb["name"], f"图号 {tb['part_no']}    比例 {tb['scale']}    {tb['projection']}",
             f"材料 {tb['material']}    {tb['sheet']}", f"设计 {tb['designer']}    校对 {tb['checker']}    审核 {tb['approver']}    {tb['date']}"]
    number = tb.get("revision", "")
    if number:
        title.append(f"版本 {number}")
    for index, text in enumerate(title):
        _text_box(sheet, text, plan.sheet_size[0] - 175, 48 - 5 * index,
                  {3: DESIGNER_BOX, 4: REVISION_BOX}.get(index))
    notes = list(plan.notes)
    if tb.get("surface_finish"):
        notes.insert(0, f"其余表面 {tb['surface_finish']}")
    x, y = notes_origin(plan)
    for index, text in enumerate(notes):
        _text_box(sheet, text, x, y + 5 * (len(notes) - 1 - index))
    table = write_table(doc, sheet, plan)
    return {"revision_rows": len(table["rows"]) if table else 0, "notes": title + notes,
            "revision": {"number": number, "table": table}}


def _legacy_boxes(recipe):
    notes = recipe["notes"]
    width, _ = recipe["sheet_size"]
    found = {DESIGNER_BOX: (notes[3], (width - 175, 33))}
    if len(notes) > 4 and notes[4].startswith("版本 "):
        found[REVISION_BOX] = notes[4], (width - 175, 28)
    count = recipe["revision_rows"]
    if count:
        history = notes[-(count + 1):]
        if history[0] != "更改记录":
            raise CadError(NATIVE_ERROR, "Solid Edge legacy drawing has an invalid revision record")
        x = width - 5 - 180 - sum(col_width for _, col_width in REV_COLUMNS)
        for index, text in enumerate(history):
            found[f"{LEGACY_REVISION}_{index}"] = text, (x, 5 + 6 * count - 5 * index)
    return found


def _draft_notes(adapter, sheet, recipe):
    legacy = _legacy_boxes(recipe) if "revision" not in recipe else {}
    notes = []
    for box in _items(sheet.TextBoxes):
        origin = _mm(adapter.com.values(box, "GetOrigin", sizes=(0, 0, 0)))[:2]
        text = str(box.Text)
        role = _tag_value(box)
        if not role:
            role = next((name for name, (label, xy) in legacy.items()
                         if label == text and math.dist(xy, origin) <= TOLERANCE_MM), "")
        notes.append((box, {"text": text, "role": role, "origin_mm": [round(v, 5) for v in origin], "layer": str(box.Layer)}))
    return notes


def stamp_revision(adapter, doc, plan):
    recipe = _recipe(doc)
    sheet = doc.ActiveSheet
    native_notes = _draft_notes(adapter, sheet, recipe)
    title = {}
    for box, note in native_notes:
        role = note["role"]
        if not role:
            continue
        if role in title:
            raise CadError(NATIVE_ERROR, f"Solid Edge has ambiguous revision or title annotations ({role})")
        title[role] = box
    previous = recipe.get("revision")
    if previous is None:
        if not _legacy_boxes(recipe).keys() <= title.keys():
            raise CadError(NATIVE_ERROR, "Solid Edge could not identify the original title or legacy revision notes")
        _tag(title[DESIGNER_BOX], DESIGNER_BOX)
        for name, box in title.items():
            if name.startswith(LEGACY_REVISION):
                box.Delete()
        if recipe["revision_rows"]:
            del recipe["notes"][-(recipe["revision_rows"] + 1):]

    designer = plan.title_block.get("designer")
    blank = "设计     校对 "
    if designer and title[DESIGNER_BOX].Text.startswith(blank):
        text = f"设计 {designer}    校对 {title[DESIGNER_BOX].Text[len(blank):]}"
        title[DESIGNER_BOX].Text = recipe["notes"][3] = text
    number = plan.title_block["revision"]
    label = f"版本 {number}"
    if REVISION_BOX in title:
        box = title[REVISION_BOX]
        if previous is None:
            _tag(box, REVISION_BOX)
        box.Text = recipe["notes"][4] = label
    else:
        _text_box(sheet, label, plan.sheet_size[0] - 175, 28, REVISION_BOX)
        recipe["notes"].insert(4, label)
    table = write_table(doc, sheet, plan, previous["table"] if previous else None)
    recipe.update(revision={"number": number, "table": table}, revision_rows=len(table["rows"]))
    _write_recipe(doc, recipe, replace_existing=True)


def _member_files(metrics):
    return {row["instance"]: Path(row["file"]).name.casefold() for row in metrics["components"]}


def _bom_contract(plan, metrics):
    members = _member_files(metrics)
    expected = {}
    for row in plan.bom:
        files = {members.get(name) for name in row["instances"]}
        if (len(files) != 1 or None in files or row["qty"] != len(row["instances"])
                or row.get("standard") or not row["part_no"]):
            raise CadError(CAPABILITY_UNSUPPORTED, "Solid Edge Draft requires each parts-list row to correspond to one native model and its occurrences")
        name = files.pop()
        if name in expected:
            raise CadError(CAPABILITY_UNSUPPORTED, "Solid Edge Draft cannot split the same native model into multiple parts-list rows")
        expected[name] = [row["item"], row["part_no"], row["title"], row["qty"], row.get("material") or ""]
    _verify_bom_members(metrics, expected)
    return expected


def _verify_bom_members(metrics, expected):
    if Counter(_member_files(metrics).values()) != {name: values[3] for name, values in expected.items()}:
        raise CadError(NATIVE_ERROR, "Solid Edge parts-list quantities differ from the assembly occurrences")


def _model_node_name(node):
    if node is None or not node.FileName:
        raise CadError(NATIVE_ERROR, "Solid Edge parts-list row has no associated model")
    return Path(node.FileName).name.casefold()


def _make_parts_list(doc, plan, view, expected):
    width = sum(width for _, width in BOM_COLS)
    _, notes_y = notes_origin(plan)
    x = plan.sheet_size[0] - 5 - width
    top = notes_y + 5 * len(plan.notes) + 5 + 7 * (len(expected) + 1)
    if x < 5 or top > plan.sheet_size[1] - 5:
        raise CadError(CAPABILITY_UNSUPPORTED, "Solid Edge parts list does not fit on the planned drawing sheet")
    table = doc.PartsLists.Add(view, "", 0, 1)
    table.ListType = TOP_LEVEL
    table.ShowTopAssembly = False
    table.UseAssemblyItemNumbers = False
    table.RenumberAccordingToSortOrder = False
    table.MarkUnballoonedItems = False
    table.FillEndOfTableWithBlankRows = False
    table.CreateNewSheetsForTable = False
    table.ShowColumnHeader = True
    table.NumberOfHeaderRows = 1
    table.HeaderFixedRowHeight = table.DataFixedRowHeight = 7 * MM
    table.AnchorPoint = UPPER_LEFT
    for index, ((label, width), field) in enumerate(zip(BOM_COLS, BOM_FIELDS), 1):
        column = table.Columns.Item(index) if index <= table.Columns.Count else table.Columns.Add(max(1, index - 1), index > 1)
        column.Show = True
        column.CurrentHeaderRow = 1
        column.HeaderRowValue = label
        column.Width = width * MM
        column.PropertyText = "%{" + field + "}"
    for index in range(len(BOM_COLS) + 1, table.Columns.Count + 1):
        table.Columns.Item(index).Show = False
    table.Update()
    for row in _items(table.Rows):
        node = row.ModelNode
        name = _model_node_name(node)
        if name not in expected:
            raise CadError(NATIVE_ERROR, f"Solid Edge parts list contains an unexpected model: {name}")
        node.ItemNumber = expected[name][0]
    table.Update()
    table.SetOrigin(x * MM, top * MM)
    table.Active = True


def _members(collection):
    for member in _items(collection):
        yield member
        yield from _members(member.ModelMembers)


def _limit_primary_view_to_visible_edges(view):
    changed = False
    for member in _members(view.ModelMembers):
        if member.ShowHiddenEdges or member.ShowEdgesHiddenByOtherParts:
            member.ShowHiddenEdges = member.ShowEdgesHiddenByOtherParts = False
            changed = True
    if changed:
        view.Update()


def _occurrence_keys(com, model):
    native = list(_items(model.Occurrences))
    keyed = {com.reference_key(occurrence, "GetReferenceKey"): occurrence for occurrence in native}
    if b"" in keyed or len(keyed) != len(native):
        raise CadError(NATIVE_ERROR, "Solid Edge did not return unique occurrence references for the assembly")
    return keyed


def _member_occurrence(com, member, keyed):
    while member is not None:
        node = member.ModelNode
        if node is not None:
            key = com.reference_key(node, "GetAssemblyReferenceKey")
            if key in keyed:
                return keyed[key]
        member = member.ImmediateParent
    return None


def _edge_occurrence(com, edge, keyed):
    return _member_occurrence(com, getattr(edge, "ModelMember", None), keyed)


def _section_members(com, view, model):
    keyed = _occurrence_keys(com, model)
    for member in _members(view.ModelMembers):
        if not member.ModelMembers.Count:
            occurrence = _member_occurrence(com, member, keyed)
            if occurrence is None:
                raise CadError(NATIVE_ERROR, "Solid Edge section lost the assembly occurrence of a model member")
            yield str(occurrence.Name), member


def _make_assembly_section(com, parent, planned, midpoint, model, section):
    plane = parent.CuttingPlanes.Add()
    profile = plane.Profile
    profile.BeginEdit()
    points = [_sheet_point(com, parent, xyz) for xyz in section["cut_points"]]
    profile.Lines2d.AddBy2Points(*(coord * MM for point in points for coord in point))
    if profile.Validate() != PROFILE_VALID:
        raise CadError(NATIVE_ERROR, "Solid Edge rejected the assembly cutting line")
    profile.EndEdit()
    plane.FoldSegment = 1
    plane.ViewSide = LEFT_PROFILE_SIDE
    plane.DisplayCaption = bool(section["label"])
    plane.CaptionDefinitionText = section["label"]
    view = plane.CreateView()
    view.ScaleFactor = planned.scale
    view.SectionOnly = False
    view.Update()
    if not _axes_match(com, view, planned.type, planned.scale, midpoint):
        plane.ViewSide = RIGHT_PROFILE_SIDE
        view.Update()
    _place_view(com, view, planned, midpoint)
    label = section["label"]
    view.CaptionDefinitionTextPrimary = f"{label}-{label}" if label else ""
    view.DisplayCaptionPrimary = bool(label)
    view.DisplayCaptionSecondary = False
    for name, member in _section_members(com, view, model):
        if name in section["hatch"]:
            angle, spacing = section["hatch"][name]
            member.DisplayType = SECTION_PART
            member.DeriveFillStyleFromPart = False
            member.ShowFill = False
            member.ShowSectionHatch = True
            member.HatchAngle = math.radians(angle)
            member.HatchSpacing = spacing
        elif name in section["exclude"]:
            member.DisplayType = SHOW_PART
            member.ShowSectionHatch = False
    view.Update()
    return view


def _read_assembly_section(com, views, model, section):
    planes = [(name, plane) for name, view in views.items() for plane in _items(view.CuttingPlanes)]
    if not section:
        if planes:
            raise CadError(NATIVE_ERROR, "Solid Edge drawing contains an unexpected section cutting plane")
        return None
    if len(planes) != 1 or planes[0][0] != section["parent"]:
        raise CadError(NATIVE_ERROR, "Solid Edge drawing lost its planned section cutting plane")
    parent = views[section["parent"]]
    view = views[section["view"]]
    plane = planes[0][1]
    if (plane.SourceDrawingView is None or plane.SourceDrawingView.Key != parent.Key or plane.SectionView is None
            or plane.SectionView.Key != view.Key or not view.IsCut or view.SectionOnly or plane.Profile.Lines2d.Count != 1):
        raise CadError(NATIVE_ERROR, "Solid Edge section lost its native link to the cutting plane and parent view")
    expected = [_sheet_point(com, parent, p) for p in section["cut_points"]]
    ax, ay, bx, by, dx, dy = com.values(plane, "GetFoldLineWithViewDirection", sizes=(0,) * 6)
    raw = [(ax, ay), (bx, by)]
    candidates = (list(map(_mm, raw)), [_mm(com.values(parent, "ViewToSheet", *p, sizes=(0, 0))) for p in raw])
    matches = any(math.dist(a, expected[0]) <= TOLERANCE_MM and math.dist(b, expected[1]) <= TOLERANCE_MM
                  for path in candidates for a, b in (path, path[::-1]))
    if (not all(math.isfinite(v) for v in (ax, ay, bx, by, dx, dy)) or math.hypot(dx, dy) <= 1e-9
            or not matches
            or not _axes_match(com, view, section["view"], section["scale"], section["cut_points"][0])):
        raise CadError(NATIVE_ERROR, "Solid Edge section position or direction differs from the planned cutting plane")
    label = section["label"]
    if (bool(plane.DisplayCaption) != bool(label) or bool(view.DisplayCaptionPrimary) != bool(label)
            or (label and (str(plane.CaptionDisplayedText).strip() != label or
                           str(view.CaptionDisplayedTextPrimary).strip() != f"{label}-{label}"))):
        raise CadError(NATIVE_ERROR, "Solid Edge section lost the cutting plane or view label")
    counts = Counter()
    excluded = set()
    for name, member in _section_members(com, view, model):
        boundaries = member.DVBoundaries2d.Count
        if name in section["hatch"] and boundaries:
            angle, pitch = section["hatch"][name]
            if (member.DisplayType != SECTION_PART or not member.ShowSectionHatch
                    or abs(math.remainder(member.HatchAngle - math.radians(angle), math.pi)) > 1e-5
                    or not math.isclose(member.HatchSpacing, pitch, abs_tol=TOLERANCE_MM)):
                raise CadError(NATIVE_ERROR, f"Solid Edge section hatch settings differ for {name}")
            counts[name] += boundaries
        elif name in section["exclude"]:
            if member.DisplayType != SHOW_PART or member.ShowSectionHatch:
                raise CadError(NATIVE_ERROR, f"Solid Edge did not preserve the unsectioned occurrence {name}")
            excluded.add(name)
        elif boundaries:
            raise CadError(NATIVE_ERROR, f"Solid Edge section generated unexpected hatch boundaries for {name}")
    if counts.keys() != section["hatch"].keys() or excluded != set(section["exclude"]):
        raise CadError(NATIVE_ERROR, "Solid Edge section lost planned hatch boundaries or an excluded occurrence")
    return {"view": section["view"], "parent": section["parent"], "axis": section["axis"], "plane_mm": section["plane"],
            "label": label, "hatch_boundaries": dict(sorted(counts.items())), "excluded": sorted(excluded), "associative": True}


def _balloon_source(occurrence):
    file = occurrence_source(occurrence).name.casefold()
    part_no = str(occurrence.OccurrenceDocument.Properties.Item("Custom").Item("PartNo").Value)
    return file, part_no


def _make_balloons(com, sheet, model, view_name, planned, edges, bom):
    if not planned:
        return {}
    keyed = _occurrence_keys(com, model)
    by_instance = {}
    for edge, start, end in edges:
        if start == end:
            continue
        occurrence = _edge_occurrence(com, edge, keyed)
        if occurrence is not None:
            by_instance.setdefault(str(occurrence.Name), []).append((edge, start, end, occurrence))
    expected = {}
    for item in planned:
        name, instance = str(item["item"]), item["instance"]
        wanted = item["anchor"]
        candidates = [(edge, balloon_edge_anchor(start, end, wanted), occ)
                      for edge, start, end, occ in by_instance.get(instance, ())]
        if not candidates:
            raise CadError(NATIVE_ERROR, f"Solid Edge found no projected edge for balloon {name} on {instance}")
        edge, anchor, occurrence = min(candidates, key=lambda row: math.dist(row[1], wanted))
        file, part_no = _balloon_source(occurrence)
        if part_no != item["part_no"] or (bom and bom.get(file, [])[:2] != [item["item"], part_no]):
            raise CadError(NATIVE_ERROR, f"Solid Edge component metadata does not match planned balloon {name}")
        x, y = item["pos"]
        balloon = sheet.Balloons.Add(x * MM, y * MM, 0.0)
        balloon.BalloonType = BALLOON_CIRCLE
        balloon.Callout = False
        balloon.BreakLine = False
        balloon.Leader = True
        balloon.SetTerminator(edge.Reference, anchor[0] * MM, anchor[1] * MM, 0.0, True)
        balloon.LinkToPartsList = bool(bom)
        balloon.DisplayByItemNumber = True
        balloon.DisplayItemCount = False
        balloon.BalloonTextLower = balloon.BalloonTextPrefix = balloon.BalloonTextSuffix = ""
        if not bom:
            balloon.SetItemNumber(item["item"])
        _tag(balloon, name)
        expected[name] = {"instance": instance, "file": file, "part_no": part_no, "view": view_name}
    return expected


def _read_balloons(com, sheet, model, recipe):
    expected = recipe.get("balloons", {})
    if sheet.Balloons.Count != len(expected):
        raise CadError(NATIVE_ERROR, "Solid Edge drawing lost planned balloons or contains unexpected ones")
    if not expected:
        return []
    keyed = _occurrence_keys(com, model)
    result = {}
    for balloon in _items(sheet.Balloons):
        name = _tag_value(balloon)
        planned = expected.get(name)
        if planned is None or name in result or not balloon.Leader:
            raise CadError(NATIVE_ERROR, f"Solid Edge balloon {name!r} is missing its identity or leader")
        target, xyz = com.balloon_terminator(balloon)
        occurrence = _edge_occurrence(com, target, keyed)
        if occurrence is None or not all(math.isfinite(coord) for coord in xyz):
            raise CadError(NATIVE_ERROR, f"Solid Edge balloon {name} has a detached leader")
        file, part_no = _balloon_source(occurrence)
        attached = {"instance": str(occurrence.Name), "file": file, "part_no": part_no, "view": _tag_value(target.DrawingView)}
        if attached != planned:
            raise CadError(NATIVE_ERROR, f"Solid Edge balloon {name} points to the wrong occurrence or drawing view")
        if (balloon.LinkToPartsList != bool(recipe.get("bom")) or not balloon.DisplayByItemNumber
                or com.balloon_item(balloon) != int(name) or (balloon.BalloonDisplayedText or "").strip() != name
                or any((text or "").strip() for text in (balloon.BalloonDisplayedTextLower, balloon.BalloonDisplayedTextPrefix,
                                                        balloon.BalloonDisplayedTextSuffix))):
            raise CadError(NATIVE_ERROR, f"Solid Edge balloon {name} lost its planned item number or parts-list link")
        result[name] = {"item": int(name), **attached, "associative": True, "linked_to_parts_list": bool(balloon.LinkToPartsList),
                        "anchor_mm": list(_mm(xyz[:2]))}
    return sorted(result.values(), key=lambda row: row["item"])


def _read_parts_list(doc, source, metrics, recipe):
    expected = recipe.get("bom", {})
    if doc.PartsLists.Count != int(bool(expected)):
        raise CadError(NATIVE_ERROR, "Solid Edge drawing lost its planned parts list or contains an unexpected one")
    if not expected:
        return []
    _verify_bom_members(metrics, expected)
    table = doc.PartsLists.Item(1)
    if (not table.IsUpToDate or table.ListType != TOP_LEVEL
            or Path(table.ModelLink.ModelDocument.FullName).resolve() != source):
        raise CadError(NATIVE_ERROR, "Solid Edge parts list is stale or lost its assembly link")
    columns = list(_items(table.Columns))
    visible = [column for column in columns if column.Show]
    if (len(visible) != len(BOM_COLS) or columns[:len(BOM_COLS)] != visible
            or not table.ShowColumnHeader or [column.HeaderRowValue for column in visible] != [label for label, _ in BOM_COLS]):
        raise CadError(NATIVE_ERROR, "Solid Edge parts list lost its planned columns")
    result = {}
    for row in _items(table.Rows):
        node = row.ModelNode
        name = _model_node_name(node)
        if name in result or name not in expected:
            raise CadError(NATIVE_ERROR, f"Solid Edge parts list contains a duplicate or unexpected row: {name}")
        item, code, title, qty, material = (str(table.Cell(row.Index, i).value or "").strip() for i in range(1, 6))
        actual = [int(item), code, title, int(qty), material] if item.isdecimal() and qty.isdecimal() else []
        if actual != expected[name] or node.ItemNumber != actual[0]:
            raise CadError(NATIVE_ERROR, f"Solid Edge parts-list row does not match the planned item or quantity: {name}")
        result[name] = actual
    if result.keys() != expected.keys():
        raise CadError(NATIVE_ERROR, "Solid Edge drawing lost planned parts-list rows")
    return sorted(result.values())


def update_drawing(adapter, doc):
    from .shaft_drawing import refresh

    link = doc.ModelLinks.Item(1)
    link.ForceUpdateViews()
    for table in _items(doc.PartsLists):
        table.Update()
    recipe = _recipe(doc)
    if recipe.get("shaft"):
        refresh(adapter, doc.ActiveSheet, link.ModelDocument, recipe)


def _ordinate_binding(dim, holes):
    axes = VIEW_AXES[dim.view]
    hits = [hole for hole in holes if math.dist(dim.at, [vc((*hole["center_mm"], 0), axis) for axis in axes]) <= TOLERANCE_MM]
    if len(hits) != 1:
        raise CadError(NATIVE_ERROR, f"Solid Edge cannot identify the model hole for ordinate {dim.ref}")
    anchor = hits[0]
    value = vc((*anchor["center_mm"], 0), dim.axis)
    members = [[hole["name"], hole["index"], dim.axis] for hole in holes
               if math.isclose(vc((*hole["center_mm"], 0), dim.axis), value, rel_tol=0, abs_tol=GEOMETRY_TOLERANCE)]
    return [anchor["name"], anchor["index"], dim.axis], members


def _hole_ordinate(name, reference, metrics):
    group, index, axis = reference
    hole = next((h for h in metrics["holes"] if (h["name"], h["index"]) == (group, index)), None)
    if hole is None:
        raise CadError(NATIVE_ERROR, f"Solid Edge ordinate {name} lost its original model hole")
    axis_offset = 2 * "xyz".index(axis[-1])
    lo, hi = metrics["bbox_bounds_mm"][axis_offset:axis_offset + 2]
    datum = -hi if axis.startswith("-") else lo
    return vc((*hole["center_mm"], 0), axis) - datum


def make_drawing(adapter, doc, plan, model_path, model):
    sheet = doc.ActiveSheet
    sheet.SheetSetup.SheetWidth, sheet.SheetSetup.SheetHeight = (v * MM for v in plan.sheet_size)
    sheet.Dimensions.AxisMode = 1  # igDimAxisModeDefault (sheet horizontal/vertical)
    link = doc.ModelLinks.Add(str(model_path))
    if plan.layout == "shaft":
        from .shaft_drawing import make

        dimensions, shaft = make(adapter, sheet, link, plan, model)
        return _write_recipe(doc, {"views": ["front"], "dimensions": dimensions,
                                   "model_kind": plan.model_kind, "sheet_size": plan.sheet_size, "shaft": shaft,
                                   **_write_notes(doc, sheet, plan)})
    box = model.bbox
    midpoint = tuple((getattr(box, f"{axis}min") + getattr(box, f"{axis}max")) / 2 for axis in "xyz")
    planned = {v.type: v for v in plan.views}
    assembly = plan.model_kind == "assembly"
    section = plan.asm_section
    cut = section.get("view")
    native = {name: _make_view(adapter.com, sheet, link, view, midpoint, assembly)
              for name, view in planned.items() if name != cut}
    if section:
        native[cut] = _make_assembly_section(adapter.com, native[section["parent"]], planned[cut], midpoint,
                                              link.ModelDocument, section)
    primary = next(iter(planned))
    annotated_views = {dim.view for dim in plan.dims}
    if plan.balloons:
        _limit_primary_view_to_visible_edges(native[primary])
        annotated_views.add(primary)
    graphics = {name: _graphics(adapter.com, native[name], planned[name], assembly, name == cut) for name in annotated_views}
    dimensions, ordinate_holes, ordinate_members = {}, {}, {}
    metrics = adapter._read(link.ModelDocument)
    for dim in sorted(plan.dims, key=lambda d: d.kind == "ordinate" and d.value != 0):
        annotation, contract = _placed_dimension(sheet, dim, planned[dim.view], graphics[dim.view], midpoint, assembly)
        _tag(annotation, dim.ref)
        dimensions[dim.ref] = contract
        if dim.kind == "ordinate" and dim.extra.get("ordinate_arc"):
            ordinate_holes[dim.ref], ordinate_members[dim.ref] = _ordinate_binding(dim, metrics["holes"])
    notes = _write_notes(doc, sheet, plan)
    bom = _bom_contract(plan, metrics) if plan.bom else {}
    if bom:
        _make_parts_list(doc, plan, native[primary], bom)
    balloons = _make_balloons(adapter.com, sheet, link.ModelDocument, primary, plan.balloons, graphics[primary][0], bom) if plan.balloons else {}
    recipe = {"views": list(planned), "dimensions": dimensions, "model_kind": plan.model_kind,
              "sheet_size": plan.sheet_size, **notes, "bom": bom, "balloons": balloons,
              "section": {**section, "scale": planned[cut].scale} if section else None,
              "ordinate_holes": ordinate_holes, "ordinate_members": ordinate_members}
    return _write_recipe(doc, recipe)


def _write_recipe(doc, recipe, *, replace_existing=False):
    props = doc.Properties.Item("Custom")
    serialized = json.dumps(recipe, ensure_ascii=False)
    pieces = [serialized[i:i + PROPERTY_TEXT_LENGTH] for i in range(0, len(serialized), PROPERTY_TEXT_LENGTH)]
    previous = int(props.Item(MARKER).Value) if replace_existing else 0
    for index, piece in enumerate(pieces):
        name = f"{MARKER}_{index}"
        if index < previous:
            props.Item(name).Value = piece
        else:
            props.Add(name, piece)
    for index in range(len(pieces), previous):
        props.Item(f"{MARKER}_{index}").Delete()
    if replace_existing:
        props.Item(MARKER).Value = str(len(pieces))
    else:
        props.Add(MARKER, str(len(pieces)))
    return recipe


def model_reference(doc):
    if doc.ModelLinks.Count != 1:
        raise CadError(NATIVE_ERROR, "Solid Edge Draft must retain one model reference")
    link = doc.ModelLinks.Item(1)
    model = link.ModelDocument
    resolved = Path(model.FullName).resolve() if model is not None and model.FullName else None
    if resolved is None or resolved.suffix.casefold() not in {".par", ".asm"} or not resolved.is_file():
        raise CadError(NATIVE_ERROR, f"Solid Edge did not resolve the drawing master {link.FileName!r}")
    return resolved, model


def _recipe(doc):
    try:
        props = doc.Properties.Item("Custom")
        count = int(props.Item(MARKER).Value)
        return json.loads("".join(props.Item(f"{MARKER}_{i}").Value for i in range(count)))
    except Exception as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "Solid Edge requires a CADMCP drawing") from exc


def plate_drawing_views(doc):
    recipe = _recipe(doc)
    actual = [_tag_value(view) for view in _items(doc.ActiveSheet.DrawingViews)]
    if (recipe.get("model_kind", "part") != "part" or recipe.get("shaft") or not actual
            or len(set(actual)) != len(actual) or sorted(actual) != sorted(recipe["views"])):
        raise CadError(CAPABILITY_UNSUPPORTED, "Solid Edge plate revision needs the original registered drawing views")
    return recipe["views"]


def _existing_ordinate_view(adapter, view, planned, midpoint):
    scale = float(view.ScaleFactor)
    origin = _sheet_point(adapter.com, view, midpoint)
    if not math.isfinite(scale) or scale <= 0 or not _axes_match(adapter.com, view, planned.type, scale, midpoint):
        raise CadError(NATIVE_ERROR, f"Solid Edge view {planned.type} no longer uses the planned projection")
    ratio = scale / planned.scale
    return replace(planned, scale=scale, origin_on_sheet=origin, size_mm=tuple(value * ratio for value in planned.size_mm))


def _revise_ordinate_placement(dim, planned, existing):
    ratio = existing.scale / planned.scale
    extra = dict(dim.extra)
    extra["sheet_pos"] = dim_text_pos(extra)
    extra.pop("text_x", None)
    extra.pop("text_y", None)
    for name in ("ordinate_datum_corner", "sheet_pos"):
        extra[name] = tuple(current + (value - original) * ratio
                            for value, original, current in zip(extra[name], planned.origin_on_sheet, existing.origin_on_sheet))
    return replace(dim, extra=extra)


def revise_plate_ordinates(adapter, doc, plan, model):
    validate_plan(plan)
    views = plate_drawing_views(doc)
    recipe = _recipe(doc)
    previous = recipe.get("ordinate_holes", {})
    desired = {dim.ref: dim for dim in plan.dims if dim.kind == "ordinate" and dim.extra.get("ordinate_arc")}
    stable = recipe["dimensions"].keys() - previous.keys()
    if views != [view.type for view in plan.views] or stable != {dim.ref for dim in plan.dims if dim.ref not in desired}:
        raise CadError(CAPABILITY_UNSUPPORTED, "Solid Edge plate revision needs the existing views and non-hole dimensions")
    sheet = doc.ActiveSheet
    annotations = {_tag_value(annotation): annotation for annotation in _items(sheet.Dimensions)}
    if annotations.keys() != recipe["dimensions"].keys() or len(annotations) != sheet.Dimensions.Count:
        raise CadError(NATIVE_ERROR, "Solid Edge plate drawing dimensions do not match the registered annotations")
    update_drawing(adapter, doc)
    _, part = model_reference(doc)
    metrics = adapter._read(part)
    if metrics["kind"] != "part":
        raise CadError(NATIVE_ERROR, "Solid Edge plate drawing lost its part reference")
    pending = set(previous)
    # Prefer the original object for a surviving coordinate group, even if its label has changed.
    bindings = {name: _ordinate_binding(dim, metrics["holes"]) for name, dim in desired.items()}
    kept = {}
    for name, (anchor, members) in bindings.items():
        dim = desired[name]
        candidates = [prior for prior in pending if previous[prior] in members and recipe["dimensions"][prior][1] == dim.view]
        for prior in sorted(candidates, key=lambda item: (item != name, previous[item] != anchor, item)):
            annotation = annotations[prior]
            if (annotation.StatusOfDimension in DIMENSION_ATTACHED and adapter.com.related_count(annotation) > 0
                    and not (annotation.OverrideString or "").strip()
                    and math.isclose(float(annotation.Value) / MM, dim.value, rel_tol=0, abs_tol=TOLERANCE_MM)):
                kept[name] = prior
                pending.remove(prior)
                break
    for name in sorted(pending):
        annotations[name].Delete()
    box = model.bbox
    midpoint = tuple((getattr(box, f"{axis}min") + getattr(box, f"{axis}max")) / 2 for axis in "xyz")
    native_views = {_tag_value(view): view for view in _items(sheet.DrawingViews)}
    planned_views = {item.type: item for item in plan.views}
    placements = {}
    contracts = {name: contract for name, contract in recipe["dimensions"].items() if name in stable}
    anchors, members = {}, {}
    for name, dim in desired.items():
        anchor, group = bindings[name]
        if prior := kept.get(name):
            annotation = annotations[prior]
            if prior != name:
                annotation.AttributeSets.Item(MARKER).Item("name").Value = name
            anchor = previous[prior]
            contract = ["ordinate", dim.view, dim.value, 0]
        else:
            planned = planned_views[dim.view]
            if dim.view not in placements:
                view = native_views[dim.view]
                existing = _existing_ordinate_view(adapter, view, planned, midpoint)
                placements[dim.view] = existing, _graphics(adapter.com, view, existing, False)
            existing, graphics = placements[dim.view]
            placed = _revise_ordinate_placement(dim, planned, existing)
            annotation, contract = _placed_dimension(sheet, placed, existing, graphics, midpoint, False)
            _tag(annotation, name)
        contracts[name], anchors[name], members[name] = contract, anchor, group
    recipe.update(dimensions=contracts, ordinate_holes=anchors, ordinate_members=members)
    return _write_recipe(doc, recipe, replace_existing=True)


def read_drawing(adapter, doc):
    recipe = _recipe(doc)
    source, model = model_reference(doc)
    if source.parent != Path(doc.FullName).resolve().parent:
        raise CadError(NATIVE_ERROR, f"Solid Edge drawing resolved a master outside its package: {source}")
    sheet = doc.ActiveSheet
    native_views = list(_items(sheet.DrawingViews))
    views = [_tag_value(view) for view in native_views]
    if (sorted(views) != sorted(recipe["views"]) or any(not view.IsUpToDate or
            Path(view.ModelLink.ModelDocument.FullName).resolve() != source for view in native_views)):
        raise CadError(NATIVE_ERROR, "Solid Edge drawing lost a planned view, its model link, or needs regeneration")
    size = _mm((sheet.SheetSetup.SheetWidth, sheet.SheetSetup.SheetHeight))
    if math.dist(size, recipe["sheet_size"]) > TOLERANCE_MM:
        raise CadError(NATIVE_ERROR, "Solid Edge drawing sheet size differs from the plan")
    metrics = adapter._read(model)
    if metrics["kind"] != recipe.get("model_kind", "part"):
        raise CadError(NATIVE_ERROR, "Solid Edge drawing master has the wrong document type")
    if metrics["kind"] == "assembly":
        verify_package(model)
    by_name = dict(zip(views, native_views))
    section = _read_assembly_section(adapter.com, by_name, model, recipe.get("section"))
    bom = _read_parts_list(doc, source, metrics, recipe)
    balloons = _read_balloons(adapter.com, sheet, model, recipe)
    if recipe.get("shaft"):
        from .shaft_drawing import inspect

        dimensions, section = inspect(adapter, sheet, by_name["front"], metrics, recipe)
    else:
        dimensions = _read_dimensions(adapter, sheet, metrics, recipe)
    return {"source": "cad", "kind": "drawing", "file": str(Path(doc.FullName).resolve()), "references": [str(source)],
            "unresolved_references": [], "views": views, "view_count": len(views), "dimensions": dimensions, "dangling": 0,
            **_drawing_text(adapter, doc, sheet, recipe), "parts_list": bom, "balloons": balloons, "section": section}


def _drawing_text(adapter, doc, sheet, recipe):
    note_details = [note for _, note in _draft_notes(adapter, sheet, recipe)]
    notes = [note["text"] for note in note_details]
    if Counter(recipe["notes"]) - Counter(notes):
        raise CadError(NATIVE_ERROR, "Solid Edge drawing lost title, technical, or revision text")
    revision = recipe.get("revision")
    if revision is not None:
        number = revision["number"]
        title_roles = {key: [note["text"] for note in note_details if note["role"] == key] for key in (DESIGNER_BOX, REVISION_BOX)}
        if title_roles[DESIGNER_BOX] != [recipe["notes"][3]] or title_roles[REVISION_BOX] != ([f"版本 {number}"] if number else []):
            raise CadError(NATIVE_ERROR, "Solid Edge did not retain the original title fields")
        table, editable = read_table(adapter, doc, revision["table"])
        if max(0, len(table) - 1) != recipe["revision_rows"]:
            raise CadError(NATIVE_ERROR, "Solid Edge native revision row count did not persist")
    else:
        number, table, editable = "", [], False
    tables = other_tables(doc, revision["table"] if revision else None)
    return {"notes": notes, "note_details": note_details, "revision": number, "revision_rows": recipe["revision_rows"],
            "revision_table": table, "revision_table_editable": editable, "other_tables": tables}


def plate_drawing_content(adapter, doc):
    sheet = doc.ActiveSheet
    layout = [(_tag_value(view), round(float(view.ScaleFactor), 9),
               tuple(round(value, 5) for value in _mm(adapter.com.values(view, "GetOrigin", sizes=(0, 0)))))
              for view in _items(sheet.DrawingViews)]
    return layout, _drawing_text(adapter, doc, sheet, _recipe(doc))


def verify_drawing_preserved(before, after, *, changing_revision=False):
    def same(first, second):
        if isinstance(first, float):
            return isinstance(second, (int, float)) and math.isclose(first, second, rel_tol=0, abs_tol=1e-5)
        if isinstance(first, dict):
            return (isinstance(second, dict) and first.keys() == second.keys()
                    and all(same(value, second[key]) for key, value in first.items()))
        if isinstance(first, (list, tuple)):
            return (isinstance(second, (list, tuple)) and len(first) == len(second)
                    and all(same(x, y) for x, y in zip(first, second)))
        return first == second

    fields = ("views", "dimensions", "balloons", "parts_list", "section", "other_tables")
    if any(not same(before[field], after[field]) for field in fields):
        raise CadError(NATIVE_ERROR, "Solid Edge revision publication changed drawing views, associations or tables")

    def notes(report):
        return Counter((note["text"], note["role"], tuple(note["origin_mm"]), note["layer"])
                       for note in report["note_details"]
                       if not changing_revision or not (note["role"] in {DESIGNER_BOX, REVISION_BOX}
                                                       or note["role"].startswith(LEGACY_REVISION)))

    if notes(before) != notes(after):
        raise CadError(NATIVE_ERROR, "Solid Edge revision publication changed existing drawing notes")


def _read_dimensions(adapter, sheet, metrics, recipe):
    dimensions = []
    for annotation in _items(sheet.Dimensions):
        name = _tag_value(annotation)
        if name not in recipe["dimensions"]:
            raise CadError(NATIVE_ERROR, f"Solid Edge lost the identity of a planned dimension: {name!r}")
        kind, view, expected, count = recipe["dimensions"][name]
        if kind == "linear":
            expected = metrics["bbox_mm"]["xyz".index(name[-1])]
        elif kind == "diameter":
            holes = [hole for hole in metrics["holes"] if hole["name"] == name]
            if len(holes) != count or not holes:
                raise CadError(NATIVE_ERROR, f"Solid Edge drawing hole count changed for {name}")
            expected = holes[0]["diameter_mm"]
        elif reference := recipe.get("ordinate_holes", {}).get(name):
            expected = _hole_ordinate(name, reference, metrics)
            members = recipe.get("ordinate_members", {}).get(name, [reference])
            if reference not in members or any(not math.isclose(_hole_ordinate(name, member, metrics), expected,
                                                                 rel_tol=0, abs_tol=GEOMETRY_TOLERANCE) for member in members):
                raise CadError(NATIVE_ERROR, f"Solid Edge ordinate {name} no longer locates every original hole")
        related = adapter.com.related_count(annotation)
        associated = annotation.StatusOfDimension in DIMENSION_ATTACHED and related >= (max(1, count) if kind == "linear" else 1)
        nominal = not (annotation.OverrideString or "").strip()
        value = float(annotation.Value) / MM
        if (not associated or not nominal or not math.isfinite(value)
                or not math.isclose(value, expected, rel_tol=0, abs_tol=TOLERANCE_MM)):
            raise CadError(NATIVE_ERROR, f"Solid Edge dimension {name} is detached, overridden or differs from the model")
        row = {"name": name, "view": view, "kind": kind, "value_mm": value, "associative": associated, "nominal": nominal}
        if kind == "diameter":
            row.update(prefix=(annotation.PrefixString or "").strip(), suffix=(annotation.SuffixString or "").strip())
            if (row["prefix"], row["suffix"]) != (f"{count}×" if count > 1 else "", "通"):
                raise CadError(NATIVE_ERROR, f"Solid Edge lost the through-hole label for {name}")
        dimensions.append(row)
    if sorted(row["name"] for row in dimensions) != sorted(recipe["dimensions"]):
        raise CadError(NATIVE_ERROR, "Solid Edge drawing lost planned dimensions")
    return dimensions
