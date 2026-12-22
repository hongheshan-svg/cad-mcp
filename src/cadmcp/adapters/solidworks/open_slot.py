"""Bind the finished end arc of a +Y blind pocket to its top-view callout."""
from math import dist

from ...detailing import _side_open_slot
from ...errors import SPEC_INVALID, CadError


def planned(plan, part):
    if (getattr(part, "base_type", None) != "extrude" or not part.profile
            or part.profile.data.get("corner_radius") or part.bosses or not part.pockets
            or not any(v.type == "top" for v in plan.views)):
        return []
    from ...ir.recessed_plate import recessed_geometry
    from . import stepped_slots

    if recessed_geometry(part.profile, part.thickness, part.pockets, part.holes, part.finishes):
        return stepped_slots.recessed_plan(plan, part)
    result = []
    if part.profile.shape != "rect":
        from ...ir.stepped_plate import stepped_geometry

        if not stepped_geometry(part.profile, part.thickness, part.pockets, part.holes, part.finishes):
            return []
        result.extend(stepped_slots.planned(plan, part))
    for pocket in part.pockets:
        profile = pocket["profile"]
        if (pocket["face"] != "top" or pocket["through"] or pocket.get("at") is not None
                or not (callout := _side_open_slot(profile, part.bbox, "top"))):
            continue
        label, anchor = callout
        ref, depth = pocket["name"], pocket["depth"]
        text = f"{label} 深{depth:g}"
        dims = [d for d in plan.dims if d.kind == "callout" and d.ref == ref]
        if (len(dims) != 1 or dims[0].view != "top" or dims[0].text != text
                or not dims[0].at or dist(dims[0].at, anchor) > .001):
            raise CadError(SPEC_INVALID, f"{ref}: missing or incorrect top blind slot leader")
        width = profile.data["width"]
        x, y = profile.data["center"]
        y -= (profile.data["length"] - width) / 2
        rim = dict(center_mm=[x, y, part.bbox.zmax], diameter_mm=width, axis=[0, 0, 1])
        result.append(dict(ref=ref, role="top", text=text, rim=rim, open_slot_depth_mm=depth))
    return result


def bind(ops, notes):
    for note in notes:
        leaders = [o.args for o in ops if o.op == "leader_note" and o.args["ref"] == note["ref"]]
        if len(leaders) != 1 or leaders[0]["view"] != note["role"] or leaders[0]["text"] != note["text"]:
            raise CadError(SPEC_INVALID, f"{note['ref']}: missing or duplicate blind slot instruction")
        leaders[0].update(required=True, exit_rim=note["rim"])
    export, = (op.args for op in ops if op.op == "export" and op.args["format"] == "pdf")
    export.setdefault("reverse_counterbores", []).extend(notes)
    export.update(required=True, reopen_saved=True)
