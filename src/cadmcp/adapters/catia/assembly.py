"""Translate resolved rigid placements into CATIA V5 Product Structure."""
from __future__ import annotations

import math
import re
from pathlib import Path

from ...errors import CAPABILITY_UNSUPPORTED, DOC_NOT_FOUND, NATIVE_ERROR, SPEC_INVALID, CadError
from ...ir.assembly_resolve import identity, matmul, same_frame, world_box
from ...ir.resolve import Box

NATIVE_EXTENSIONS = {".catpart", ".catproduct"}
FIX_PREFIX = "CADMCP_Fix_"
REFERENCE_CONSTRAINT = 0
FIX_IN_SPACE = 1
CONSTRAINT_OK = 0
FRAME_TOLERANCE = 1e-5


def _items(collection):
    return (collection.Item(i) for i in range(1, collection.Count + 1))


def _valid_name(name):
    return bool(name.strip()) and not re.search(r"[/\\!\x00-\x1f]", name)


def compile_placements(assembly, component_files, destination):
    placements, names = {}, set()
    for instance in assembly.instances:
        name = instance.id
        if not _valid_name(name) or name.casefold() in names:
            raise CadError(SPEC_INVALID, f"Invalid or duplicate CATIA occurrence name {name!r}")
        names.add(name.casefold())
        candidate = component_files.get(instance.component)
        if candidate is None or not candidate.is_file():
            raise CadError(DOC_NOT_FOUND, f"No native CATIA file for {instance.component}")
        source = candidate.resolve()
        if source.parent != destination.parent or source == destination or source.suffix.casefold() not in NATIVE_EXTENSIONS:
            raise CadError(CAPABILITY_UNSUPPORTED, f"CATIA assembly components must be native sibling files: {source}")
        placements[name] = (source, instance.transform)
    return placements


def _occurrence_reference(product, name):
    path = f"{product.Name}/{name}/"
    return product.CreateReferenceFromName(f"{path}!{path}")


def insert_occurrence(children, name, source, frame):
    index = children.Count + 1
    children.AddComponentsFromFiles((str(source),), "All")
    if children.Count != index:
        raise CadError(NATIVE_ERROR, f"CATIA did not insert one occurrence for {source}")
    instance = children.Item(index)
    instance.Name = name
    # CATIA stores X, Y and Z axes by column, followed by the origin in millimetres.
    instance.Position.SetComponents(tuple(frame[row][col] for col in range(4) for row in range(3)))
    return instance


def author_product(doc, spec, placements):
    product = doc.Product
    product.PartNumber = spec.part_no or spec.name
    product.Nomenclature = spec.title
    if not _valid_name(str(product.Name)):
        raise CadError(SPEC_INVALID, "CATIA assembly root name cannot contain reference path separators")
    children = product.Products
    constraints = product.Connections("CATIAConstraints")
    for name, (source, frame) in placements.items():
        insert_occurrence(children, name, source, frame)
        ground = constraints.AddMonoEltCst(REFERENCE_CONSTRAINT, _occurrence_reference(product, name))
        ground.ReferenceType = FIX_IN_SPACE
        ground.Name = FIX_PREFIX + name
    product.Update()


def _frame(adapter, instance):
    native = adapter._array("OccurrencePosition", instance.Position)
    if len(native) != 12:
        raise CadError(NATIVE_ERROR, f"CATIA returned an invalid transform for {instance.Name}")
    x, y, z = (native[i:i + 3] for i in (0, 3, 6))
    normal = (x[1] * y[2] - x[2] * y[1], x[2] * y[0] - x[0] * y[2], x[0] * y[1] - x[1] * y[0])
    if (any(not math.isclose(math.hypot(*axis), 1, abs_tol=FRAME_TOLERANCE) for axis in (x, y, z))
            or not math.isclose(sum(a * b for a, b in zip(x, y)), 0, abs_tol=FRAME_TOLERANCE)
            or any(not math.isclose(a, b, abs_tol=FRAME_TOLERANCE) for a, b in zip(normal, z))):
        raise CadError(NATIVE_ERROR, f"CATIA returned a non-rigid transform for {instance.Name}")
    return [[native[col * 3 + row] for col in range(4)] for row in range(3)] + [[0., 0., 0., 1.]]


def reference_document(occurrence):
    name = str(occurrence.Name)
    try:
        doc = occurrence.ReferenceProduct.Parent
        source = Path(doc.FullName)
    except Exception as exc:
        raise CadError(NATIVE_ERROR, f"CATIA could not resolve the native source of {name}",
                       hint="检查组件文件及 CATIA 的 Load referenced documents 设置") from exc
    if not source.is_absolute() or not source.is_file():
        raise CadError(NATIVE_ERROR, f"CATIA occurrence {name} did not resolve a saved native document")
    return doc, source.resolve()


def _direct_components(adapter, document, directory):
    product = document.Product
    constraints = {}
    for item in _items(product.Connections("CATIAConstraints")):
        name = str(item.Name)
        if name.startswith(FIX_PREFIX):
            if name in constraints:
                raise CadError(NATIVE_ERROR, f"CATIA product has duplicate fixed constraints named {name!r}")
            constraints[name] = item
    children = {}
    for occurrence in _items(product.Products):
        name = str(occurrence.Name)
        if not _valid_name(name) or name.casefold() in children:
            raise CadError(NATIVE_ERROR, f"CATIA returned an ambiguous occurrence name {name!r}")
        source_doc, source = reference_document(occurrence)
        if source.parent != directory or source.suffix.casefold() not in NATIVE_EXTENSIONS:
            raise CadError(NATIVE_ERROR, f"CATIA occurrence {name} resolved outside its native package: {source}")
        ground = constraints.pop(FIX_PREFIX + name, None)
        if ground is not None and (int(ground.Type) != REFERENCE_CONSTRAINT or int(ground.ReferenceType) != FIX_IN_SPACE
                                   or int(ground.Status) != CONSTRAINT_OK or ground.IsInactive()
                                   or ground.GetConstraintElement(1).DisplayName != _occurrence_reference(product, name).DisplayName):
            raise CadError(NATIVE_ERROR, f"CATIA fix-in-space constraint for {name} is unsolved or misbound")
        children[name.casefold()] = ({"instance": name, "file": str(source), "part_no": str(source_doc.Product.PartNumber),
                                      "fixed": ground is not None,
                                      "transform": _frame(adapter, occurrence)}, source_doc)
    if not children or constraints:
        raise CadError(NATIVE_ERROR, "CATIA product has no occurrences or has orphaned managed constraints")
    return list(children.values())


def read_product(adapter, document, directory):
    """Read each document's local placements once, then expand repeated occurrences in context."""
    direct, part_geometry, links, leaves, boxes, volumes = {}, {}, {}, [], [], []

    def walk(doc, prefix, parent, ancestors):
        owner = Path(doc.FullName).resolve()
        if owner in ancestors:
            raise CadError(NATIVE_ERROR, f"CATIA product contains a cyclic reference: {owner}")
        if owner not in direct:
            direct[owner] = _direct_components(adapter, doc, directory)
            links[str(owner)] = sorted({row["file"] for row, _ in direct[owner]})
        for row, child in direct[owner]:
            source = Path(row["file"])
            name = "/".join((*prefix, row["instance"]))
            world = matmul(parent, row["transform"])
            if source.suffix.casefold() == ".catproduct":
                walk(child, (*prefix, row["instance"]), world, ancestors | {owner})
                continue
            if source not in part_geometry:
                part_geometry[source] = adapter._measure(child)
            part = part_geometry[source]
            leaves.append({"instance": name, "file": str(source), "transform": world,
                           "local_bounds_mm": part.get("bounds_mm")})
            volumes.append(part["volume_mm3"])
            if "bounds_mm" in part:
                boxes.append(world_box(world, Box(*part["bounds_mm"])))

    root = Path(document.FullName).resolve()
    walk(document, (), identity(), set())
    result = {"kind": "assembly", "part_no": str(document.Product.PartNumber),
              "components": [row for row, _ in direct[root]], "leaf_instances": leaves,
              "references": links[str(root)], "reference_graph": links,
              "package_files": sorted({file for children in links.values() for file in children}),
              "volume_mm3": math.fsum(volumes)}
    if len(boxes) == len(leaves):
        bounds = Box(min(b.xmin for b in boxes), max(b.xmax for b in boxes), min(b.ymin for b in boxes),
                     max(b.ymax for b in boxes), min(b.zmin for b in boxes), max(b.zmax for b in boxes))
        result.update(bbox_mm=list(bounds.size), bbox_bounds_mm=[bounds.xmin, bounds.xmax, bounds.ymin, bounds.ymax,
                                                               bounds.zmin, bounds.zmax])
    return result


def verify_placements(report, placements):
    actual = {row["instance"]: row for row in report["components"]}
    if actual.keys() != placements.keys():
        raise CadError(NATIVE_ERROR, "CATIA saved occurrences do not match the assembly specification")
    for name, (source, expected) in placements.items():
        row = actual[name]
        if not row["fixed"] or Path(row["file"]) != source or not same_frame(row["transform"], expected, FRAME_TOLERANCE):
            raise CadError(NATIVE_ERROR, f"CATIA occurrence {name} has the wrong reference, pose or fix constraint")


def same_product(left, right, left_root, right_root):
    if left["part_no"] != right["part_no"]:
        return False
    for key in ("components", "leaf_instances"):
        before = {row["instance"]: row for row in left[key]}
        after = {row["instance"]: row for row in right[key]}
        if before.keys() != after.keys():
            return False
        for name, row in before.items():
            other = after[name]
            if (Path(row["file"]).relative_to(left_root) != Path(other["file"]).relative_to(right_root)
                    or row.get("part_no") != other.get("part_no")
                    or row.get("fixed") != other.get("fixed")
                    or not same_frame(row["transform"], other["transform"], FRAME_TOLERANCE)):
                return False
    return True
