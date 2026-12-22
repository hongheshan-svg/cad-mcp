"""Verify axial slots on stepped plates and the two levels of recessed slots."""
import json
import math

from ...errors import SPEC_INVALID, CadError
from .executor import MM, OpFailed, drawing_dimension_id

MARKER = "CADMCP_SteppedSlotOrdinates"


def planned(plan, part):
    # Called only for polygons admitted by stepped_geometry. Do not treat an
    # ordinary slot, a blind recess or a table row as a separately located slot.
    slots = [h for h in part.holes if h.slot]
    if not plan.hole_table or not slots or any(h.slot["angle"] % 90 for h in slots):
        return []
    if {row.get("group") for row in plan.hole_table} & {h.name for h in slots}:
        return []
    return _planned(plan, part, slots)


def recessed_plan(plan, part):
    """One axial group, one wider pocket per slot, all locations in the top view."""
    slots = [h for h in part.holes if h.slot]
    if (len(slots) != 1 or plan.hole_table or plan.slot_grid
            or len({pk["profile"].data["width"] for pk in part.pockets}) != 1):
        return []
    return _planned(plan, part, slots, recessed=True)


def _planned(plan, part, slots, *, recessed=False):
    groups = {}
    located = part.holes if recessed else slots
    for i, (axis, orient, origin) in enumerate((("x", "h", part.bbox.xmin), ("y", "v", part.bbox.ymin))):
        coords = {0., *(round(inst.xyz[i] - origin, 3) for hole in located for inst in hole.instances)}
        if recessed and part.profile.shape == "polygon":
            limit = (part.bbox.xmax, part.bbox.ymax)[i]
            coords.update(round(pt[i] - origin, 3) for pt in part.profile.outline if pt[i] < limit - 1e-6)
        dims = [d for d in plan.dims if d.kind == "ordinate" and d.view == "top" and d.axis == axis]
        values = {d.ref: d.value for d in dims}
        if len(dims) != len(values) or sorted(values.values()) != sorted(coords):
            raise CadError(SPEC_INVALID, f"missing or incorrect stepped slot {axis} coordinates")
        groups[orient] = values
    notes = []

    def note(hole, refs, text, width, upper, count, lower=None):
        dims = [d for d in plan.dims if d.kind == "callout" and d.ref in refs]
        if len(dims) != 1 or dims[0].view != "top" or not dims[0].at or dims[0].text != text:
            raise CadError(SPEC_INVALID, f"{hole.name}: missing or incorrect stepped slot callout {text}")
        point = dims[0].at
        target = refs[dims[0].ref]
        r = width / 2
        arcs, choices = [], []
        for inst in hole.instances:
            a, b, _ = hole.capsule(inst)
            for c, other in ((a, b), (b, a)):
                rim = dict(center_mm=[*c, upper], axis=[0, 0, 1], diameter_mm=width)
                arcs.append(rim)
                if lower is not None:
                    arcs.append(dict(rim, center_mm=[*c, lower]))
                if ((target is None or math.dist(inst.uv, target) <= .001)
                        and abs(math.dist(c, point) - r) <= .001
                        and sum((p-u)*(u-v) for p, u, v in zip(point, c, other, strict=True)) >= -1e-8):
                    choices.append(rim)
        if len(choices) != 1:
            raise CadError(SPEC_INVALID, f"{hole.name}: leader must select one outer slot arc")
        notes.append(dict(ref=dims[0].ref, role="top", text=text, rim=choices[0],
                          stepped_slot=dict(arcs=arcs, top_arc_count=count, ordinates=groups, part_no=part.part_no,
                                            origin_mm={"h": part.bbox.xmin, "v": part.bbox.ymin},
                                            **({"both_levels": True} if lower is not None else {}))))

    if recessed:
        hole, = slots
        width = part.pockets[0]["profile"].data["width"]
        depth = part.pockets[0]["depth"]
        pitch, n = hole.slot["length"], len(hole.instances)
        shoulder = part.bbox.zmax - depth
        note(hole, {hole.name: None}, hole.callout, hole.slot["width"], shoulder, 2*n, part.bbox.zmin)
        pockets = {pk["name"]: pk["profile"].data["center"] for pk in part.pockets}
        note(hole, pockets, f"{n}×沉槽 宽{width:g} 中心距{pitch:g} 深{depth:g}", width,
             part.bbox.zmax, 2*n, shoulder)
        return notes
    for hole in slots:
        count = 2 * sum(len(h.instances) for h in slots if abs(h.slot["width"] - hole.slot["width"]) <= .001)
        count += sum(p["profile"].shape == "slot" and
                     abs(p["profile"].data["width"] - hole.slot["width"]) <= .001 for p in part.pockets)
        note(hole, {hole.name: None}, hole.callout, hole.slot["width"], part.bbox.zmax, count)
    return notes


def _read(ex):
    manager = ex.model.Extension.CustomPropertyManager("")
    if MARKER not in (manager.GetNames() or ()):
        return None
    return json.loads(manager.Get6(MARKER, False)[2])


def record(ex, ordinates, origin_mm):
    bindings = {}
    for orient, values in ordinates.items():
        rows = ex.readback.get("ordinate_groups", {}).get(("top", orient), ())
        names = {r["ref"]: drawing_dimension_id(r["name"]) for r in rows}
        if len(names) != len(rows) or names.keys() != values.keys() or not all(names.values()):
            raise OpFailed(f"{orient}: incomplete stepped slot ordinate bindings")
        bindings[orient] = names
    data = dict(bindings=bindings, ordinates=ordinates, origin_mm=origin_mm, identity=ex.readback["plate_identity"])
    ex.op_set_custom_properties({MARKER: json.dumps(data, separators=(",", ":"))})
    if _read(ex) != data:
        raise OpFailed("Could not persist stepped slot dimension identities")


def read(ex, view):
    from . import pitch_print, plate_drawing, plate_identity
    from .hole_note_print import _edge_circle

    data = _read(ex)
    if data is None:
        return None
    plate_identity.verify(ex, plate_drawing._native_views(ex)[1:], data["identity"])
    native = plate_drawing._dimensions(ex, view)
    labels, seen = [], set()
    for orient, names in data["bindings"].items():
        for ref, name in names.items():
            display, row = native.get(name, (None, None))
            if (name in seen or not plate_drawing._matches(row, data["ordinates"][orient][ref])
                    or plate_drawing._legacy_orientation(ex, display) != orient):
                raise OpFailed(f"{ref}: invalid native stepped slot ordinate")
            seen.add(name)
            value = row["value_mm"]
            if not data["ordinates"][orient][ref] and not plate_drawing._legacy_witness(
                    ex, display.GetAnnotation(), "x" if orient == "h" else "y", data["origin_mm"][orient], 0, ()):
                raise OpFailed(f"{ref}: wrong stepped slot ordinate datum")
            label = pitch_print.saved_label(ex, display, ref, dict(prefix="", suffix="", value=value))
            labels.append(dict(label, view="top", orient=orient, name=name, value_mm=value))
    if seen != {key for key, (_, row) in native.items() if row and row["kind"] == "ordinate"}:
        raise OpFailed("Unexpected or missing top-view slot coordinates")
    # Read all semicircular edges independently of which end carries the leader.
    arcs = []
    part = ex._qi(view.ReferencedDocument, "PartDoc")
    for body in part.GetBodies2(ex._k("swSolidBody", 0), False) or ():
        for edge in ex._qi(body, "Body2").GetEdges() or ():
            if not (circle := _edge_circle(ex, edge)):
                continue
            edge = ex._qi(edge, "Edge")
            a, b = edge.GetStartVertex(), edge.GetEndVertex()
            if a is not None and b is not None:
                chord = math.dist(ex._qi(a, "Vertex").GetPoint(), ex._qi(b, "Vertex").GetPoint()) / MM
                if abs(chord - circle["diameter_mm"]) <= .001:
                    arcs.append(circle)
    return dict(arcs=arcs, labels=labels, part_no=data["identity"]["part_no"], origin_mm=data["origin_mm"])


def verify(expected, actual):
    from .hole_note_print import _matches_rim

    if not actual or actual["part_no"] != expected["part_no"] or actual["origin_mm"] != expected["origin_mm"]:
        raise OpFailed("Missing stepped slot drawing identity")
    first = expected["arcs"][0]
    if expected.get("both_levels") and sum(
            abs(a["diameter_mm"] - first["diameter_mm"]) <= .001 for a in actual["arcs"]) != len(expected["arcs"]):
        raise OpFailed("Unexpected recessed slot edges at the top, shoulder or underside")
    if sum(abs(a["center_mm"][2] - first["center_mm"][2]) <= .001
           and abs(a["diameter_mm"] - first["diameter_mm"]) <= .001
           for a in actual["arcs"]) != expected["top_arc_count"]:
        raise OpFailed("Unexpected stepped slot arc count")
    for arc in expected["arcs"]:
        if sum(_matches_rim(candidate, arc) for candidate in actual["arcs"]) != 1:
            raise OpFailed("Missing or ambiguous stepped slot end arc")
    values = {(orient, ref): value for orient, group in expected["ordinates"].items() for ref, value in group.items()}
    rows = actual["labels"]
    if (len(rows) != len(values) or {(r["orient"], r["ref"]) for r in rows} != values.keys()
            or any(not abs(r["value_mm"] - values[r["orient"], r["ref"]]) <= .00051 for r in rows)):
        raise OpFailed("Incorrect saved stepped slot coordinates")
