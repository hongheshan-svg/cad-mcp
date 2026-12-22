"""Native FreeCAD assemblies, named-frame placements and geometric readback."""
from itertools import combinations
import json
from pathlib import Path

import FreeCAD as App
import AssemblyApp  # noqa: F401 - register Assembly::AssemblyObject
import Part

from document import save_model

ASSEMBLY_TYPE = "Assembly::AssemblyObject"
ASSEMBLY_NAME = "CADMCP_Assembly"


def _property(obj, prop, kind, value):
    obj.addProperty(f"App::Property{kind}", prop, "CADMCP")
    setattr(obj, prop, value)


def _placement(rows):
    return App.Placement(App.Matrix(*(value for row in rows for value in row)))


def _frame(link, prop, source, spec, ref):
    shift = spec["origin_shift"]
    if ref == "CS_Origin" and (source.TypeId == ASSEMBLY_TYPE or spec["placeholder"]):
        _property(link, prop, "Placement", App.Placement(App.Vector(0, 0, -shift), App.Rotation()))
        return f".{prop}"
    datum = next((obj for obj in source.Group if obj.Label == ref
                  and obj.TypeId == "PartDesign::CoordinateSystem"), None)
    if datum is None:
        raise ValueError(f"{source.Label}: named coordinate system {ref!r} is missing")
    _property(link, prop, "XLink", datum)
    return f".{prop}.Placement"


def _link_placement(link, item, base_links, sources):
    if "array_offset" in item:
        step = App.Placement(App.Vector(*item["array_offset"]), App.Rotation())
        _property(link, "ArrayOffset", "Placement", step)
        base = base_links[item["component"]]
        link.setExpression("LinkPlacement", f".ArrayOffset * {base.Name}.LinkPlacement")
    elif "placement" in item:
        place = item["placement"]
        _property(link, "MountingOffset", "Placement", _placement(place["offset"]))
        own = _frame(link, "MountingFrame", link.LinkedObject, item, place["own"])
        factors = [".MountingOffset", f"minvert({own})"]
        if place["target"] != "ASM":
            target = base_links[place["target"]]
            target_frame = _frame(link, "TargetFrame", target.LinkedObject,
                                  sources[place["target"]], place["reference"])
            factors[:0] = [f"{target.Name}.LinkPlacement", target_frame]
        link.setExpression("LinkPlacement", " * ".join(factors))


def build_assembly(request):
    plan = request["plan"]
    doc = App.newDocument("CADMCP")
    try:
        # FreeCAD resolves cross-document links relative to the working
        # directory until the document has been saved at least once.
        doc.saveAs(request["seed"])
        doc.Label = plan["name"]
        root = doc.addObject(ASSEMBLY_TYPE, ASSEMBLY_NAME)
        root.Type = "Assembly"
        root.Label = plan["name"]
        _property(root, "PartNumber", "String", plan["part_no"])
        _property(root, "Title", "String", plan["title"])
        _property(root, "SpecProperties", "String", json.dumps(plan["properties"], ensure_ascii=False))

        opened, links, base_links, sources = {}, {}, {}, {}
        for item in plan["instances"]:
            path = item["file"]
            if path not in opened:
                src = next((d for d in App.listDocuments().values() if d.FileName == path), None)
                if src is None:
                    src = App.openDocument(path)
                obj = (src.getObject(ASSEMBLY_NAME) or src.getObject("CADMCP_Body")) if src else None
                if obj is None or src.getObject("CADMCP_Drawing"):
                    raise ValueError(f"{Path(path).name}: expected a CADMCP part or assembly")
                opened[path] = obj
            link = root.newObject("App::Link", "Component")
            link.setLink(opened[path])
            link.Label = item["id"]
            link.LinkPlacement = _placement(item["matrix"])
            _property(link, "CADMCPInstance", "String", item["id"])
            _property(link, "CADMCPPlaceholder", "Bool", item["placeholder"])
            if item["placeholder"]:
                _property(link, "CatalogMassKg", "Float", item["catalog_mass"])
            links[item["id"]] = link
            base_links.setdefault(item["component"], link)
            sources.setdefault(item["component"], item)

        for item in plan["instances"]:
            _link_placement(links[item["id"]], item, base_links, sources)
        doc.recompute(None, True)
        for item in plan["instances"]:
            link = links[item["id"]]
            if not link.LinkPlacement.isSame(_placement(item["matrix"]), 1e-6):
                raise ValueError(f"{item['id']}: native frame placement differs from the spec")
        result = describe_assembly(doc, root)
        save_model(doc, request["output"], [root, *links.values()])
        return result
    finally:
        App.closeDocument(doc.Name)


def _managed_links(root):
    objects = [obj for obj in root.Group if obj.TypeId == "App::Link" or hasattr(obj, "Shape")]
    known = [obj for obj in objects if obj.TypeId == "App::Link" and "CADMCPInstance" in obj.PropertiesList]
    if len(known) != len(objects):
        raise ValueError(f"{root.Label}: assembly contains an unsupported component")
    if len({obj.CADMCPInstance for obj in known}) != len(known):
        raise ValueError(f"{root.Label}: duplicate assembly instance IDs")
    return known


def _leaves(root, world, prefix=""):
    for link in _managed_links(root):
        name = prefix + link.CADMCPInstance
        source = link.LinkedObject
        if source is None or "Invalid" in link.State or "Error" in link.State:
            raise ValueError(f"{name}: invalid or missing linked component")
        if source.TypeId == ASSEMBLY_TYPE:
            yield from _leaves(source, world * link.LinkPlacement, name + "/")
        else:
            shape = link.Shape.copy()
            if shape.isNull() or not shape.Solids or not shape.isValid() or not hasattr(source, "DensityKgM3"):
                raise ValueError(f"{name}: linked component does not contain a valid solid")
            shape.Placement = world * shape.Placement
            mass = link.CatalogMassKg if link.CADMCPPlaceholder else shape.Volume * source.DensityKgM3 * 1e-9
            yield name, shape, mass, link.CADMCPPlaceholder


def describe_assembly(doc, root):
    leaves = list(_leaves(root, root.Placement))
    if not leaves:
        raise ValueError(f"{root.Label}: assembly has no usable components")
    box = Part.makeCompound([shape for _, shape, _, _ in leaves]).optimalBoundingBox(False, False)
    instances = []
    for link in _managed_links(root):
        matrix = link.LinkPlacement.toMatrix().A
        instances.append({"id": link.CADMCPInstance, "source_file": link.LinkedObject.Document.FileName,
                          "link_type": link.TypeId, "transform": [list(matrix[i:i + 4]) for i in range(0, 16, 4)],
                          "parameter_driven": bool(link.ExpressionEngine)})
    placeholders = [name for name, _, _, proxy in leaves if proxy]
    return {"kind": "assembly", "name": doc.Label, "instances": instances, "placeholder_instances": placeholders,
            "measured": {"source": "freecad", "mass_kg": sum(mass for _, _, mass, _ in leaves),
                         "mass_includes_catalog_values": bool(placeholders),
                         "volume_mm3": sum(shape.Volume for _, shape, _, _ in leaves),
                         "bbox_bounds_mm": [box.XMin, box.XMax, box.YMin, box.YMax, box.ZMin, box.ZMax],
                         "bbox_mm": [box.XLength, box.YLength, box.ZLength]},
            "regen": {"status": "ok", "errors": [], "warnings": []}}


def interference(root):
    components = [(name, shape, proxy, shape.BoundBox)
                  for name, shape, _, proxy in _leaves(root, root.Placement)]
    hits = []
    for (a, ashape, aproxy, abox), (b, bshape, bproxy, bbox) in combinations(components, 2):
        if (min(abox.XMax, bbox.XMax) <= max(abox.XMin, bbox.XMin)
                or min(abox.YMax, bbox.YMax) <= max(abox.YMin, bbox.YMin)
                or min(abox.ZMax, bbox.ZMax) <= max(abox.ZMin, bbox.ZMin)):
            continue
        common = ashape.common(bshape)
        if not common.isNull() and common.Volume > 1e-6:
            box = common.BoundBox
            hits.append({"a": a, "b": b, "volume_mm3": common.Volume,
                         "overlap_mm": [box.XLength, box.YLength, box.ZLength], "placeholder": aproxy or bproxy})
    return {"interferences": hits, "placeholder_instances": [name for name, _, proxy, _ in components if proxy]}
