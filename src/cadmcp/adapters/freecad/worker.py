"""Run inside the Python environment that provides the FreeCAD native modules."""
import json
import sys
from importlib.util import find_spec
from pathlib import Path

import FreeCAD as App
import Part
import Sketcher  # noqa: F401 - register Sketcher::SketchObject
import _PartDesign  # noqa: F401 - register the PartDesign feature types

from document import save_model


X = (1, 0, 0)
Y = (0, 1, 0)
Z = (0, 0, 1)
# Sketch U always agrees with the spec's U. Flip V on faces where U × V
# would point into the part, as pockets cut opposite the sketch normal.
_FACE_BASES = {
    "top": (X, Y, Z, 2, 1),
    "bottom": (X, (0, -1, 0), (0, 0, -1), 2, -1),
    "front": (X, Z, (0, -1, 0), 1, 1),
    "back": (X, (0, 0, -1), Y, 1, -1),
    "left": (Y, (0, 0, -1), (-1, 0, 0), 0, -1),
    "right": (Y, Z, X, 0, 1),
}
_DATUM_TYPES = {"csys": "CoordinateSystem", "plane": "Plane", "axis": "Line", "point": "Point"}


def set_visible(obj, visible):
    if App.GuiUp:
        obj.ViewObject.Visibility = visible
    elif "Visibility" in obj.PropertiesList:
        obj.Visibility = visible


def sketch(body, op, coord, geometry, base_pad=None, offset=0):
    u, v, n, axis, sign = _FACE_BASES[op["face"]]
    origin = [0, 0, 0]
    origin[axis] = coord
    result = body.newObject("Sketcher::SketchObject", "Profile")
    result.Label = f"{op['label']} profile"
    result.Placement = App.Placement(App.Vector(*origin),
                                     App.Rotation(App.Vector(*u), App.Vector(*v), App.Vector(*n), "ZXY"))
    if base_pad is not None and op["follows_pad"]:
        result.setExpression("Placement.Base.z", f"{base_pad.Name}.Length - {offset:.15g} mm")

    def point(uv):
        return App.Vector(uv[0], sign * uv[1], 0)

    curves = []
    for item in geometry:
        if "line" in item:
            a, b = item["line"]
            curves.append(Part.LineSegment(point(a), point(b)))
        elif "arc" in item:
            a, m, b = item["arc"]
            curves.append(Part.Arc(point(a), point(m), point(b)))
        else:
            c, radius = item["circle"]
            curves.append(Part.Circle(point(c), App.Vector(*Z), radius))
    result.addGeometry(curves, False)
    return result


def add_feature(doc, body, op, base_pad, previous):
    profile = sketch(body, op, op["coord"], op["geometry"], base_pad)
    kind = op["kind"]
    if kind == "loft":
        normal_sign = next(c for c in _FACE_BASES[op["face"]][2] if c != 0)
        lower = sketch(body, op, op["coord"] - normal_sign * op["depth"], op["lower_geometry"],
                       base_pad, offset=op["depth"])
        lower.Label = f"{op['label']} lower profile"
        result = body.newObject("PartDesign::SubtractiveLoft", "Recess")
        result.Profile = profile
        result.Sections = [lower]
        set_visible(lower, False)
    else:
        name = "Pad" if kind == "pad" else "Pocket"
        result = body.newObject(f"PartDesign::{name}", name)
        result.Profile = profile
        if op["through"]:
            result.Type = 1  # PartDesign Pocket enum: Through all
        else:
            result.Length = op["depth"]
    result.Label = op["label"]
    if op["callout"]:
        result.addProperty("App::PropertyString", "HoleCallout", "CADMCP")
        result.HoleCallout = op["callout"]
    doc.recompute()
    shape = checked_shape(result)
    if previous is not None:
        delta = shape.Volume - previous.Shape.Volume
        if (kind == "pad" and delta <= 0) or (kind != "pad" and delta >= 0):
            raise ValueError(f"{result.Label}: feature did not change the solid as expected")
        set_visible(previous, False)
    set_visible(profile, False)
    set_visible(result, True)
    return result


def checked_shape(obj):
    shape = obj.Shape
    if "Invalid" in obj.State or shape.isNull() or not shape.isValid() or len(shape.Solids) != 1:
        raise ValueError(f"{obj.Label}: recompute did not produce a valid single solid ({obj.State})")
    return shape


def add_reference(body, ref, base_pad):
    datum = body.newObject(f"PartDesign::{_DATUM_TYPES[ref['kind']]}", ref["name"])
    datum.Label = ref["name"]
    rx, ry, rz = ref["rotate"]
    if ref["direction"]:
        rotation = App.Rotation(App.Vector(*Z), App.Vector(*ref["direction"]))
    else:
        rotation = App.Rotation(rz, ry, rx)
    datum.Placement = App.Placement(App.Vector(*ref["origin"]), rotation)
    if ref["auto"] and ref["name"] == "MP_Top":
        datum.setExpression("Placement.Base.z", f"{base_pad.Name}.Length")
    set_visible(datum, False)


def measure(body):
    shape = checked_shape(body)
    box = shape.BoundBox
    volume = shape.Volume
    return {"source": "freecad", "volume_mm3": volume, "density_kg_m3": body.DensityKgM3,
            "mass_kg": volume * body.DensityKgM3 * 1e-9,
            "bbox_mm": [box.XLength, box.YLength, box.ZLength]}


def describe(doc, body):
    errors = [o.Label for o in doc.Objects if "Invalid" in o.State or "Error" in o.State]
    if errors:
        raise ValueError(f"FreeCAD recompute failed: {', '.join(errors)}")
    return {"name": doc.Label, "measured": measure(body),
            "features": [{"name": o.Name, "label": o.Label, "type": o.TypeId}
                         for o in body.Group], "regen": {"status": "ok", "errors": [], "warnings": []}}


def build_body(doc, plan):
    doc.Label = plan["label"]
    body = doc.addObject("PartDesign::Body", "CADMCP_Body")
    body.Label = plan["label"]
    body.addProperty("App::PropertyFloat", "DensityKgM3", "CADMCP")
    body.DensityKgM3 = plan["density"]
    properties = dict(plan["properties"])
    for name in ("PartNumber", "Title", "MaterialName", "SurfaceTreatment"):
        body.addProperty("App::PropertyString", name, "CADMCP")
        setattr(body, name, properties.pop(name))
    if properties:
        body.addProperty("App::PropertyString", "SpecProperties", "CADMCP")
        body.SpecProperties = json.dumps(properties, ensure_ascii=False)
    base_op, *operations = plan["operations"]
    base_pad = last = add_feature(doc, body, base_op, None, None)
    for op in operations:
        last = add_feature(doc, body, op, base_pad, last)
    for ref in plan["references"]:
        add_reference(body, ref, base_pad)
    body.Tip = last
    set_visible(body, True)
    doc.recompute()
    return body, last


def step_plan_solid(plan):
    doc = App.newDocument("CADMCPStepReference")
    try:
        body, _ = build_body(doc, plan)
        return checked_shape(body).copy()
    finally:
        App.closeDocument(doc.Name)


def build(request):
    doc = App.newDocument("CADMCP")
    try:
        body, last = build_body(doc, request["plan"])
        result = describe(doc, body)
        save_model(doc, request["output"], [body, last])
        return result
    finally:
        App.closeDocument(doc.Name)


def existing(request):
    if request.get("assembly"):
        from assembly import ASSEMBLY_NAME, describe_assembly, interference
    doc = App.openDocument(request["path"])
    if doc is None:
        raise ValueError(f"Cannot open {request['path']}")
    try:
        body = doc.getObject("CADMCP_Body")
        page = doc.getObject("CADMCP_Drawing")
        if page is not None:
            if request["op"] != "read":
                raise ValueError("STEP export expects a model document")
            from techdraw import read_drawing
            return read_drawing(doc, page)
        if request.get("assembly"):
            root = doc.getObject(ASSEMBLY_NAME)
            doc.recompute(None, True)
            if request["op"] == "interference":
                return interference(root)
            result = describe_assembly(doc, root)
            if request["op"] == "export_step":
                import Import
                Import.export([root], request["output"])
            return result
        if body is None or body.TypeId != "PartDesign::Body" or "DensityKgM3" not in body.PropertiesList:
            raise ValueError("Expected a part generated by CADMCP")
        doc.recompute(None, True)
        result = describe(doc, body)
        if request["op"] == "export_step":
            body.Shape.exportStep(request["output"])
        return result
    finally:
        App.closeDocument(doc.Name)


def main():
    request_path, response_path = map(Path, sys.argv[1:])
    request = json.loads(request_path.read_text(encoding="utf-8"))
    op = request["op"]
    try:
        if op == "probe":
            result = {"version": ".".join(App.Version()[:2]), "revision": ".".join(App.Version()[:3]),
                      "assembly": find_spec("AssemblyApp") is not None}
        elif op == "build":
            result = build(request)
        elif op == "build_assembly":
            from assembly import build_assembly
            result = build_assembly(request)
        elif op == "build_drawing":
            from techdraw import build_drawing
            result = build_drawing(request)
        elif op == "inspect_step":
            from step_shapes import inspect_step
            result = inspect_step(App, Part, request["path"], request["reference"], step_plan_solid)
        elif op in {"read", "export_step", "interference"}:
            result = existing(request)
        else:
            raise ValueError(f"Unknown FreeCAD operation {op!r}")
    except Exception as exc:
        result = {"error": f"{type(exc).__name__}: {exc}"}
    response_path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
