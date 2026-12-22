"""Read the text region of printable SolidWorks hole notes."""

from math import dist, isfinite
import re

from .compile import HOLE_NOTE_SYMBOLS
from .executor import MM, OpFailed, drawing_sheets_in_order, standard_view_role, view_notes


_MARKUP = {markup: chr(code) for code, markup in HOLE_NOTE_SYMBOLS.items()}
_MARKUP_PATTERN = re.compile("|".join(map(re.escape, _MARKUP)))
_HOLE_START = re.compile(r"^\s*(?:两侧各\s*)?(?:\d+\s*[×xX]\s*)?(?:[ΦφØ⌀]|M\s*(?=\d)|<MOD-DIAM>|腰型孔\s*宽)")
_THROUGH_TAP = re.compile(
    r"^(?:两侧各\s*)?(?:\d+\s*[×xX]\s*)?M\s*\d+(?:\.\d+)?(?:\s*[×xX]\s*\d+(?:\.\d+)?)?"
    r"\s*-\s*\d+[A-Z](?:\d+[A-Z])?\s*通(?:孔)?(?:\s|$)")


def _text(value):
    return _MARKUP_PATTERN.sub(lambda match: _MARKUP[match[0]], str(value or ""))


def note_line_geometry(ex, note, annotation):
    if abs(float(getattr(note, "Angle", 0.0))) > .01:
        raise ValueError("Rotated note text needs a printed layout check")
    data = ex._qi(annotation.GetDisplayData(), "DisplayData")
    fragments = []
    for index in range(data.GetTextCount()):
        if text := _text(data.GetTextAtIndex(index)).strip():
            x, y = (float(value) / MM for value in data.GetTextPositionAtIndex(index)[:2])
            height = float(data.GetTextHeightAtIndex(index)) / MM
            fragments.append((x, y, height, text))
    if not fragments or not all(isfinite(value) for row in fragments for value in row[:3]):
        raise ValueError("Native note text coordinates are unavailable")
    fragments.sort()
    first_x, baseline, _, _ = fragments[0]
    right, top = (float(value) / MM for value in note.GetUpperRight()[:2])
    height = max(row[2] for row in fragments)
    if (not all(isfinite(value) for value in (right, top)) or right <= fragments[-1][0]
            or not 0 < height <= top - baseline or top - baseline > 2 * height
            or any(abs(y - baseline) > .2 for _, y, _, _ in fragments)):
        raise ValueError("Could not isolate a single horizontal line of native note text")
    return {"bounds_mm": [first_x, baseline, right, top], "height_mm": height,
            "fragments": [{"x_mm": x, "text": text} for x, _, _, text in fragments]}


def _leader_circle(ex, annotation):
    entities = ex._native_annotation_targets(annotation)
    if (annotation.GetLeaderCount() != 1 or len(entities) != 1
            or tuple(ex._annotation_entity_types(annotation)) != (ex._k("swSelEDGES", 1),)):
        raise ValueError("反面沉孔引线未唯一附着到模型边")
    circle = _edge_circle(ex, entities[0])
    if not circle:
        raise ValueError("反面沉孔引线未指向圆边")
    return circle


def _edge_circle(ex, entity):
    curve = ex._qi(ex._qi(entity, "Edge").GetCurve(), "Curve")
    if curve is None or not curve.IsCircle():
        return None
    params = curve.CircleParams
    if not params or len(params) != 7 or not all(isfinite(x) for x in params) or params[6] <= 0:
        raise ValueError("反面沉孔圆边的几何数据无效")
    return {"center_mm": [x / MM for x in params[:3]], "axis": list(params[3:6]), "diameter_mm": 2 * params[6] / MM}


def _matches_rim(actual, rim):
    # Circular edge orientation may reverse across rebuilds. Preserve all three
    # centre coordinates to distinguish coaxial edges at other depths.
    axis = rim["axis"]
    return (actual is not None and dist(actual["center_mm"], rim["center_mm"]) <= .001
            and abs(actual["diameter_mm"] - rim["diameter_mm"]) <= .001
            and min(dist(actual["axis"], axis), dist(actual["axis"], [-n for n in axis])) <= 1e-6)


def select_exit_rim(ex, view, ref, rim, *, index=1):
    """Keep a correct sheet pick, otherwise select the intended model edge in this view."""
    manager = ex.model.SelectionManager

    def selected():
        return (manager.GetSelectedObjectCount2(-1) == index
                and manager.GetSelectedObjectType3(index, -1) == ex._k("swSelEDGES", 1)
                and _matches_rim(_edge_circle(ex, manager.GetSelectedObject6(index, -1)), rim))

    if selected():
        return
    if index == 1:
        ex.model.ClearSelection2(True)
    elif manager.GetSelectedObjectCount2(-1) != index-1:
        raise OpFailed(f"{ref}: lost preceding ordinate selections")
    part = ex._qi(view.ReferencedDocument, "PartDoc")
    matches = [edge for body in part.GetBodies2(ex._k("swSolidBody", 0), False) or ()
               for edge in ex._qi(body, "Body2").GetEdges() or () if _matches_rim(_edge_circle(ex, edge), rim)]
    if len(matches) != 1:
        raise OpFailed(f"{ref}: found {len(matches)} model edges for exit rim {rim}")
    if not view.SelectEntity(ex._qi(matches[0], "Entity"), index > 1) or not selected():
        raise OpFailed(f"{ref}: could not select the exit rim in {view.Name}")


def _oblique_note(text):
    return bool(_HOLE_START.match(text)) and "腰型孔" in text and "自右逆时针" in text


def _open_slot_note(text):
    return text.startswith("开口槽") and "圆心距开口" in text and "深" in text


def _recess_note(text):
    return bool(re.match(r"^\d+\s*[×xX]\s*沉槽\s*宽", text))


def _slot_depth(ex, view, upper):
    """The top and floor arcs coincide in projection. Measure their axial separation."""
    part = ex._qi(view.ReferencedDocument, "PartDoc")
    x, y, z = upper["center_mm"]
    bottoms = []
    for body in part.GetBodies2(ex._k("swSolidBody", 0), False) or ():
        for edge in ex._qi(body, "Body2").GetEdges() or ():
            if circle := _edge_circle(ex, edge):
                level = circle["center_mm"][2]
                if level < z - .001 and _matches_rim(circle, dict(upper, center_mm=[x, y, level])):
                    bottoms.append(level)
    if len(bottoms) != 1:
        raise ValueError("开口盲槽底部圆边无法唯一确定")
    return z - bottoms[0]


def _tube_note(text):
    return "仅穿近壁" in text and bool(_HOLE_START.match(text))


def _exit_note(text):
    # The drawing's numbered technical notes can describe the depth datum.
    # They are checked separately and do not carry a circular leader.
    if re.match(r"^技术要求[：:]\s*1[.．]", text):
        return False
    return "背面沉孔" in text or "分布圆 首孔+X逆时针" in text or _oblique_note(text)


def verify_reverse_counterbores(planned, bindings, checks):
    """Require a distinct attached and printed note per planned circular edge."""
    from ...pdf_delivery import _compact_text, _hole_body

    identities = {(b["view"], b["name"]) for b in bindings}
    tube = any(spec.get("tube_wall") for spec in planned)
    open_slots = any("open_slot_depth_mm" in spec for spec in planned)
    remaining = [row for row in checks if _exit_note(row["text"]) or (tube and _tube_note(row["text"]))
                 or row.get("stepped_slot")
                 or (open_slots and _open_slot_note(row["text"]) and row.get("view_role") == "top")
                 or (row["view"], row["name"]) in identities]
    used = set()
    for spec in planned:
        ref = spec["ref"]
        slot = "slot_angle_deg" in spec
        label = "slot end" if slot else "side pilot" if spec.get("pilot") else "reverse counterbore"
        if spec.get("tube_wall"):
            label = "tube entry"
        if spec.get("through_tap"):
            label = "through tap"
        if spec.get("floor_seat"):
            label = "floor counterbore"
        if "open_slot_depth_mm" in spec:
            label = "blind open slot"
        if "stepped_slot" in spec:
            label = "stepped plate slot"
        targets = [b for b in bindings if b["ref"] == ref and b["role"] == spec["role"]]
        if len(targets) != 1 or not targets[0]["name"] or not targets[0]["view"]:
            raise OpFailed(f"{ref}: missing or ambiguous {label} annotation binding")
        key = targets[0]["view"], targets[0]["name"]
        matches = [row for row in remaining if (row["view"], row["name"]) == key]
        if key in used or len(matches) != 1:
            raise OpFailed(f"{ref}: missing or duplicate saved {label} {key}")
        row, = matches
        if spec.get("tube_wall"):
            displayed = "".join(f["text"] for f in row.get("fragments", ()))
            if (row.get("view_role") != spec["role"] or not _tube_note(spec["text"])
                    or any(_hole_body(text) != _hole_body(spec["text"]) or any(c in text for c in _MARKUP.values())
                           for text in (row["text"], displayed, row.get("printed", "")))):
                raise OpFailed(f"{ref}: saved tube wall view, callout or printed text differs from plan")
        elif spec.get("floor_seat"):
            displayed = "".join(f["text"] for f in row.get("fragments", ()))
            printed = row.get("printed", "")
            symbols = [s["symbol"] for s in row.get("symbols", ()) if s.get("status") == "verified"]
            if (row.get("view_role") != "top" or row.get("page") != 1 or row.get("frame_status") != "clear"
                    or any(_compact_text(t) != _compact_text(spec["text"]) for t in (row["text"], displayed))
                    or _hole_body(printed) != _hole_body(spec["text"]) or symbols != ["⌴", "↧"]
                    or (any(c in printed for c in _MARKUP.values())
                        and _compact_text(printed) != _compact_text(spec["text"]))):
                raise OpFailed(f"{ref}: floor counterbore count, dimensions, symbols or view differ from plan")
        elif spec.get("through_tap"):
            # Even a perfectly legible printed tap can agree with a stale
            # native note. Check both against the planned count and thread.
            displayed = "".join(f["text"] for f in row.get("fragments", ()))
            if (row.get("view_role") != spec["role"] or row.get("page") != 1
                    or row.get("frame_status") != "clear" or not _THROUGH_TAP.match(spec["text"])
                    or any(_compact_text(text) != _compact_text(spec["text"])
                           for text in (row["text"], displayed, row.get("printed", "")))):
                raise OpFailed(f"{ref}: saved through tap view, callout or printed text differs from plan")
            if any(other is not row and other["view"] == row["view"]
                   and _THROUGH_TAP.match(other["text"])
                   and _matches_rim(other.get("leader_circle"), spec["rim"]) for other in checks):
                raise OpFailed(f"{ref}: duplicate through tap leader on the same rim")
        elif "stepped_slot" in spec:
            from .stepped_slots import verify

            verify(spec["stepped_slot"], row.get("stepped_slot"))
            displayed = "".join(f["text"] for f in row.get("fragments", ()))
            if (row.get("view_role") != "top" or row.get("page") != 1 or row.get("frame_status") != "clear"
                    or any(_compact_text(t) != _compact_text(spec["text"])
                           for t in (row["text"], displayed, row.get("printed", "")))):
                raise OpFailed(f"{ref}: stepped plate slot count, width, span or view differs from plan")
        elif "open_slot_depth_mm" in spec:
            displayed = "".join(f["text"] for f in row.get("fragments", ()))
            if (row.get("view_role") != "top" or row.get("page") != 1 or row.get("frame_status") != "clear"
                    or "open_slot_depth_mm" not in row
                    or not abs(row["open_slot_depth_mm"] - spec["open_slot_depth_mm"]) <= .001
                    or any(_compact_text(t) != _compact_text(spec["text"])
                           for t in (row["text"], displayed, row.get("printed", "")))):
                raise OpFailed(f"{ref}: blind open slot depth, view, callout or print differs from plan")
        elif slot:
            displayed = "".join(f["text"] for f in row.get("fragments", ()))
            if (row.get("view_role") != spec["role"]
                    or _compact_text(row["text"]) != _compact_text(spec["text"])
                    or _compact_text(displayed) != _compact_text(spec["text"])):
                raise OpFailed(f"{ref}: slot angle, dimensions or view differ from plan")
            printed = row.get("printed", "")
            blind = "↧" in spec["text"]
            symbols = [s.get("symbol") for s in row.get("symbols", ()) if s.get("status") == "verified"]
            if (not printed or _hole_body(printed) != _hole_body(spec["text"])
                    or ((not blind or "↧" in printed) and _compact_text(printed) != _compact_text(spec["text"]))
                    or (blind and symbols != ["↧"])):
                raise OpFailed(f"{ref}: missing or incorrect printed slot dimension")
        elif spec.get("pilot"):
            if _compact_text(row["text"]) != _compact_text(spec["text"]):
                raise OpFailed(f"{ref}: expected pilot note {spec['text']!r}, saved {row['text']!r}")
            symbols = [s["symbol"] for s in row.get("symbols", ()) if s["status"] == "verified"]
            displayed = "".join(f["text"] for f in row.get("fragments", ()))
            if _compact_text(displayed) != _compact_text(spec["text"]):
                raise OpFailed(f"{ref}: pilot note display differs from plan")
            if spec.get("rim") and any(
                    other is not row and other["view"] == row["view"]
                    and _matches_rim(other.get("leader_circle"), spec["rim"]) for other in checks):
                raise OpFailed(f"{ref}: duplicate pilot leader on the same rim")
            printed = row.get("printed", "")
            if (not printed or _hole_body(printed) != _hole_body(spec["text"])
                    or ("↧" in printed and _compact_text(printed) != _compact_text(spec["text"]))
                    or len(row.get("symbols", ())) != 2 or symbols != ["↧", "↧"]):
                raise OpFailed(f"{ref}: pilot depths or symbols not verified in PDF")
        elif _hole_body(row["text"]) != _hole_body(spec["text"]) or any(c in row["text"] for c in _MARKUP.values()):
            raise OpFailed(f"{ref}: expected {spec['text']!r}, saved {row['text']!r}")
        if not row.get("leader_attached") or row["status"] != "verified" or row.get("layout_status") != "clear":
            raise OpFailed(f"{ref}: {label} leader or print not verified at {key} · "
                           f"{row.get('measurement_error') or row.get('layout_status') or row['status']}")
        rim, actual = spec.get("rim"), row.get("leader_circle")
        if not rim or not actual:
            raise OpFailed(f"{ref}: missing {label} rim evidence")
        if not _matches_rim(actual, rim):
            raise OpFailed(f"{ref}: expected exit rim {rim}, saved leader points to {actual}")
        row["planned_rim"] = rim
        row["planned_ref"] = ref
        row["planned_text"] = spec["text"]
        used.add(key)
        remaining.remove(row)
    if remaining:
        raise OpFailed(f"Unexpected reverse counterbore or slot annotation(s): {[row['name'] for row in remaining]}")


def replay_tube_notes(planned, checks):
    """Rebind reprinted tube notes by entry edge and actual view, ignoring transient names."""
    rows = [row for row in checks if _tube_note(row["text"])]
    bindings = []
    for spec in planned:
        matches = [row for row in rows if row.get("view_role") == spec["role"]
                   and _matches_rim(row.get("leader_circle"), spec["rim"])]
        if len(matches) != 1:
            raise OpFailed(f"{spec['ref']}: expected one saved tube wall callout at the planned entry")
        row, = matches
        bindings.append(dict(ref=spec["ref"], role=spec["role"], view=row["view"], name=row["name"]))
    verify_reverse_counterbores(planned, bindings, rows)


def replay_slot_notes(planned, checks):
    """A renamed saved note is acceptable only on the correct end arc and view."""
    open_slots = any("open_slot_depth_mm" in spec for spec in planned)
    rows = [row for row in checks if "腰型孔" in row.get("text", "") or _recess_note(row.get("text", ""))
            or (open_slots and _open_slot_note(row.get("text", "")))]
    bindings = []
    for spec in planned:
        matches = [row for row in rows if row.get("view_role") == spec["role"]
                   and _matches_rim(row.get("leader_circle"), spec["rim"])]
        if len(matches) != 1:
            raise OpFailed(f"{spec['ref']}: expected one saved slot note on the planned end arc")
        row, = matches
        bindings.append(dict(ref=spec["ref"], role=spec["role"], view=row["view"], name=row["name"]))
    verify_reverse_counterbores(planned, bindings, rows)


def replay_pilot_notes(planned, checks):
    """Rebind by view orientation and actual entry rim after the build session ends."""
    bindings = []
    pilots = [row for row in checks if "底孔" in row.get("text", "")]
    for spec in planned:
        matches = [row for row in pilots if row.get("view_role") == spec["role"]
                   and _matches_rim(row.get("leader_circle"), spec["rim"])]
        if len(matches) != 1:
            raise OpFailed(f"{spec['ref']}: expected one saved side pilot at the planned rim and view")
        row, = matches
        bindings.append(dict(ref=spec["ref"], role=spec["role"], view=row["view"], name=row["name"]))
    verify_reverse_counterbores(planned, bindings, pilots)


def replay_shared_pilots(part, checks):
    """Audit saved opposite-end notes without regenerating a historical sheet layout."""
    from ...pdf_delivery import _compact_text

    opposites = {"left": "right", "right": "left", "front": "back", "back": "front"}
    used, pairs = set(), []
    for row in checks:
        if not row["text"].startswith("两侧各") or "底孔" not in row["text"]:
            continue
        face = row.get("view_role")
        if face not in opposites:
            raise OpFailed("shared pilot needs a standard side view")
        groups = [h for h in part.holes if h.type == "tapped" and not h.through and h.drill_point_depth
                  and _compact_text("两侧各 " + h.callout) == _compact_text(row["text"])]
        matches = []
        for h in groups:
            if h.face != face:
                continue
            for inst in h.instances:
                rim = dict(center_mm=list(inst.xyz), axis=list(inst.normal), diameter_mm=h.drill)
                if _matches_rim(row.get("leader_circle"), rim):
                    matches.append((h, rim))
        if len(matches) != 1:
            raise OpFailed("missing or ambiguous shared pilot entry")
        hole, rim = matches[0]
        axis = 0 if face in ("left", "right") else 1

        def pattern(group):
            return sorted(tuple(round(v, 6) for j, v in enumerate(i.xyz) if j != axis)
                          for i in group.instances)

        mates = [h for h in groups if h.face == opposites[face] and pattern(h) == pattern(hole)
                 and (h.drill, h.thread_depth, h.depth, h.drill_point_depth)
                 == (hole.drill, hole.thread_depth, hole.depth, hole.drill_point_depth)]
        if len(mates) != 1 or {hole.name, mates[0].name} & used:
            raise OpFailed("missing, ambiguous or repeated opposite pilot group")
        mate, = mates
        span = (hole.instances[0].xyz[axis] - mate.instances[0].xyz[axis]) * hole.instances[0].normal[axis]
        if span <= 2 * (hole.depth + hole.drill_point_depth):
            raise OpFailed("opposed pilot tips meet or cross")
        replay_pilot_notes([dict(ref=hole.name, role=face, text="两侧各 " + hole.callout,
                                 rim=rim, pilot=True)], checks)
        used.update((hole.name, mate.name))
        pairs.append(dict(visible=hole.name, opposite=mate.name, per_side=len(hole.instances),
                          nominal_tip_gap_mm=span - 2 * (hole.depth + hole.drill_point_depth)))
    return pairs


def read(ex, drawing):
    groups = getattr(ex, "_print_groups", None)
    if groups is None:
        get_views = getattr(drawing, "GetViews", None)
        groups = (get_views() or ()) if callable(get_views) else ()
    blocks = {}
    for group in groups:
        for view in group:
            stepped = None
            for note in view_notes(ex, view):
                text = _text(note.GetText()).strip()
                through_tap = _THROUGH_TAP.match(text)
                tube = _tube_note(text)
                open_slot = _open_slot_note(text) and standard_view_role(view) == "top"
                axial = ((_recess_note(text) or ("腰型孔" in text and text.endswith("通") and _HOLE_START.match(text)
                          and not _oblique_note(text))) and standard_view_role(view) == "top")
                if axial:
                    from .stepped_slots import read as read_stepped

                    stepped = stepped or read_stepped(ex, view)
                circular = tube or open_slot or (axial and stepped)
                if not circular and not through_tap and not _exit_note(text) and not (_HOLE_START.search(text) and (
                        "沉孔" in text or any(glyph in text for glyph in _MARKUP.values()))):
                    continue
                annotation = ex._qi(note.GetAnnotation(), "Annotation")
                if not ex._native_annotation_visible(annotation):
                    continue
                layer = annotation.Layer
                if layer and not ex.model.GetLayerManager().GetLayer(layer).Printable:
                    continue
                evidence = {"view": view.Name, "name": annotation.GetName(), "text": text}
                try:
                    if _exit_note(text) or circular:
                        if _oblique_note(text) or circular:
                            evidence["view_role"] = standard_view_role(view)
                        if axial and stepped:
                            evidence["stepped_slot"] = stepped
                        evidence["leader_circle"] = _leader_circle(ex, annotation)
                        evidence["leader_attached"] = True
                        if open_slot:
                            evidence["open_slot_depth_mm"] = _slot_depth(ex, view, evidence["leader_circle"])
                    evidence.update(note_line_geometry(ex, note, annotation))
                    bound_seat = "⌴" in text and any(
                        b["view"] == view.Name and b["name"] == evidence["name"]
                        for b in getattr(ex, "readback", {}).get("reverse_counterbore_bindings", ()))
                    if (through_tap or "底孔" in text or bound_seat) and not _exit_note(text):
                        try:
                            evidence["view_role"] = standard_view_role(view)
                            evidence["leader_circle"] = _leader_circle(ex, annotation)
                            evidence["leader_attached"] = True
                        except (AttributeError, ValueError, TypeError, getattr(ex.pythoncom, "com_error", OSError)) as exc:
                            evidence["leader_error"] = str(exc)
                except (AttributeError, ValueError, TypeError, getattr(ex.pythoncom, "com_error", OSError)) as exc:
                    evidence["measurement_error"] = str(exc)
                blocks.setdefault(id(group), []).append(evidence)
    if not blocks:
        return ()
    sheets = drawing_sheets_in_order(drawing, view_groups=groups)
    return tuple({"page": page, "sheet": name, **note} for page, (name, group) in enumerate(sheets, 1)
                 for note in blocks.get(id(group), ()))
