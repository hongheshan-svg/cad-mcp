"""Bind rectangular tube dimensions to the intended wall in a SolidWorks drawing."""
import json
import math
from pathlib import Path

from ...detailing import FACE_N3, VIEW_AXES, vc
from ...errors import SPEC_INVALID, CadError
from ..native import NativeOp
from .executor import TUBE_ROWS as MARKER, OpFailed, standard_view_role
from .hole_note_print import _edge_circle, _matches_rim


def _rim(face, center, diameter):
    return dict(center_mm=list(center), axis=list(FACE_N3[face]), diameter_mm=diameter)


def _entry(dim, holes):
    # A rear projection mirrors X. Never infer which side was drilled from a
    # sheet coordinate: up to four coaxial rims project to the same circle.
    matches = []
    for h in holes:
        if h.face != dim.view:
            continue
        for inst in h.instances:
            uv = tuple(vc(inst.xyz, axis) for axis in VIEW_AXES[h.face])
            if dim.at and math.dist(uv, dim.at) <= .001:
                matches.append(_rim(h.face, inst.xyz, h.drill))
    if len(matches) != 1:
        raise CadError(SPEC_INVALID, f"{dim.ref}: expected one tube entry rim on {dim.view}")
    return matches[0]


def _corner_rim(profile, at, length):
    data = profile.data
    radius = data["corner_radius"]
    center = [math.copysign(data[side]/2 - radius, coord)
              for side, coord in zip(("width", "height"), at, strict=True)]
    return dict(center_mm=[*center, length], axis=[0, 0, 1], diameter_mm=2*radius)


def bind_tube_drawing(plan, part, ops):
    """Apply model-specific picks to fresh ops without mutating the shared drawing plan."""
    holes = {h.name: h for h in part.holes}
    pocket, = part.pockets
    dims = {(d.view, d.ref): d for d in plan.dims}
    notes = []
    pitches = {}
    for op in ops:
        a = op.args
        if op.op == "model_view" and a["view"] in VIEW_AXES:
            a["verify_role"] = True
        elif op.op == "overall_dimension":
            a.update(required=True, verify_nominal=True)
            if a.get("pitch"):
                name = a["ref"].removesuffix(".pitch")
                hole = holes[name]
                row = sorted(hole.instances, key=lambda i: vc(i.xyz, a["axis"]))
                if hole.face != a["view"] or len(row) < 3:
                    raise CadError(SPEC_INVALID, f"{name}: incorrect tube pitch view or row")
                a["tube_rims"] = [_rim(hole.face, i.xyz, hole.drill) for i in (row[0], row[-1])]
                pitches[name] = {k: a[k] for k in ("axis", "orient", "value", "prefix", "suffix")}
        elif op.op == "ordinate_dimensions":
            a["required"] = True
            for target in a["targets"]:
                if a["view"] == "top":
                    # The planned inner rectangle corner is virtual on a
                    # filleted section. Pick the middle of the straight side.
                    i = 0 if a["orient"] == "h" else 1
                    point = list(a["datum"])
                    point[i] = target["point"][i]
                    target["point"] = tuple(point)
                elif target["arc"]:
                    dim = dims[a["view"], target["ref"]]
                    target["opening_rim"] = _entry(dim, part.holes)
        elif op.op in ("leader_note", "through_hole_diameter"):
            ref, view = a["ref"], a["view"]
            if view == "top" and ref in ("corner_radius", pocket["name"]):
                profile = part.profile if ref == "corner_radius" else pocket["profile"]
                a.update(required=True, opening_rim=_corner_rim(profile, a["at_model"], part.thickness))
            elif ref in holes:
                dim = dims[view, ref]
                rim = _entry(dim, [holes[ref]])
                if op.op == "through_hole_diameter":
                    a.update(required=True, opening_rim=rim)
                else:
                    a.update(required=True, exit_rim=rim)
                    notes.append(dict(ref=ref, role=view, text=dim.text, rim=rim, tube_wall=True))
    if holes:
        # An equal-pitch dimension only references the two end holes. Preserve
        # every centre so a shifted or missing intermediate bore is detectable.
        rows = {h.name: dict(face=h.face, diameter=h.drill, centers=[list(i.xyz) for i in h.instances])
                for h in part.holes}
        recipe = dict(wall=(part.profile.data["width"] - pocket["profile"].data["width"])/2,
                      rows=rows, pitches=pitches, notes=notes)
        index = next(i for i, op in enumerate(ops) if op.op == "save_as")
        ops.insert(index, NativeOp("record_tube_rows", {"recipe": recipe}))
        export, = (op.args for op in ops if op.op == "export" and op.args["format"] == "pdf")
        export.update(reopen_saved=True, required=True)
        if notes:
            export.setdefault("reverse_counterbores", []).extend(notes)


def _view_sources(ex, recipe, sheets=None):
    """Resolve all model views before reading bodies from the active part configuration."""
    if sheets is None:
        sheets = ex._qi(ex.model, "DrawingDoc").GetViews() or ()
    needed = {"front", "top", *(row["face"] for row in recipe["rows"].values())}
    views = {}
    path = getattr(ex, "_tube_source", None)
    configuration = recipe.get("configuration")  # Earlier drawings did not persist the configuration.
    if "configuration" in recipe and (not isinstance(configuration, str) or not configuration.strip()):
        raise OpFailed("Invalid saved tube configuration")
    for sheet in sheets:
        for view in sheet[1:]:
            base = view
            source = view.ReferencedDocument
            while source is None and (base := base.GetBaseView()) is not None:
                source = base.ReferencedDocument
            if source is None:
                raise OpFailed("Tube drawing has an unresolved model view")
            model = ex._qi(source, "ModelDoc2")
            file = Path(model.GetPathName())
            if not file.is_absolute() or file.suffix.casefold() != ".sldprt":
                raise OpFailed("Tube drawing requires a saved part")
            file = file.resolve()
            if path is not None and file != path:
                raise OpFailed("Tube drawing views must reference the same saved part")
            path = file
            active = ex._qi(model.ConfigurationManager, "ConfigurationManager").ActiveConfiguration.Name
            name = view.ReferencedConfiguration or base.ReferencedConfiguration
            if (not isinstance(name, str) or not name.strip() or name != active
                    or configuration is not None and name != configuration):
                raise OpFailed("Tube view configuration differs from the active or recorded part configuration")
            configuration = name
            role = standard_view_role(view)
            if role in needed:
                if role in views:
                    raise OpFailed(f"Duplicate tube view: {role}")
                views[role] = view
    if needed.difference(views):
        raise OpFailed("Tube drawing lost a required end, front or entry view")
    # Keep the location in this operation only. Staging can move a part and its drawing together.
    ex._tube_source = path
    return views, configuration


def _literal(props):
    _, raw, resolved, was_resolved, linked = props.Get6(MARKER, False)
    if not raw or raw != resolved or not was_resolved or linked:
        raise OpFailed("Tube hole rows must be a saved literal property")
    return raw


def record(ex, recipe):
    _, config = _view_sources(ex, recipe)
    raw = json.dumps(dict(recipe, configuration=config), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    ex.op_set_custom_properties({MARKER: raw})
    if _literal(ex.model.Extension.CustomPropertyManager("")) != raw:
        raise OpFailed("SolidWorks did not record the complete tube hole rows")
    ex.readback[MARKER] = raw


def _verify_pitch(ex, view, name, pitch, rims):
    from .plate_pitch import DIM_TOL, text

    ordered = sorted(rims, key=lambda r: vc(r["center_mm"], pitch["axis"]))
    hits = 0
    for raw in view.GetDisplayDimensions() or ():
        display = ex._qi(raw, "DisplayDimension")
        if display.Type2 not in (2, 11 if pitch["orient"] == "h" else 12):
            continue
        row = ex._native_view_dimension(display, view)
        if (not row or not row["associative"] or not row["nominal"] or row["kind"] != "linear"
                or not math.isclose(row["value_mm"], pitch["value"], rel_tol=0, abs_tol=DIM_TOL)
                or text(ex, display) != (pitch["prefix"], pitch["suffix"])):
            continue
        annotation = ex._qi(display.GetAnnotation(), "Annotation")
        if tuple(ex._annotation_entity_types(annotation)) != (ex._k("swSelEDGES", 1),)*2:
            continue
        edges = [_edge_circle(ex, edge) for edge in ex._native_annotation_targets(annotation)]
        if len(edges) == 2 and any(_matches_rim(a, ordered[0]) and _matches_rim(b, ordered[-1])
                                   for a, b in (edges, edges[::-1])):
            hits += 1
    if hits != 1:
        raise OpFailed(f"{name}: expected one tube pitch with matching text and both entry edges")


def verify_saved(ex, *, sheets=None):
    """Check the current referenced solid, including holes without an individual dimension."""
    props = ex.model.Extension.CustomPropertyManager("")
    expected = ex.readback.get(MARKER)
    if MARKER not in (props.GetNames() or ()):
        if expected:
            raise OpFailed("Saved drawing lost its tube hole rows")
        return None
    try:
        raw = _literal(props)
        if expected and raw != expected:
            raise OpFailed("Saved drawing tube hole rows changed")
        recipe = json.loads(raw)
        if not recipe["rows"] or not 0 < recipe["wall"] < math.inf:
            raise ValueError
        # None signals a non-tube drawing to export_copy. A drawing without
        # individual callouts stores an empty list and still needs row checks.
        if not isinstance(recipe["notes"], list):
            raise ValueError
        views, _ = _view_sources(ex, recipe, sheets)
        doc = ex._qi(views["front"].ReferencedDocument, "PartDoc")
        body, = doc.GetBodies2(ex._k("swSolidBody", 0), False) or ()
        # Rounded profile arcs have Z axes. Only wall openings have X/Y axes.
        circles = [c for edge in ex._qi(body, "Body2").GetEdges() or ()
                   if (c := _edge_circle(ex, edge)) and abs(c["axis"][2]) < 1e-6]
        for name, group in recipe["rows"].items():
            face = group["face"]
            rims = [_rim(face, p, group["diameter"]) for p in group["centers"]]
            for i, rim in enumerate(rims, 1):
                inside = [x - recipe["wall"]*n for x, n in zip(rim["center_mm"], rim["axis"], strict=True)]
                for target in (rim, {**rim, "center_mm": inside}):
                    hits = [j for j, c in enumerate(circles) if _matches_rim(c, target)]
                    if len(hits) != 1:
                        raise OpFailed(f"{name}[{i}]: missing or ambiguous tube wall rim at {target['center_mm']}")
                    circles.pop(hits[0])
            if pitch := recipe["pitches"].get(name):
                _verify_pitch(ex, views[face], name, pitch, rims)
        if circles:
            raise OpFailed("Referenced tube has unexpected wall openings")
        ex.readback[MARKER] = raw
        return recipe["notes"]
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
        raise OpFailed("Cannot verify saved tube rows, entry views or single solid") from exc
