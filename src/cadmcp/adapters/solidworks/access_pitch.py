"""Associate the bottom row and left column of a rectangular four-hole change."""
import math

from ..native import NativeOp
from . import plate_drawing, plate_pitch
from .executor import drawing_dimension_id
from .hole_note_print import _edge_circle, _matches_rim


def rectangle(points):
    xs, ys = sorted({p[0] for p in points}), sorted({p[1] for p in points})
    if len(points) == 4 and len(xs) == len(ys) == 2 and len({tuple(p) for p in points}) == 4:
        return xs, ys
    return None


def plan_pitches(plan, corners, view, scale):
    if not corners:
        return [], {}
    xs, ys = corners
    x, y, _, u, v, z = plan["bounds_mm"]
    d = plan["spec"]["diameter_mm"]
    cx, cy = view["origin_on_sheet"]
    width, height = view["size_mm"]
    mid_x = cx + (sum(xs)-x-u)*scale/2
    mid_y = cy + (sum(ys)-y-v)*scale/2
    operations, expected = [], {}
    for axis, orient, values, pos in (
            ("x", "h", xs, [mid_x, cy-height/2-12]),
            ("y", "v", ys, [max(32., cx-width/2-11), mid_y])):
        ref = "AccessPitch"+axis.upper()
        points = [[a, ys[0]] for a in xs] if axis == "x" else [[xs[0], b] for b in ys]
        rims = [dict(center_mm=[*p, z], axis=[0, 0, 1], diameter_mm=d) for p in points]
        item = dict(view="top", orient=orient, value=values[1]-values[0], prefix="", suffix="")
        expected[ref] = dict(item, witnesses=[[*p, d] for p in points])
        # The executor's tube_rims branch selects two explicit three-dimensional
        # circular edges on the view. Never fall back to a projected sheet pick.
        operations.append(NativeOp("overall_dimension", dict(item, ref=ref, axis=axis, pitch=True,
                                   tube_rims=rims, pos=pos, verify_nominal=True, required=True)))
    return operations, expected


def _position(label, args):
    vertical = args["orient"] == "v"
    angle = math.pi/2 if vertical else 0.
    along, across = (1, 0) if vertical else (0, 1)
    anchor = label["anchor_mm"]
    position = args["pos"]
    height = label["height_mm"]
    if (abs(math.remainder(label["angle_rad"]-angle, math.pi)) > .04
            or abs(anchor[across]-position[across]) > min(5., 1.5*height)
            or abs(anchor[along]-position[along]) > height*len(label["text"])+1
            or not (26 < anchor[0] < 239 and 10 < anchor[1] < 220)):
        raise ValueError("access pitch text orientation or placement changed")


def verify_native(ex, view, sheet):
    expected = sheet["operations"][-1]["args"]["expected_hole_dimensions"]["pitches"]
    if not expected:
        return {}
    rows = plate_drawing._dimensions(ex, view)
    bindings = ex.readback.get("pitch_dimensions", {})
    checked = {}
    for op in sheet["operations"]:
        if op["op"] != "overall_dimension":
            continue
        args = op["args"]
        ref = args["ref"]
        name = drawing_dimension_id(bindings.get(ref))
        if not name or name not in rows or ref not in expected:
            raise ValueError("missing access pitch binding")
        label, = plate_pitch.labels(ex, rows, dict(expected[ref], name=name), ref)
        display, row = rows[name]
        native = ex._qi(display.GetDimension2(0), "Dimension")
        if (row["view"] != view.Name or display.ShowParenthesis
                or ex._qi(native.Tolerance, "DimensionTolerance").Type != ex._k("swTolNONE", 0)):
            raise ValueError("unexpected access pitch view, reference formatting or tolerance")
        annotation = ex._qi(display.GetAnnotation(), "Annotation")
        targets = ex._native_annotation_targets(annotation)
        if len(targets) != 2 or tuple(annotation.GetAttachedEntityTypes() or ()) != (ex._k("swSelEDGES", 1),)*2:
            raise ValueError("expected exactly two circular access pitch references")
        edges = [_edge_circle(ex, entity) for entity in targets]
        if not any(all(_matches_rim(a, b) for a, b in zip(order, args["tube_rims"], strict=True))
                   for order in (edges, edges[::-1])):
            raise ValueError("access pitch attached to a different opening or axial rim")
        _position(label, args)
        checked[ref] = dict(name=name, view=view.Name, edges=edges, label=label,
                            axis=args["axis"], value_mm=row["value_mm"])
    if set(checked) != set(expected) or len({p["name"] for p in checked.values()}) != len(expected):
        raise ValueError("missing or reused access pitch")
    return checked


def verify_print(inspection, pitches):
    rows = inspection.get("pitch_print_checks", ())
    if len(rows) != len(pitches):
        raise ValueError("missing or extra access pitch print")
    result = {}
    for row in rows:
        ref = row.get("ref")
        if ref not in pitches or ref in result:
            raise ValueError("unrecognized or repeated printed access pitch")
        label = pitches[ref]["label"]
        if (any(row.get(k) != v for k, v in label.items())
                or row.get("status") != "verified" or row.get("printed") != label["text"]):
            raise ValueError("unverified printed access pitch")
        result[ref] = row
    return result
