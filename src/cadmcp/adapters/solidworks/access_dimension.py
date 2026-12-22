"""Bind the access group diameter to one specific upper rim through save and print."""
import math

from ..native import NativeOp
from . import plate_drawing, plate_pitch
from .hole_note_print import _edge_circle, _matches_rim


def plan_dimension(spec, top):
    centers = spec["centers_mm"]
    # Pick by model coordinates, not a sheet pixel: other existing holes can
    # have the same size, and the bottom rim coincides in this projection.
    center = max(centers, key=lambda p: (p[0], -p[1]))
    diameter = spec["diameter_mm"]
    ref = "AccessHoles"
    rim = dict(center_mm=[*center, top], diameter_mm=diameter, axis=[0, 0, 1])
    group = dict(view="top", ref=ref, diameter=diameter, centers=centers,
                 prefix=f"{len(centers)}×" if len(centers) > 1 else "", suffix="")
    # The free strip below the technical requirements and above the title
    # block stays to the right of the top view at every supported scale.
    args = dict(view="top", ref=ref, diameter=diameter, prefix=group["prefix"], suffix="",
                anchor=None, opening_rim=rim, position=[239., 79.], plain_group=group,
                horizontal_text=True, required=True)
    expected = dict(diameters=[], groups=[], pitches={}, through={ref: group})
    return NativeOp("through_hole_diameter", args), expected


def verify_native(ex, view, args, *, pitches=None):
    """Check the real 3D edge as well as the drawing's stable dimension identity."""
    binding = ex.readback.get("plain_diameters", {}).get(args["ref"], {})
    name = binding.get("name")
    rows = plate_drawing._dimensions(ex, view)
    pitch_names = {p["name"] for p in (pitches or {}).values()}
    if (not name or name in pitch_names or binding != dict(args["plain_group"], name=name)
            or set(rows) != {name, *pitch_names}):
        raise ValueError("missing or changed access diameter binding")
    display, row = rows[name]
    if not row or row["view"] != view.Name or display.Type2 != ex._k("swDiameterDimension", 6):
        raise ValueError("access dimension is not a native diameter on the top view")
    native = ex._qi(display.GetDimension2(0), "Dimension")
    if display.ShowParenthesis or ex._qi(native.Tolerance, "DimensionTolerance").Type != ex._k("swTolNONE", 0):
        raise ValueError("unexpected reference formatting or tolerance on the access diameter")
    label = plate_pitch.plain_label(ex, rows, binding)
    annotation = ex._qi(display.GetAnnotation(), "Annotation")
    targets = ex._native_annotation_targets(annotation)
    if (len(targets) != 1 or tuple(annotation.GetAttachedEntityTypes() or ()) != (ex._k("swSelEDGES", 1),)):
        raise ValueError("expected exactly one access diameter edge")
    edge = _edge_circle(ex, targets[0])
    if not _matches_rim(edge, args["opening_rim"]):
        raise ValueError("access diameter references a different hole or axial rim")
    x, y = label["anchor_mm"]
    if (abs(math.remainder(label["angle_rad"], math.tau)) > .04
            or abs(x-args["position"][0]) > 1 or abs(y-args["position"][1]) > 10):
        raise ValueError("access diameter moved outside its callout area")
    return dict(name=name, view=view.Name, edge=edge, label=label, value_mm=row["value_mm"])


def verify_print(inspection, proof):
    label = proof["label"]
    readings = inspection.get("row_diameter_print_checks", ())
    if (len(readings) != 1 or any(readings[0].get(k) != value for k, value in label.items())
            or readings[0].get("status") != "verified" or readings[0].get("printed") != label["text"]
            or not any(symbol in label["text"] for symbol in "ØΦφ⌀")):
        raise ValueError("unverified printed access quantity, diameter symbol or value")
    return readings[0]
