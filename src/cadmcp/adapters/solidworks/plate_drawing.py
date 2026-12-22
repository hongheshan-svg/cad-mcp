"""Keep SolidWorks plate hole locations on the original drawing."""
from __future__ import annotations

import json
import math
import re
from pathlib import Path

from ...detailing import VIEW_AXES, drawing_mass_label, vc, vrange
from ...ir.plate_revision import plate_holes
from . import gtol, plate_hole_table, plate_pitch
from .executor import MM, OpFailed, SW_ZH_CN_VIEWS
from .plate import TOL as GEOMETRY_TOL

MARKER = "CADMCP_PlateDrawing"
DIM_TOL = 0.0005001  # mm; the plan rounds coordinates to the nearest micrometer


def plan_groups(operations, plan):
    groups = [op.args for op in operations if op.op == "ordinate_dimensions"]
    if (plan.hole_table or plan.sections or not groups
            or any(group["view"] not in {"top", "bottom"} or group["orient"] not in {"h", "v"}
                   or not group["targets"] or any(not target["arc"] for target in group["targets"])
                   for group in groups)):
        return []
    views = {view.type: view for view in plan.views}
    return [{**group, "center": list(views[group["view"]].origin_on_sheet), "scale": views[group["view"]].scale}
            for group in groups]


def centers(part):
    return [[name, index, *xy] for (name, index), (xy, _) in sorted(plate_holes(part).items())]


def _key(name):
    # The last part of FullName can be the owning drawing, which changes on staging.
    return "@".join(name.split("@")[:2])


def _write(ex, recipe):
    ex.op_set_custom_properties({MARKER: json.dumps(recipe, separators=(",", ":"))})
    if read_recipe(ex) != recipe:
        raise OpFailed("SolidWorks did not save the plate ordinate recipe")


def read_recipe(ex):
    properties = ex.model.Extension.CustomPropertyManager("")
    if MARKER not in (properties.GetNames() or ()):
        return None
    recipe = json.loads(properties.Get6(MARKER, False)[2])
    if (recipe.get("version") != 1 or not (recipe.get("groups") or recipe.get("hole_table"))
            or not recipe.get("views") or not recipe.get("centers")):
        raise OpFailed("SolidWorks drawing has an invalid plate location recipe")
    return recipe


def _view_state(view):
    x, y = view.Position[:2]
    return [round(float(value), 9) for value in (x, y, view.ScaleDecimal, view.Angle)]


def _dimensions(ex, view):
    rows = {}
    for display in view.GetDisplayDimensions() or ():
        if (dimension := display.GetDimension2(0)) is None:
            continue
        key = _key(dimension.FullName)
        if key in rows:
            raise OpFailed(f"SolidWorks drawing dimension {key} is ambiguous")
        rows[key] = (display, ex._native_view_dimension(display, view))
    return rows


def record(ex, groups, hole_centers, table=None, pitches=()):
    readback = ex.readback.get("ordinate_groups", {})
    if any((group["view"], group["orient"]) not in readback for group in groups):
        return  # The failed native group already produces a D024 finding.
    generated_pitches = ex.readback.get("pitch_dimensions", {})
    if any(ref not in generated_pitches for ref in pitches):
        return
    recipe = _recipe(ex.views, hole_centers)
    if identity := ex.readback.get("plate_identity"):
        recipe["identity"] = identity
    if groups and ex.readback.get("plain_diameters"):
        recipe["plain_diameters"] = ex.readback["plain_diameters"]
    for group in groups:
        role, orient = group["view"], group["orient"]
        rows = readback[role, orient]
        if rows[0]["ref"] != group["datum_ref"] or len(rows) != 1 + len(group["targets"]):
            raise OpFailed(f"SolidWorks did not create a complete plate ordinate group for {role}/{orient}")
        planned = {target["ref"]: target["value_mm"] for target in group["targets"]}
        recipe["groups"].append(_group(group, _view_state(ex.views[role]), _key(rows[0]["name"]),
                                       {_key(row["name"]): planned[row["ref"]] for row in rows[1:]}))
    for group in recipe["groups"]:
        _verify_group(ex, ex.views[group["role"]], group)
    if pitches:
        recipe["pitches"] = {ref: plate_pitch.evidence(item, _key(generated_pitches[ref])) for ref, item in pitches.items()}
        for ref, expected in recipe["pitches"].items():
            plate_pitch.verify(ex, _dimensions(ex, ex.views[expected["view"]]), expected, ref)
    if table is not None:
        recipe["hole_table"] = plate_hole_table.bind(ex, _native_views(ex), ex.views[table["role"]], table)
    _write(ex, recipe)


def _recipe(views, hole_centers):
    return {"version": 1, "views": [[role, view.Name] for role, view in views.items()],
            "groups": [], "centers": hole_centers}


def _group(planned, state, datum, members):
    return {"role": planned["view"], "orient": planned["orient"], "datum": datum, "view_state": state,
            "plan_center": planned["center"], "plan_scale": planned["scale"], "members": members}


def _native_views(ex):
    sheets = ex._qi(ex.model, "DrawingDoc").GetViews() or ()
    if len(sheets) != 1 or len(sheets[0]) < 2:
        raise OpFailed("SolidWorks plate ordinate revision requires one drawing sheet")
    return sheets[0]


def legacy_views(ex, orientations):
    views = {}
    for view in _native_views(ex)[1:]:
        name = (view.GetOrientationName() or "").casefold()
        matches = [role for role, (orientation, angle) in orientations.items()
                   if name in {orientation.casefold(), SW_ZH_CN_VIEWS.get(orientation, orientation).casefold()}
                   and abs(math.remainder(math.degrees(view.Angle) - angle, 360)) <= 1e-4]
        if len(matches) > 1 or any(role in views for role in matches):
            raise OpFailed(f"SolidWorks legacy plate view {view.Name} has an ambiguous orientation")
        if matches:
            views[matches[0]] = view
    if not views:
        raise OpFailed("SolidWorks legacy plate drawing has no identifiable original model views")
    return views


def thickness_layout(ex, orientations):
    views = _native_views(ex)[1:]
    _, width, height = ex._qi(ex.model, "DrawingDoc").GetCurrentSheet().GetSize()
    return {
        "size_mm": [width / MM, height / MM],
        "views": {view.Name: {"outline_mm": [value / MM for value in view.GetOutline()],
                              "scale": float(view.ScaleDecimal)} for view in views},
        "roles": {role: view.Name for role, view in legacy_views(ex, orientations).items()},
    }


def recover(ex, views, groups, part, table=None, pitches=()):
    """Rebind an unrecorded drawing only while it still references the unchanged plate."""
    recipe = _recipe(views, centers(part))
    if table is not None:
        if (view := views.get(table["role"])) is None:
            raise OpFailed(f"SolidWorks legacy drawing is missing the registered {table['role']} hole table view")
        recipe["hole_table"] = plate_hole_table.bind(ex, _native_views(ex), view, table)
        return recipe
    holes = list(plate_holes(part).values())
    for planned in groups:
        role, orient = planned["view"], planned["orient"]
        if (view := views.get(role)) is None:
            raise OpFailed(f"SolidWorks legacy drawing is missing the registered {role} ordinate view")
        axis = VIEW_AXES[role]["hv".index(orient)]
        origin = vrange(part.bbox, axis)[0]
        values = [0., *(target["value_mm"] for target in planned["targets"])]
        candidates = [(key, display, row) for key, (display, row) in _dimensions(ex, view).items()
                      if row and row["kind"] == "ordinate" and _legacy_orientation(ex, display) == orient]
        bindings = {}
        for value in values:
            matched = [key for key, display, row in candidates if _matches(row, value)
                       and _legacy_witness(ex, display.GetAnnotation(), axis, origin, value, holes)]
            if len(matched) != 1 or matched[0] in bindings:
                raise OpFailed(f"SolidWorks legacy ordinate {view.Name}/{orient} at {value:g} mm is missing or ambiguous")
            bindings[matched[0]] = value
        datum = next(iter(bindings))
        del bindings[datum]
        state = _view_state(view)
        # The plan projects from the center of the stock. Legacy drawings only have the actual native center and scale.
        native_layout = {**planned, "center": [p / MM for p in state[:2]], "scale": state[2]}
        recipe["groups"].append(_group(native_layout, state, datum, bindings))
    if pitches:
        recipe["pitches"] = {ref: plate_pitch.bind(ex, _dimensions(ex, views[item["view"]]), item, ref)
                             for ref, item in pitches.items()}
    verify(ex, recipe)
    return recipe


def _legacy_orientation(ex, display):
    kind = display.Type2
    if kind == ex._k("swHorOrdinateDimension", 7):
        return "h"
    if kind == ex._k("swVertOrdinateDimension", 8):
        return "v"
    # Older display dimensions can report only swOrdinateDimension. A straight witness runs perpendicular to its axis.
    data = ex._qi(display.GetDisplayData(), "DisplayData")
    if data is None:
        return None
    directions = set()
    for index in range(data.GetLineCount()):
        line = data.GetLineAtIndex2(index)
        dx, dy = abs(line[7] - line[4]), abs(line[8] - line[5])
        if max(dx, dy) > MM and min(dx, dy) < 1e-7:
            directions.add("h" if dy > dx else "v")
    return next(iter(directions)) if len(directions) == 1 else None


def _legacy_witness(ex, annotation, axis, origin, value, holes):
    entities = ex._native_annotation_targets(annotation)
    types = annotation.GetAttachedEntityTypes() or ()
    for entity, kind in zip(entities, types):
        if not value and kind == ex._k("swSelVERTICES", 3):
            point = ex._qi(entity, "Vertex").GetPoint()
            if abs(vc(point, axis) / MM - origin) <= GEOMETRY_TOL:
                return True
        if kind != ex._k("swSelEDGES", 1):
            continue
        edge = ex._qi(entity, "Edge")
        curve = ex._qi(edge.GetCurve(), "Curve")
        if value and curve is not None and curve.IsCircle():
            circle = tuple(float(v) / MM for v in curve.CircleParams)
            if (abs(vc(circle[:3], axis) - origin - value) <= GEOMETRY_TOL
                    and any(math.dist(xy, circle[:2]) <= GEOMETRY_TOL and abs(dia - 2 * circle[6]) <= GEOMETRY_TOL
                            for xy, dia in holes)):
                return True
        if not value and curve is not None and curve.IsLine():
            ends = (ex._qi(edge.GetStartVertex(), "Vertex"), ex._qi(edge.GetEndVertex(), "Vertex"))
            if all(vertex is not None and abs(vc(vertex.GetPoint(), axis) / MM - origin) <= GEOMETRY_TOL for vertex in ends):
                return True
    return False


def _hole_ordinate_witness(ex, annotation, axis, origin, value, holes):
    if _legacy_witness(ex, annotation, axis, origin, value, holes):
        return True
    for entity, kind in zip(ex._native_annotation_targets(annotation), annotation.GetAttachedEntityTypes() or ()):
        if kind != ex._k("swSelEXTSKETCHSEGS", 24):
            continue
        # SolidWorks can attach a circle's ordinate to a diameter line through
        # its center. The line length can retain the original selection extent.
        segment = ex._qi(entity, "SketchSegment")
        if segment.GetType() != ex._k("swSketchLINE", 0):
            continue
        line = ex._qi(entity, "SketchLine")
        start, end = (ex._qi(point, "SketchPoint") for point in (line.GetStartPoint2(), line.GetEndPoint2()))
        a, b = (start.X / MM, start.Y / MM), (end.X / MM, end.Y / MM)
        if abs(vc(a, axis) - vc(b, axis)) <= GEOMETRY_TOL and math.dist(a, b) > GEOMETRY_TOL:
            center = tuple((lo + hi) / 2 for lo, hi in zip(a, b))
            if (abs(vc(center, axis) - origin - value) <= GEOMETRY_TOL
                    and any(math.dist(xy, center) <= GEOMETRY_TOL for xy, _ in holes)):
                return True
    return False


def _views(ex, recipe):
    native = {view.Name: view for view in _native_views(ex)[1:]}
    if any(name not in native for _, name in recipe["views"]):
        raise OpFailed("SolidWorks drawing lost one of its registered plate views")
    return {role: native[name] for role, name in recipe["views"]}


def _matches(row, value):
    return (row and row["kind"] == "ordinate" and row["associative"] and row["nominal"]
            and math.isclose(row["value_mm"], value, rel_tol=0, abs_tol=DIM_TOL))


def verify(ex, recipe, positions=None):
    views = _views(ex, recipe)
    for group in recipe["groups"]:
        _verify_group(ex, views[group["role"]], group)
    for ref, expected in recipe.get("pitches", {}).items():
        plate_pitch.verify(ex, _dimensions(ex, views[expected["view"]]), expected, ref)
    for item in plate_pitch.bound_groups(recipe):
        plate_pitch.plain_label(ex, _dimensions(ex, views[item["view"]]), item)
    if table := recipe.get("hole_table"):
        return plate_hole_table.verify(ex, _native_views(ex), table, positions)


def _verify_group(ex, view, group):
    rows = _dimensions(ex, view)
    expected = {group["datum"]: 0., **group["members"]}
    if any(not _matches(rows.get(key, (None, None))[1], value) for key, value in expected.items()):
        raise OpFailed(f"SolidWorks did not save the planned ordinate dimensions in {view.Name}/{group['orient']}")


def verify_current(ex, recipe=None, *, positions=None, refresh_sources=(), resize_sources=(), ordinate_labels=None):
    if recipe is None and (recipe := read_recipe(ex)) is None:
        return
    from .plate import read as read_plate

    if identity := recipe.get("identity"):
        from .plate_identity import verify as verify_identity

        verify_identity(ex, _native_views(ex)[1:], identity)
    views = _views(ex, recipe)
    role = recipe["hole_table"]["role"] if "hole_table" in recipe else recipe["groups"][0]["role"]
    view = views[role]
    model = view.ReferencedDocument
    if model is None:
        raise OpFailed("SolidWorks plate drawing has an unresolved master")
    source = Path(model.GetPathName()).resolve() if refresh_sources or resize_sources else None
    imported = source is not None and source in map(Path, refresh_sources)
    resize = source is not None and source in map(Path, resize_sources)
    drawing = ex.model
    try:
        ex.model = model
        report = read_plate(ex)
    finally:
        ex.model = drawing
    actual = {(hole["name"], hole.get("position_index")): hole for hole in (report or {}).get("holes", ())}
    plate_pitch.verify_master_groups(recipe, actual)
    expected = {(name, index): (x, y) for name, index, x, y in recipe["centers"]}
    same_holes = actual.keys() == expected.keys()
    refresh_ordinates = imported and "hole_table" not in recipe and not recipe.get("pitches")
    tolerance = DIM_TOL if refresh_ordinates else GEOMETRY_TOL
    result = None
    if not same_holes or any(math.dist(xy, actual[key]["center_mm"]) > tolerance for key, xy in expected.items()):
        if not same_holes or not refresh_ordinates:
            raise OpFailed("SolidWorks plate drawing has stale hole coordinates. Use cad_move_plate_holes to revise the drawing with its master.")
        previous_centers = recipe["centers"]
        _refresh_associative_ordinates(ex, views, recipe, actual, report["bbox_bounds_mm"])
        _write(ex, recipe)
        ex.readback["plate_ordinate_refresh"] = {"before_centers_mm": previous_centers,
                                                "after_centers_mm": recipe["centers"]}
    else:
        if table := recipe.get("hole_table"):
            plate_hole_table.verify_master(table, report["bbox_bounds_mm"], actual)
        result = verify(ex, recipe, positions)
    if ordinate_labels is not None and recipe.get("plain_diameters"):
        _print_ordinates(ex, views, recipe, actual, report["bbox_bounds_mm"], ordinate_labels)
    if imported or resize:
        finish = {}
        if imported and (weight := _refresh_literal_weight(ex, model)):
            finish["weight"] = weight
        if frames := gtol.clear_plate_borders(ex, _native_views(ex), views, report["bbox_bounds_mm"]):
            finish["frames"] = frames
        if finish:
            ex.readback["plate_finish_refresh"] = finish
    return result


def _print_ordinates(ex, views, recipe, actual, bounds, labels):
    """Recover original native attachments and text baselines on a cold re-export."""
    from .pitch_print import saved_label

    holes = [(hole["center_mm"], hole["diameter_mm"]) for hole in actual.values()]
    for group in recipe["groups"]:
        role, orient = group["role"], group["orient"]
        axis = VIEW_AXES[role]["hv".index(orient)]
        boundary = 2 * "xy".index(axis[-1]) + int(axis.startswith("-"))
        origin = -bounds[boundary] if axis.startswith("-") else bounds[boundary]
        rows = _dimensions(ex, views[role])
        for key, value in {group["datum"]: 0., **group["members"]}.items():
            display, row = rows.get(key, (None, None))
            if (not _matches(row, value) or _legacy_orientation(ex, display) != orient
                    or not _hole_ordinate_witness(ex, display.GetAnnotation(), axis, origin, value, holes)):
                raise OpFailed(f"{key}: saved ordinate no longer references the planned datum or hole")
            label = saved_label(ex, display, key, dict(prefix="", suffix="", value=value))
            labels.append(dict(label, view=role, name=key, orient=orient, value_mm=value))


def _refresh_literal_weight(ex, model):
    properties = ex.model.Extension.CustomPropertyManager("")
    if "Weight" not in (properties.GetNames() or ()):
        return
    _, raw, value, _, linked = properties.Get6("Weight", False)
    if linked or raw != value or not isinstance(value, str):
        return
    literal = re.fullmatch(r"\d+(?:\.(\d+))? (k?g)", value)
    if not literal:
        return
    mass = float(model.Extension.CreateMassProperty().Mass)
    if not math.isfinite(mass) or mass <= 0:
        raise OpFailed("SolidWorks did not return a valid mass for the revised plate")
    unit = literal[2]
    updated = drawing_mass_label(mass, decimals=3 if unit == "kg" else len(literal[1] or ""), unit=unit)
    if updated != value:
        ex.op_set_custom_properties({"Weight": updated})
        if properties.Get6("Weight", False)[2] != updated:
            raise OpFailed("SolidWorks did not update the revised plate drawing weight")
        return {"before": value, "after": updated, "mass_kg": mass}


def verify_saved_finish(ex, finish):
    if weight := finish.get("weight"):
        value = ex.model.Extension.CustomPropertyManager("").Get6("Weight", False)[2]
        if value != weight["after"]:
            raise OpFailed("SolidWorks saved a stale plate drawing weight")
    views = {view.Name: view for view in _native_views(ex)[1:]}
    for frame in finish.get("frames", ()):
        annotations = [ann for ann in views[frame["view"]].GetAnnotations() or () if ann.GetName() == frame["name"]]
        if len(annotations) != 1 or annotations[0].IsDangling() or annotations[0].GetType() != ex._k("swGTol", 5):
            raise OpFailed(f"SolidWorks lost revised tolerance frame {frame['name']}")
        annotation = annotations[0]
        native = ex._qi(annotation.GetSpecificAnnotation(), "Gtol")
        box = [value / MM for value in gtol.frame_box(native, annotation)]
        if math.dist(box, frame["frame_mm"]) > 0.02 or math.dist(native.GetAttachPos(), frame["attach_m"]) > 0.002 * MM:
            raise OpFailed(f"SolidWorks did not save revised tolerance frame {frame['name']} at its verified location")


def _refresh_associative_ordinates(ex, views, recipe, actual, bounds):
    groups = recipe["groups"]
    roles = {group["role"] for group in groups}
    if (len(roles) != 1 or not roles <= {"top", "bottom"} or len(groups) != 2
            or {group["orient"] for group in groups} != {"h", "v"}):
        raise OpFailed("SolidWorks native plate edit requires both registered ordinate groups in one hole view")

    view = views[next(iter(roles))]
    rows = _dimensions(ex, view)
    holes = [(hole["center_mm"], hole["diameter_mm"]) for hole in actual.values()]
    for group in groups:
        axis = VIEW_AXES[group["role"]]["hv".index(group["orient"])]
        boundary = 2 * "xy".index(axis[-1]) + int(axis.startswith("-"))
        origin = -bounds[boundary] if axis.startswith("-") else bounds[boundary]
        datum, zero = rows.get(group["datum"], (None, None))
        if not _matches(zero, 0.) or not _legacy_witness(ex, datum.GetAnnotation(), axis, origin, 0., holes):
            raise OpFailed(f"SolidWorks original ordinate datum {group['datum']} no longer measures the plate edge")
        required = {round(vc(xy, axis) - origin, 3) for xy, _ in holes}
        members = {}
        for key in group["members"]:
            display, row = rows.get(key, (None, None))
            value = round(row["value_mm"], 3) if row else 0.
            if (value <= 0 or not _matches(row, value)
                    or _legacy_orientation(ex, display) != group["orient"]
                    or not _hole_ordinate_witness(ex, display.GetAnnotation(), axis, origin, value, holes)):
                raise OpFailed(f"SolidWorks ordinate {key} does not measure its revised hole")
            members[key] = value
        if set(members.values()) != required or len(members) != len(required):
            raise OpFailed(f"SolidWorks native plate edit left incomplete ordinate coverage in {view.Name}/{group['orient']}. "
                           "Use cad_move_plate_holes if the change requires adding or removing coordinates.")
        group["members"] = members
    recipe["centers"] = [[name, index, *actual[name, index]["center_mm"]] for name, index, *_ in recipe["centers"]]
    verify(ex, recipe)


def table_tag_positions(ex, recipe):
    if table := recipe.get("hole_table"):
        return plate_hole_table.tag_positions(ex, _native_views(ex), table)
    return None


def revise(ex, recipe, groups, hole_centers, table=None, *, tag_positions=None, pitches=None):
    views = _views(ex, recipe)
    if table is not None and recipe["groups"]:
        return _convert_to_table(ex, views, recipe, hole_centers, table)
    by_group = {(group["view"], group["orient"]): group for group in groups}
    if by_group.keys() != {(group["role"], group["orient"]) for group in recipe["groups"]}:
        raise OpFailed("SolidWorks plate revision requires the original set of ordinate groups")
    ex.op_rebuild_drawing_views()
    for group in recipe["groups"]:
        role, orient = group["role"], group["orient"]
        _revise_group(ex, views[role], group, by_group[role, orient])
    if pitches or recipe.get("pitches"):
        _revise_pitches(ex, views, recipe, by_group, pitches or {})
    positions = None
    if saved_table := recipe.get("hole_table"):
        positions = plate_hole_table.revise(ex, _native_views(ex), views[saved_table["role"]], saved_table, table,
                                           recipe["centers"], hole_centers, tag_positions)
    recipe["centers"] = hole_centers
    verify(ex, recipe)
    _write(ex, recipe)
    return positions, None


def _convert_to_table(ex, views, recipe, hole_centers, plan):
    role = plan["role"]
    group = next((item for item in recipe["groups"] if item["role"] == role), None)
    if group is None:
        raise OpFailed("SolidWorks hole table needs an existing ordinate view of the plate")
    view = views[role]
    project = _projection(view, group, plan)
    ex.op_rebuild_drawing_views()
    managed = {}
    for item in recipe["groups"]:
        managed.setdefault(item["role"], []).extend(item["members"])
    for item in recipe.get("pitches", {}).values():
        managed.setdefault(item["view"], []).append(item["name"])
    # Delete the members first so a datum can only remove annotations that are still attached to it.
    for item in recipe["groups"]:
        managed[item["role"]].append(item["datum"])
    for key, names in managed.items():
        owner = views[key]
        if not ex.model.ActivateView(owner.Name):
            raise OpFailed(f"SolidWorks could not activate plate view {owner.Name}")
        for name in dict.fromkeys(names):
            if native := _dimensions(ex, owner).get(name):
                _delete_dimension(ex, native[0], name)
        if set(names) & _dimensions(ex, owner).keys():
            raise OpFailed("SolidWorks retained location dimensions replaced by the hole table")
    ex.views = views
    sheet = _native_views(ex)
    table, positions, space = plate_hole_table.insert(ex, sheet, view, plan, project)
    recipe.update(groups=[], pitches={}, hole_table=table, centers=hole_centers)
    _write(ex, recipe)
    return positions, space


def table_placement(ex, recipe, space=None):
    sheet = _native_views(ex)
    if space is not None:
        return plate_hole_table.verify_placement(ex, sheet, recipe["hole_table"], space)
    return plate_hole_table.actual_box(ex, sheet, recipe["hole_table"])


def _projection(view, group, planned):
    state, original = _view_state(view), group["view_state"]
    if state[2:] != original[2:]:
        raise OpFailed(f"SolidWorks cannot use the original ordinate geometry in {view.Name}")
    scale = group["plan_scale"] / planned["scale"]
    center = [p + (new - old) / MM for p, new, old in zip(group["plan_center"], state, original)]

    def to_original(point):
        return [old + (p - new) * scale for old, p, new in zip(center, point, planned["center"])]

    return to_original


def _revise_group(ex, view, group, planned):
    if not ex.model.ActivateView(view.Name):
        raise OpFailed(f"SolidWorks could not activate plate view {view.Name}")
    project = _projection(view, group, planned)
    rows = _dimensions(ex, view)
    datum, zero = rows.get(group["datum"], (None, None))
    if not _matches(zero, 0.):
        raise OpFailed(f"SolidWorks lost the original ordinate datum {group['datum']}")
    members = {}
    obsolete = dict.fromkeys(group["members"])
    for target in planned["targets"]:
        value = target["value_mm"]
        candidates = [key for key in obsolete if _matches(rows.get(key, (None, None))[1], value)]
        if candidates:
            # Keep an existing witness when its current value still represents a required coordinate.
            key = min(candidates, key=lambda key: abs(rows[key][1]["value_mm"] - value))
            del obsolete[key]
        else:
            point = project(target["point"])
            ex.model.ClearSelection2(True)
            try:
                selected = datum.GetAnnotation().Select3(False, None)
                if not selected:
                    name = ex._qi(datum, "DisplayDimension").GetNameForSelection()
                    selected = bool(name) and ex.model.Extension.SelectByID2(
                        name, "DIMENSION", 0, 0, 0, False, 0, None, 0)
                if not selected:
                    raise OpFailed(f"SolidWorks could not select the original ordinate datum {group['datum']}")
                if not ex._select_drawing_entity(view.Name, target["ref"], point, ("EDGE",), 2, arc=True):
                    raise OpFailed(f"SolidWorks could not attach {target['ref']} to the original ordinate datum")
                ex.model.EditOrdinate()
            finally:
                ex.model.SetPickMode()
                ex.model.ClearSelection2(True)
            updated = _dimensions(ex, view)
            added = updated.keys() - rows.keys()
            if len(added) != 1:
                raise OpFailed(f"SolidWorks did not create exactly one native ordinate for {target['ref']}")
            [key] = added
            if not _matches(updated[key][1], value):
                raise OpFailed(f"SolidWorks did not create the planned ordinate {target['ref']}")
            rows = updated
        members[key] = value
    for key in obsolete:
        if key not in rows:
            raise OpFailed(f"SolidWorks lost the registered ordinate {key}")
        _delete_dimension(ex, rows[key][0], key)
    if obsolete.keys() & _dimensions(ex, view).keys():
        raise OpFailed("SolidWorks retained obsolete plate ordinate dimensions")
    group["members"] = members


def _delete_dimension(ex, display, key):
    ex.model.ClearSelection2(True)
    try:
        if not display.GetAnnotation().Select3(False, None) or not ex.model.Extension.DeleteSelection2(0):
            raise OpFailed(f"SolidWorks could not remove obsolete dimension {key}")
    finally:
        ex.model.ClearSelection2(True)


def _revise_pitches(ex, views, recipe, by_group, planned):
    ex.views = views
    original = recipe.get("pitches", {})
    registered = {(g["role"], g["orient"]): g for g in recipe["groups"]}
    updated = {}
    for ref, item in planned.items():
        role = item["view"]
        view = views[role]
        old = original.get(ref)
        rows = _dimensions(ex, view)
        native = rows.get(old["name"], (None, None)) if old and old["view"] == role else (None, None)
        if plate_pitch.matches(ex, native, item, affixes=False):
            display = native[0]
            if plate_pitch.text(ex, display) != (item["prefix"], item["suffix"]):
                ex._set_dimension_affixes(display, item["prefix"], item["suffix"])
            name = old["name"]
        else:
            key = role, item["orient"]
            project = _projection(view, registered[key], by_group[key])
            args = item["args"]
            position = project(args["pos"])
            if native[0] is not None and old["orient"] == item["orient"]:
                position = [p / MM for p in native[0].GetAnnotation().GetPosition()[:2]]
            ex.op_overall_dimension(**{**args, "pts": [project(point) for point in args["pts"]], "pos": position})
            name = _key(ex.readback["pitch_dimensions"][ref])
            if name in rows:
                raise OpFailed(f"SolidWorks did not create a distinct hole-row pitch {ref}")
        updated[ref] = plate_pitch.evidence(item, name)
        plate_pitch.verify(ex, _dimensions(ex, view), updated[ref], ref)
    for ref, old in original.items():
        if ref in updated and (old["view"], old["name"]) == (updated[ref]["view"], updated[ref]["name"]):
            continue
        view = views[old["view"]]
        native = _dimensions(ex, view).get(old["name"])
        if native is None or not ex.model.ActivateView(view.Name):
            raise OpFailed(f"SolidWorks lost registered hole-row pitch {ref} before removal")
        _delete_dimension(ex, native[0], old["name"])
        if old["name"] in _dimensions(ex, view):
            raise OpFailed(f"SolidWorks retained obsolete hole-row pitch {ref}")
    recipe["pitches"] = updated


def content(ex, recipe, *, replacing_locations=False):
    """Snapshot layout and annotations outside the managed edits."""
    managed = {}
    names = dict(recipe["views"])
    for group in recipe["groups"]:
        keys = managed.setdefault(names[group["role"]], set())
        keys.update(group["members"])
        if replacing_locations:
            keys.add(group["datum"])
    for pitch in recipe.get("pitches", {}).values():
        managed.setdefault(names[pitch["view"]], set()).add(pitch["name"])
    sheet = _native_views(ex)
    table_owner, editable_cells, movable_notes = None, set(), set()
    if hole_table := recipe.get("hole_table"):
        table_owner, editable_cells = plate_hole_table.edited_cells(ex, sheet, hole_table)
        movable_notes = {row["tag"] for row in hole_table["rows"]}
        if replacing_locations:
            movable_notes.add("X0 Y0")
    return _sheet_content(ex, sheet, managed, replacing_locations, table_owner, editable_cells, movable_notes)


def assembly_drawing_content(ex, *, resizing=False, ignored_notes=None):
    drawing = ex._qi(ex.model, "DrawingDoc")
    names = list(drawing.GetSheetNames() or ())
    sheets = drawing.GetViews() or ()
    return (names, [_sheet_content(ex, sheet, {}, False, None, (), (), resizing=resizing,
                                   ignored_notes=ignored_notes.get(name, ()) if ignored_notes is not None else None)
                    for name, sheet in zip(names, sheets, strict=True)])


def visible_bom_balloons(ex, sheet, check_target=None):
    sheet_balloons = []
    for view in sheet[1:]:
        note = view.GetFirstNote()
        while note is not None:
            is_balloon = getattr(note, "IsBomBalloon", None)
            if is_balloon is not None and is_balloon():
                annotation = ex._qi(note.GetAnnotation(), "Annotation")
                if not ex._native_annotation_visible(annotation):
                    note = note.GetNext()
                    continue
                targets = set()
                for entity in ex._native_annotation_targets(annotation):
                    owner = getattr(ex._qi(entity, "Entity"), "GetComponent", None)
                    component = owner() if owner is not None else None
                    if name := getattr(component or entity, "Name2", ""):
                        if check_target:
                            check_target(str(note.GetText()).strip(), component or entity)
                        targets.add(str(name))
                    else:
                        # One unresolved leader invalidates the whole balloon.
                        targets.clear()
                        break
                sheet_balloons.append({"view": view.Name, "item": str(note.GetText()).strip(), "occurrences": sorted(targets)})
            note = note.GetNext()
    return sheet_balloons


def assembly_bom(ex, sheets, *, table_layouts=None):
    from ...native_bom import review_parts_only_drawing
    from .bom import parts_only_members
    from .table_layout import bom_table_layout, bom_tables

    tables, balloons = [], []
    reviews, review_errors = [], []
    for page, sheet in enumerate(sheets, 1):
        sheet_reviews = []
        table_count = 0
        for view, table in bom_tables(ex, sheet):
            table_count += 1
            tables.append({"view": view.Name, "cells": [[str(table.DisplayedText2(r, c, True))
                           for c in range(table.TotalColumnCount)] for r in range(table.TotalRowCount)]})
            if table_layouts is not None and (layout := bom_table_layout(ex, table, page, view)) is not None:
                table_layouts.append(layout)
            try:
                if review := parts_only_members(ex, table):
                    sheet_reviews.append(review)
            except OpFailed as error:
                review_errors.append({"view": view.Name, "error": str(error)})
        sheet_balloons = visible_bom_balloons(ex, sheet)
        balloons.extend(sheet_balloons)
        linked_tables = {view.Name: view.GetKeepLinkedToBOMName() for view in sheet[1:]
                         if sheet_reviews and table_count > 1 and view.GetKeepLinkedToBOM()}
        for review in sheet_reviews:
            candidates = sheet_balloons if table_count == 1 else [
                row for row in sheet_balloons if linked_tables.get(row["view"]) == review["feature"]]
            try:
                reviews.append({"feature": review["feature"], "configuration": review["configuration"],
                                **review_parts_only_drawing(review["rows"], candidates)})
            except ValueError as error:
                review_errors.append({"feature": review["feature"], "error": str(error)})
    return {"tables": tables, "balloons": sorted(balloons, key=lambda row: (row["view"], row["item"], row["occurrences"])),
            **({"parts_only_review": reviews} if reviews else {}),
            **({"parts_only_review_errors": review_errors} if review_errors else {})}


def _dimension_text_position(ex, view, display, row, annotation, *, resizing):
    position = annotation.GetPosition()
    if not resizing or not row or row["kind"] != "linear" or not row["associative"]:
        return position
    try:
        dimension = ex._qi(display.GetDimension2(0), "Dimension")
        references = dimension.ReferencePoints
        if not isinstance(references, (tuple, list)) or len(references) < 2:
            return position
        points = [ex._qi(point, "MathPoint").ArrayData for point in references[:2]]
        if any(len(point) != 3 or not all(math.isfinite(value) for value in point) for point in points):
            return position
        if math.dist(*points) < 1e-12:
            return position
        midpoint = ex.math.CreatePoint([(a + b) / 2 for a, b in zip(*points)])
        projected = midpoint.MultiplyTransform(view.ModelToViewTransform).ArrayData
        if len(projected) != 3 or not all(math.isfinite(value) for value in projected):
            return position
        # Native text follows its witness midpoint when an endpoint moves.
        # Keep its offset from that geometry, including the perpendicular
        # placement; manual drags and unrelated layout changes still differ.
        return (round(position[0] - projected[0], 9), round(position[1] - projected[1], 9), position[2])
    except (AttributeError, TypeError, ValueError, getattr(getattr(ex, "pythoncom", None), "com_error", OSError)):
        return position  # Missing geometry retains the strict sheet-coordinate check.


def _note_position(ex, note, annotation, *, resizing):
    position = annotation.GetPosition()
    if not resizing:
        return position
    try:
        if (not note.IsBomBalloon() or annotation.IsDangling() or annotation.GetLeaderCount() != 1
                or len(ex._native_annotation_targets(annotation)) != 1):
            return position
        points = annotation.GetLeaderPointsAtIndex(0)
        arrow = note.GetArrowHeadAtIndex(0)
        if (not isinstance(points, (tuple, list)) or len(points) != 6
                or not isinstance(arrow, (tuple, list)) or len(arrow) != 9
                or not all(math.isfinite(value) for value in (*points, *arrow, *position))
                or not any(math.dist(arrow[:3], endpoint) <= 1e-9 for endpoint in (points[:3], points[3:]))):
            return position
        # SolidWorks recomputes the junction at the balloon border on rebuild.
        # For a single-segment leader, protect the arrow tip relative to the
        # balloon center and retain the native balloon and leader styles.
        offset = tuple(round(tip - center, 9) for tip, center in zip(arrow[:3], position, strict=True))
        return ("attached_bom_leader", offset, note.GetBalloonStyle(), note.GetBalloonSize(),
                annotation.GetLeaderStyle(), tuple(arrow[6:]))
    except (AttributeError, TypeError, ValueError, getattr(getattr(ex, "pythoncom", None), "com_error", OSError)):
        return position


def _balloon_dimension_state(fields, position):
    """Use the same sub-nanometre resolution for values (mm) and paper positions (m)."""
    if fields and isinstance(fields.get("value_mm"), float):
        fields = {**fields, "value_mm": round(fields["value_mm"], 9)}
    if position is not None:
        position = tuple(round(v, 12) for v in position)
    return fields, position


def _sheet_content(ex, sheet, managed, replacing_locations, table_owner, editable_cells, movable_notes, *,
                   resizing=False, ignored_notes=None):
    result = []
    for index, view in enumerate(sheet):
        dimensions = []
        for key, (display, row) in _dimensions(ex, view).items():
            if key not in managed.get(view.Name, ()):
                annotation = display.GetAnnotation()
                ignored = {"name", "value_mm"} if resizing else {"name"}
                fields = {k: value for k, value in row.items() if k not in ignored} if row else None
                position = _dimension_text_position(ex, view, display, row, annotation, resizing=resizing)
                if ignored_notes is not None and not resizing:
                    # A balloon move forces a rebuild. Last-bit drift of a
                    # projected span must not obscure actual content changes.
                    fields, position = _balloon_dimension_state(fields, position)
                dimensions.append((key, fields, position, annotation.IsDangling()))
        notes = []
        note = view.GetFirstNote()
        while note is not None:
            if replacing_locations and movable_notes and note.GetText() in movable_notes:
                note = note.GetNext()
                continue
            annotation = note.GetAnnotation()
            if ignored_notes and (view.Name, annotation.GetName()) in ignored_notes:
                note = note.GetNext()
                continue
            formats = []
            for i in range(annotation.GetTextFormatCount()):
                fmt = annotation.GetTextFormat(i)
                formats.append((annotation.GetUseDocTextFormat(i), fmt.TypeFaceName, fmt.CharHeight,
                                fmt.Bold, fmt.Italic, fmt.Underline))
            position = (None if movable_notes and note.GetText() in movable_notes
                        else _note_position(ex, note, annotation, resizing=resizing))
            if ignored_notes is not None and position is not None and not resizing:
                # A drawing rebuild can change only the last few floating point bits.
                position = tuple(round(value, 9) for value in position)
            notes.append((note.PropertyLinkedText, position, annotation.IsDangling(), formats))
            note = note.GetNext()
        tables = []
        for tab_index, table in enumerate(view.GetTableAnnotations() or ()):
            if replacing_locations and (view.Name, tab_index) == table_owner:
                continue
            mask = editable_cells if (view.Name, tab_index) == table_owner else ()
            cells = tuple(tuple(None if (row, col) in mask else table.Text2(row, col, True)
                                for col in range(table.TotalColumnCount))
                          for row in range(table.TotalRowCount))
            widths = tuple(table.GetColumnWidth(c) for c in range(table.TotalColumnCount)) if mask else ()
            tables.append((table.Type, table.GetAnnotation().GetPosition(), cells, widths))
        result.append((view.Name, _view_state(view) if index else None, sorted(dimensions), notes, tables))
    return result
