"""Check native plate dimensions on the reopened drawing before PDF publication."""
from __future__ import annotations

import hashlib
import re
from contextlib import closing
from types import SimpleNamespace

from ...detailing import VIEW_AXES, vc, vrange
from ...drawing_quality import verify_saved_hole_diameters
from ...drill_walls import drill_wall_plan, match_drill_walls, paired_support_taps
from . import pitch_print, plate_drawing, plate_pitch
from .executor import OpFailed, drawing_dimension_id, standard_view_role


def planned(plan, model, ops, *, open_slots=()):
    """Include dimensions in sectioned drawings that have no editable plate recipe."""
    diameters = [dict(ref=d.ref, view=d.view, text=d.text, extra={"toleranced_diameter": expected})
                 for d in plan.dims if (expected := (d.extra or {}).get("toleranced_diameter"))]
    roles = {d["view"] for d in diameters}
    roles.update(note["role"] for note in open_slots if "stepped_slot" in note)
    taps = {d.view for d in plan.dims if (d.extra or {}).get("through_tap")}
    roles.update(d.view for d in plan.dims if d.view in taps and "slot_angle_deg" in (d.extra or {}))
    planned_pitches = plate_pitch.planned(ops, model)
    roles.update(item["view"] for item in planned_pitches.values() if "through" in item)
    pilots = None
    if model.holes and paired_support_taps(model, model.holes[0]):
        hole = model.holes[0]
        if any(d.view == hole.face and (d.extra or {}).get("pilot_depth_note") for d in plan.dims):
            pilots = dict(view=hole.face, drills=drill_wall_plan(model))
            roles.add(hole.face)
    circles = []
    through = {}
    groove = None
    if (model.holes and len(model.pockets) == len(open_slots) and not model.bosses and model.profile.shape == "rect"
            and all(h.face == "top" and h.through and not (h.cbore or h.csink or h.slot or h.circular)
                    for h in model.holes)):
        circles = [(i.xyz[:2], h.drill) for h in model.holes for i in h.instances]
        through = plate_pitch.plain_groups(model, ops, planned_pitches)
        roles.update(item["view"] for item in through.values())
    elif (model.profile.shape == "rect" and not model.bosses and len(model.pockets) == 1
          and model.holes and all(h.face == "top" and h.through and h.cbore and not h.intermediate_recesses
                                  for h in model.holes)):
        # The top view of a sectioned channel plate locates the counterbores
        # by their outer rims and the shoulder by a straight edge or vertex.
        groove = next((op.args for op in ops if op.op == "groove_width_dimension"
                       and op.args["view"] == "top"), None)
        if groove:
            roles.add("top")
            circles = [(i.xyz[:2], h.cbore[0]) for h in model.holes for i in h.instances]
    elif any(note.get("stepped_slot", {}).get("both_levels") for note in open_slots):
        # Mixed circular and slot ordinates have different witness types.
        # Check the round bore diameters by their own attached edges.
        through = plate_pitch.plain_groups(model, ops, planned_pitches)
    if not roles and not open_slots:
        return None
    groups = []
    for op in ops:
        args = op.args
        if op.op == "ordinate_dimensions" and args["view"] in roles:
            values = {args["datum_ref"]: 0., **{t["ref"]: t["value_mm"] for t in args["targets"]}}
            group = dict(view=args["view"], orient=args["orient"], values=values)
            if circles and args["view"] == "top" and (groove or all(t["arc"] for t in args["targets"])):
                axis = VIEW_AXES["top"]["hv".index(args["orient"])]
                group.update(axis=axis, origin_mm=vrange(model.bbox, axis)[0])
                if groove and axis == groove["axis"]:
                    group["walls"] = {t["ref"]: vc(p, axis) for t in args["targets"] if not t["arc"]
                                      for p in groove["points"]
                                      if abs(vc(p, axis) - group["origin_mm"] - t["value_mm"]) <= plate_drawing.DIM_TOL}
            groups.append(group)
    pitches = {ref: {k: v for k, v in item.items() if k != "args"}
               for ref, item in planned_pitches.items()
               if item["view"] in roles and item["view"] in ("top", "bottom")}
    if not (diameters or groups or pitches or through or open_slots or pilots):
        return None
    return dict(diameters=diameters, groups=groups, pitches=pitches, circles=circles,
                **({"side_pilots": pilots} if pilots else {}),
                **({"through": through} if through else {}))


def _saved_pilots(ex, view, plan):
    """The reopened drawing may have loaded another revision or configuration."""
    from .hole_faces import _drill_walls

    doc = view.ReferencedDocument
    config = view.ReferencedConfiguration

    def check_source():
        if (not config or config != view.ReferencedConfiguration
                or config != doc.ConfigurationManager.ActiveConfiguration.Name or doc.GetSaveFlag()):
            raise OpFailed("Cannot verify side pilots against another configuration or an unsaved model")

    check_source()
    try:
        walls = _drill_walls(ex, doc, plan)
        check_source()
        if len(walls) != len(plan):
            raise ValueError("unexpected number of matching-diameter drilled walls")
        return match_drill_walls(plan, walls)
    except ValueError as exc:
        raise OpFailed(f"Saved side pilots: {exc}") from exc


def verify_saved(ex, expected):
    """Use the created ordinate and pitch IDs, never a pooled list of dimensions."""
    roles = {d["view"] for d in expected["diameters"] + expected["groups"]}
    roles.update(p["view"] for p in expected["pitches"].values())
    roles.update(item["view"] for item in expected.get("through", {}).values())
    if "annular" in expected:
        roles.add("front")
    if "floor_seat" in expected:
        roles.add("top")
    if pilots := expected.get("side_pilots"):
        roles.add(pilots["view"])
    sheet = plate_drawing._native_views(ex)
    sections = set()
    if master := expected.get("identity"):
        from .plate_identity import verify

        if not (identity := ex.readback.get("plate_identity")):
            raise OpFailed("Missing plate identity before drawing export")
        verify(ex, sheet[1:], identity, expected=master)
        sections = {section["name"] for section in identity.get("sections", {}).values()}
    views = {}
    for role in roles:
        matches = [v for v in sheet[1:] if v.Name not in sections and standard_view_role(v) == role]
        if len(matches) != 1:
            raise OpFailed(f"{role}: missing or ambiguous saved hole dimension view")
        views[role], = matches

    native = {role: plate_drawing._dimensions(ex, view) for role, view in views.items()}
    measured = []
    for role in {d["view"] for d in expected["diameters"]}:
        for display, row in native[role].values():
            if row and row["kind"] == "diameter":
                measured.append(ex._native_view_dimension(display, views[role], include_targets=True))
    plan = SimpleNamespace(dims=[SimpleNamespace(**d) for d in expected["diameters"]])
    try:
        diameters = verify_saved_hole_diameters(plan, measured)
    except ValueError as exc:
        raise OpFailed(str(exc)) from exc

    coordinates, ordinate_labels, used = [], [], set()
    for group in expected["groups"]:
        role, orient = group["view"], group["orient"]
        bindings = group.get("bindings", ex.readback.get("ordinate_groups", {}).get((role, orient), ()))
        names = {row["ref"]: drawing_dimension_id(row["name"]) for row in bindings}
        if len(names) != len(bindings) or names.keys() != group["values"].keys():
            raise OpFailed(f"{role}/{orient}: missing or duplicate ordinate bindings")
        for ref, value in group["values"].items():
            key = names[ref]
            display, row = native[role].get(key, (None, None))
            if (not key or (role, key) in used or not plate_drawing._matches(row, value)
                    or plate_drawing._legacy_orientation(ex, display) != orient):
                raise OpFailed(f"{ref}: incorrect saved ordinate or missing attachment")
            if ref in group.get("walls", {}):
                if not plate_drawing._legacy_witness(
                        ex, display.GetAnnotation(), group["axis"], group["walls"][ref], 0., ()):
                    raise OpFailed(f"{ref}: saved ordinate no longer references the planned groove wall")
            elif "axis" in group and not plate_drawing._hole_ordinate_witness(
                    ex, display.GetAnnotation(), group["axis"], group["origin_mm"], value, expected["circles"]):
                raise OpFailed(f"{ref}: saved ordinate no longer references the planned datum or hole")
            used.add((role, key))
            coordinates.append(dict(ref=ref, name=key, orient=orient, value_mm=row["value_mm"]))
            label = pitch_print.saved_label(ex, display, ref, dict(prefix="", suffix="", value=value))
            ordinate_labels.append(dict(label, view=role, name=key, orient=orient, value_mm=value))

    pitches, labels = {}, []
    for ref, item in expected["pitches"].items():
        key = drawing_dimension_id(ex.readback.get("pitch_dimensions", {}).get(ref))
        if not key:
            raise OpFailed(f"{ref}: missing pitch binding")
        labels.extend(plate_pitch.labels(ex, native[item["view"]], dict(item, name=key), ref))
        pitches[ref] = key
    for ref, item in expected.get("through", {}).items():
        key = item.get("name") or ex.readback.get("plain_diameters", {}).get(ref, {}).get("name")
        labels.append(plate_pitch.plain_label(ex, native[item["view"]], dict(item, name=key)))
    if "annular" in expected:
        from .annular_drawing import verify

        labels.extend(verify(ex, views, native, expected["annular"]))
    result = dict(diameters=diameters, coordinates=coordinates, ordinate_labels=ordinate_labels,
                  pitches=pitches, pitch_labels=labels)
    if "notch" in expected:
        from .notch_drawing import verify

        result["notch"] = verify(ex, views["top"], native["top"], coordinates, expected["notch"])
    if pilots:
        result["side_pilots"] = _saved_pilots(ex, views[pilots["view"]], pilots["drills"])
    if "floor_seat" in expected:
        from .floor_seat import verify

        result["floor_seat"] = verify(ex, views["top"], expected["floor_seat"])
        if lines := ex.readback.get("plate_identity", {}).get("saved_section_lines"):
            result["section_lines"] = lines
    return result


def _printed_count(runs, reading):
    """Read the contiguous prefix immediately left of a horizontal diameter value."""
    if reading["direction_deg"] != 0:
        raise ValueError("expected horizontal hole diameter text")
    x, y, _, top = reading["boxes_mm"]["nominal"]
    height = top - y
    nearby = [(right, left, text) for (left, bottom, right, upper), text in runs
              if x - 5 * height < right <= x and abs(bottom + upper - y - top) <= .8 * height]
    prefix = ""
    cursor = x
    for right, left, text in sorted(nearby, reverse=True):
        # SW can draw the diameter symbol as strokes in the gap, and may
        # split the quantity and multiplication sign into separate objects.
        gap = (2.4 if not prefix else .55) * height
        if cursor - right > gap:
            break
        if cursor < right or not text:
            raise ValueError("overlapping or unreadable hole quantity")
        prefix = "".join(text.split()) + prefix
        cursor = left
    match = re.fullmatch(r"([1-9][0-9]*)[×xX][ΦφØ⌀]?", prefix)
    if not match:
        raise ValueError(f"missing or ambiguous printed hole quantity: {prefix!r}")
    return int(match[1])


def verify_printed_counts(path, report, counts):
    """Associate visible quantities with the same PDF values used for the limits."""
    import pypdfium2 as pdfium
    from ...pdf_delivery import _contained_print_text, _PDFIUM_LOCK, MM_PER_POINT

    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != report["pdf_sha256"]:
        raise ValueError("PDF changed before checking hole quantities")
    with _PDFIUM_LOCK, closing(pdfium.PdfDocument(data)) as doc, closing(doc[0]) as page:
        w, h = page.get_size()
        runs = list(_contained_print_text(page, (0, 0, w * MM_PER_POINT, h * MM_PER_POINT)))
    checked = {}
    for group in report["groups"]:
        refs = group["refs"]
        if not counts.keys() & set(refs):
            continue
        quantities = {counts.get(ref) for ref in refs}
        if len(quantities) != 1 or len(group["readings"]) != len(refs):
            raise ValueError(f"{refs}: ambiguous hole quantities at a shared nominal value")
        for reading in group["readings"]:
            actual = _printed_count(runs, reading)
            if actual not in quantities:
                raise ValueError(f"{refs}: incorrect printed hole quantity {actual}")
        checked.update({ref: actual for ref in refs})
    if checked != counts:
        raise ValueError("missing repeated hole diameter in print")
    return checked
