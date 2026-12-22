"""Place and verify native process notes attached to a part face."""
from __future__ import annotations

from dataclasses import replace
import json
import math

from ...detailing import text_width
from . import table_layout
from .executor import MM, OpFailed, drawing_sheets_in_order, view_notes
from .hole_note_print import note_line_geometry
from .part_drawing_geometry import _transform_point
from .sheet_format import set_font

MARKER = "CADMCP_FACE_NOTES"
POINT_TOL = .02 * MM
TEXT_HEIGHT = 2.55 * MM


def _visible_face(ex, view, point, ref):
    matches = []
    for component in view.GetVisibleComponents() or ():
        for raw in view.GetVisibleEntities2(component, ex.c.swViewEntityType_Face) or ():
            hit = ex._qi(raw, "Face2").GetClosestPointOn(*point)
            if hit and math.dist(point, hit[:3]) <= POINT_TOL:
                matches.append((raw, hit[:3]))
    if len(matches) != 1:
        raise OpFailed(f"{ref}: expected one visible face at the model point in {view.Name}; found {len(matches)}")
    return matches[0]


def _read_note(ex, view, note, binding):
    annotation = ex._qi(note.GetAnnotation(), "Annotation")
    entities = ex._native_annotation_targets(annotation)
    types = ex._annotation_entity_types(annotation)
    face_type = ex._k("swSelFACES", 2)
    if (not ex._native_annotation_visible(annotation) or len(entities) != 1 or tuple(types) != (face_type,)
            or annotation.GetLeaderCount() != 1 or annotation.GetLeaderStyle() != binding["style"]):
        raise OpFailed(f"{binding['ref']}: expected a visible and non-dangling face leader")
    text = note.GetText()
    if "".join(text.splitlines()) != binding["text"]:
        raise OpFailed(f"{binding['ref']}: the saved face note text changed")
    leader = annotation.GetLeaderPointsAtIndex(0)
    if not leader or len(leader) < 6:
        raise OpFailed(f"{binding['ref']}: face leader has no readable tip")
    point = _transform_point(ex, view.ModelToViewTransform.Inverse(), leader[-3:])
    face = ex._qi(entities[0], "Face2")
    hit = face.GetClosestPointOn(*point)
    planned = [value * MM for value in binding["point"]]
    if not hit or math.dist(point, hit[:3]) > POINT_TOL or math.dist(point, planned) > POINT_TOL:
        raise OpFailed(f"{binding['ref']}: face leader tip moved off its planned model point")
    return {"ref": binding["ref"], "id": binding["id"], "text": text, "view": view.Name,
            "attached": True, "leader_style": binding["style"],
            "tip_mm": [round(v / MM, 5) for v in point], "face_normal": [round(v, 6) for v in face.Normal or ()]}


def insert(ex, notes, frame_left):
    sheet, = ex._qi(ex.model, "DrawingDoc").GetViews()
    space = table_layout.read(ex, sheet, frame_left=frame_left * MM, include_frame=True)
    outlines = {view.Name: view.GetOutline() for view in sheet[1:]}
    bindings = []
    for item in notes:
        view = ex.views[item["view"]]
        ref = item["ref"]
        point = [value * MM for value in item["point"]]
        if not ex.model.ActivateView(view.Name):
            raise OpFailed(f"{ref}: could not activate {view.Name}")
        raw, hit = _visible_face(ex, view, point, ref)
        transform = view.ModelToViewTransform
        tip = _transform_point(ex, transform, hit)
        lines = item["text"].splitlines()
        width = max(text_width(line, TEXT_HEIGHT) for line in lines) + 4 * MM
        height = (len(lines) * 1.8 * TEXT_HEIGHT) + 3 * MM
        left, _, right, _ = outlines[view.Name]
        x = left - width - 5 * MM if tip[0] < (left + right) / 2 else right + 5 * MM
        box = space.place((x, tip[1] + 4 * MM), width, height, label=ref)

        ex.model.ClearSelection2(True)
        try:
            manager = ex.model.SelectionManager
            data = manager.CreateSelectData()
            data.View = view
            if not ex._qi(raw, "Entity").Select4(False, data) or not manager.SetSelectionPoint2(1, -1, *tip):
                raise OpFailed(f"{ref}: could not select the face and leader tip in {view.Name}")
            face_type = ex._k("swSelFACES", 2)
            expected_target = ex._annotation_target_id(view, raw, face_type)
            note = ex._qi(ex.model.InsertNote("\r".join(lines)), "Note")
            if note is None:
                raise OpFailed(f"{ref}: SolidWorks did not create the face note")
            annotation = ex._qi(note.GetAnnotation(), "Annotation")
            style = ex._k("swBENT_LEADER", 3)
            set_font(ex, annotation, TEXT_HEIGHT)
            if (not annotation.SetPosition2(box[0] + 2 * MM, box[3] - 1.5 * MM, 0.)
                    or annotation.SetLeader3(style, annotation.GetLeaderSide(), True, False, False, False) < 0):
                raise OpFailed(f"{ref}: could not position the face note and bent leader")
            binding = {"ref": ref, "view": view.Name, "point": item["point"], "style": style,
                       "id": annotation.GetName(), "text": "".join(lines)}
            _read_note(ex, view, note, binding)
            [entity] = ex._native_annotation_targets(annotation)
            native_target = ex._annotation_target_id(view, entity, face_type)
            if not expected_target or not native_target or ex._same_annotation_target(expected_target, native_target) is not True:
                raise OpFailed(f"{ref}: native note did not attach to the selected face")
            bindings.append(binding)
        finally:
            ex.model.ClearSelection2(True)
        space = replace(space, obstacles=(*space.obstacles, box))
    ex.op_set_custom_properties({MARKER: json.dumps(bindings, separators=(",", ":"))})
    if len(read(ex, (sheet,))) != len(notes):
        raise OpFailed("SolidWorks did not register the face notes")


def _registered(ex, sheets):
    if not sheets or (extension := getattr(ex.model, "Extension", None)) is None:
        return []
    properties = extension.CustomPropertyManager("")
    if MARKER not in (properties.GetNames() or ()):
        return []
    bindings = json.loads(properties.Get6(MARKER, False)[2])
    lookup = {(item["view"], item["id"]): item for item in bindings}
    rows = {}
    for sheet in sheets:
        for view in sheet[1:]:
            for note in view_notes(ex, view):
                annotation = ex._qi(note.GetAnnotation(), "Annotation")
                key = view.Name, annotation.GetName()
                if binding := lookup.get(key):
                    if key in rows:
                        raise OpFailed(f"{binding['ref']}: the saved face note is ambiguous")
                    rows[key] = (sheet, view, note, binding)
    if rows.keys() != lookup.keys():
        raise OpFailed("SolidWorks lost a registered face note")
    return [rows[item["view"], item["id"]] for item in bindings]


def read(ex, sheets):
    return [_read_note(ex, view, note, binding) for _, view, note, binding in _registered(ex, sheets)]


def print_regions(ex, drawing, sheets):
    notes = _registered(ex, sheets)
    if not notes:
        return []
    pages = {id(sheet): (page, name)
             for page, (name, sheet) in enumerate(drawing_sheets_in_order(drawing, view_groups=sheets), 1)}
    regions = []
    for sheet, view, note, binding in notes:
        native = _read_note(ex, view, note, binding)
        page, name = pages[id(sheet)]
        annotation = ex._qi(note.GetAnnotation(), "Annotation")
        if annotation.Layer and not ex.model.GetLayerManager().GetLayer(annotation.Layer).Printable:
            raise OpFailed(f"{binding['ref']}: face note is on a non-printable layer")
        try:
            region = {"name": native["id"], "text": native["text"],
                      "bounds_mm": note_line_geometry(ex, note, annotation)["bounds_mm"]}
        except (AttributeError, ValueError, TypeError, getattr(ex.pythoncom, "com_error", OSError)):
            region = ex._note_print_region(note, native["id"], native["text"])
        regions.append({**region, "page": page, "sheet": name, "role": "face_note", "view": native["view"],
                        "ref": native["ref"], "tip_mm": native["tip_mm"]})
    return regions
