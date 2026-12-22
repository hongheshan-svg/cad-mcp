"""Bind the twin-lug cut plan without recompiling or altering unrelated operations."""
from dataclasses import replace
from math import dist

from ...errors import SPEC_INVALID, CadError
from ...ir.clevis import is_clevis
from ...ir.part import PartSpec
from ..native import NativeOp


# The review digest covers the order of instructions. JSON object keys may
# be rearranged, but these independent scalar assignments have a published order.
_VARIABLE_ORDER = ("Length", "Width", "Foot", "Corner", "Web", "EarWidth", "Ear", "Gap", "Height",
                   "Tip", "AxisZ", "PinBore", "Pitch", "Bore", "Head", "Recess")


def decorated_clevis_ops(spec: PartSpec, ops: list[NativeOp]) -> list[NativeOp]:
    if not is_clevis(spec):
        return ops
    p = spec.parameters
    result = []
    for op in ops:
        if op.op not in ("add_global_variable", "sketch_on_face", "extrude_boss", "dimension_profile"):
            result.append(op)
            continue
        a = dict(op.args)
        if op.op == "add_global_variable":
            # The generic formatter uses six significant digits. Rounding can
            # exceed the linked extrusion and profile readback tolerance.
            name = a["name"]
            value = p[name]
            if float(f"{value:g}") != value:
                a["equation"] = f'"{name}" = {value!r}'
        elif op.op == "sketch_on_face":
            a["verify_entry"] = True
            if a["sketch"] == "SK_Mounts_CB":
                # The pilot is empty. Aim halfway across the first annulus,
                # always relative to its centre, even on repeated decoration.
                x = -p["Pitch"]/2 + (p["Bore"]+p["Head"])/4
                a["ray_from"] = [x, 0., p["Foot"]+.5]
        elif op.op == "extrude_boss":
            if a["feature"] in ("EarLeft", "EarRight"):
                a["depth_equation"] = '"Height"-"Foot"'
            a["verify_depth"] = True
        elif op.op == "dimension_profile":
            a.update(required=True, expected_linked_dimensions={d["name"]: d["value"] for d in a["dims"]})
        result.append(replace(op, args=a))
    positions = [i for i, op in enumerate(result) if op.op == "add_global_variable"]
    variables = {result[i].args["name"]: result[i] for i in positions}
    if len(positions) != len(_VARIABLE_ORDER) or variables.keys() != set(_VARIABLE_ORDER):
        raise CadError(SPEC_INVALID, "missing or duplicate clevis global variable")
    for i, name in zip(positions, _VARIABLE_ORDER, strict=True):
        result[i] = variables[name]
    return result


def bind_openings(plan, part, ops):
    """Attach each circular callout to the visible opening in the review drawing."""
    from .compile import HOLE_NOTE_SYMBOLS

    if (getattr(part, "name", None) != "ClevisMount" or plan.name != "ClevisMount_Review"
            or part.properties.get("CADMCP_REVIEW") != "hold"
            or [b["name"] for b in part.bosses] != ["EarLeft", "EarRight"]
            or [p["name"] for p in part.pockets] != ["Fork"]
            or [(h.name, h.type, h.face, len(h.instances)) for h in part.holes] != [
                ("Mounts", "counterbore", "top", 2), ("Axle", "simple", "right", 1)]):
        return
    for hole in part.holes:
        leaders = [op.args for op in ops if op.op == "leader_note" and op.args["ref"] == hole.name]
        if not leaders:
            continue  # A hole table or a disabled callout must not acquire a new leader.
        if (len(leaders) != 1 or leaders[0]["view"] != hole.face
                or leaders[0]["text"] != hole.callout.translate(HOLE_NOTE_SYMBOLS)):
            raise CadError(SPEC_INVALID, f"{hole.name}: unexpected clevis hole callout")
        leader, = leaders
        diameter = hole.cbore[0] if hole.cbore else hole.drill
        at = leader["at_model"]
        candidates = [i for i in hole.instances if at and dist(i.uv, at) <= diameter/2+.001]
        if len(candidates) != 1 or not leader.get("anchor"):
            raise CadError(SPEC_INVALID, f"{hole.name}: ambiguous clevis hole opening")
        instance, = candidates
        # at_model remains the planning witness used at cold review. Only
        # the paper pick moves from a circle's centre onto its rim.
        if dist(instance.uv, at) <= .001:
            scale = next(v.scale for v in plan.views if v.type == hole.face)
            x, y = leader["anchor"]
            leader["anchor"] = [x, y+scale*diameter/2]
        # The right projection superimposes four pin rims. A paper hit alone
        # cannot prove which ear or which side of the ear was selected.
        leader.update(required=True, opening_rim=dict(center_mm=list(instance.xyz),
                                                      axis=list(instance.normal), diameter_mm=diameter))
