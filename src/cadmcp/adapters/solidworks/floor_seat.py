"""Through counterbores entered from the floor of a top rectangular channel."""
from math import dist

from ...errors import SPEC_INVALID, CadError


def on_floor(part, hole):
    if (hole.at is None or not hole.cbore or hole.face != "top" or not hole.through
            or hole.intermediate_recesses or len(part.pockets) != 1 or len(part.holes) != 1
            or part.base_type != "extrude" or part.profile.shape != "rect" or part.bosses or part.finishes):
        return False
    pocket, = part.pockets
    profile = pocket["profile"]
    if (pocket["face"] != "top" or pocket.get("at") is not None or pocket["through"]
            or profile.shape != "rect" or profile.data.get("corner_radius")
            or abs(hole.at - (part.bbox.zmax - pocket["depth"])) > 1e-6):
        return False
    left, right, bottom, top = profile.bbox2d
    return all(min(x-left, right-x, y-bottom, top-y) > hole.cbore[0]/2
               for x, y in (i.uv for i in hole.instances))


def bind(ops, hole, bottom, expected):
    """Bind a single grouped leader, but check the levels of every member."""
    from .compile import HOLE_NOTE_SYMBOLS

    leaders = [op.args for op in ops if op.op == "leader_note" and op.args["ref"] == hole.name]
    if not leaders:
        return  # Hole table or explicitly disabled callouts.
    diameter, depth = hole.cbore
    if (len(leaders) != 1 or leaders[0]["view"] != "top"
            or leaders[0]["text"] != hole.callout.translate(HOLE_NOTE_SYMBOLS)):
        raise CadError(SPEC_INVALID, f"{hole.name}: incorrect channel floor counterbore instruction")
    leader, = leaders
    targets = [i for i in hole.instances if leader["at_model"]
               and abs(dist(i.uv, leader["at_model"]) - diameter/2) <= .001]
    if len(targets) != 1:
        raise CadError(SPEC_INVALID, f"{hole.name}: ambiguous channel floor counterbore leader")
    rim = dict(center_mm=list(targets[0].xyz), diameter_mm=diameter, axis=[0, 0, 1])
    leader.update(exit_rim=rim, required=True)
    export, = (op.args for op in ops if op.op == "export" and op.args["format"] == "pdf")
    export.setdefault("reverse_counterbores", []).append(
        dict(ref=hole.name, role="top", text=hole.callout, rim=rim, floor_seat=True))
    expected["floor_seat"] = dict(ref=hole.name, centers=[i.uv for i in hole.instances],
                                  levels=[(hole.at, diameter), (hole.at-depth, diameter),
                                          (hole.at-depth, hole.drill), (bottom, hole.drill)])


def verify(ex, view, expected):
    """Do not infer the depth from a top projection. Check both sides of each shoulder."""
    from .executor import OpFailed
    from .hole_note_print import _edge_circle, _matches_rim

    part = ex._qi(view.ReferencedDocument, "PartDoc")
    bodies = part.GetBodies2(ex._k("swSolidBody", 0), False) or ()
    if len(bodies) != 1:
        raise OpFailed("Expected one channel plate solid")
    circles = [circle for edge in ex._qi(bodies[0], "Body2").GetEdges() or ()
               if (circle := _edge_circle(ex, edge))]
    measured = []
    for xy in expected["centers"]:
        group = [c for c in circles if dist(c["center_mm"][:2], xy) <= .001]
        rims = [dict(center_mm=[*xy, z], diameter_mm=d, axis=[0, 0, 1]) for z, d in expected["levels"]]
        if (len(group) != len(rims)
                or any(sum(_matches_rim(c, rim) for c in group) != 1 for rim in rims)):
            raise OpFailed(f"{expected['ref']}: incorrect floor counterbore entry, shoulder or exit at {xy}")
        measured.append(group)
    return measured
