"""Translate resolved placements to Inventor assembly occurrences and native constraints."""
from __future__ import annotations

import math
import re
from graphlib import TopologicalSorter
from pathlib import Path

from ...errors import CAPABILITY_UNSUPPORTED, DOC_NOT_FOUND, NATIVE_ERROR, SPEC_INVALID, CadError
from ...ir.assembly_resolve import identity, matmul, ref_frame, same_frame
from ..base import BuildResult
from .adapter import MM, _destination, _items, _regen

_AXES = "XYZ"
_UCS_PLANES = ("YZPlane", "XZPlane", "XYPlane")


def _xyz(point):
    return tuple(float(getattr(point, axis)) for axis in _AXES)


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def native_matrix(tg, frame):
    matrix = tg.CreateMatrix()
    origin = tg.CreatePoint(*(frame[i][3] * MM for i in range(3)))
    axes = [tg.CreateVector(*(frame[i][j] for i in range(3))) for j in range(3)]
    matrix.SetCoordinateSystem(origin, *axes)
    return matrix


def _frame(matrix):
    origin, *axes = matrix.GetCoordinateSystem()
    offset = _xyz(origin)
    vectors = list(map(_xyz, axes))
    return [[*(vector[i] for vector in vectors), offset[i] / MM] for i in range(3)] + [[0., 0., 0., 1.]]


def add_part_coordinate_systems(adapter, component, references):
    for reference in references.values():
        if reference.kind != "csys" or reference.name == "CS_Origin":
            continue
        systems = component.UserCoordinateSystems
        definition = systems.CreateDefinition()
        definition.Transformation = native_matrix(adapter.app.TransientGeometry, ref_frame(reference))
        ucs = systems.Add(definition)
        ucs.Name = reference.name
        ucs.Visible = False


def _planes(definition, occurrence=None, name="CS_Origin"):
    if name == "CS_Origin":
        native = [definition.WorkPlanes.Item(index) for index in (1, 2, 3)]
    else:
        frame = definition.UserCoordinateSystems.Item(name)
        native = [getattr(frame, plane) for plane in _UCS_PLANES]
    if occurrence is None:
        return native
    return [occurrence.CreateGeometryProxy(plane) for plane in native]


def _offset_expression(mm, variable, coefficient, values):
    if not isinstance(variable, str) or variable.strip() not in values:
        return mm * MM
    variable = variable.strip()
    remainder = mm - coefficient * values[variable]
    expression = variable if coefficient > 0 else f"-{variable}"
    return f"{expression} + ({remainder:.12g} mm)" if abs(remainder) > 1e-8 else expression


def _constrain_occurrence(definition, placed, other, instance, target, place, parameters):
    target_frame = identity() if target is None else matmul(
        target.transform, ref_frame(target.source.references[place.to.split(".", 1)[1]])
    )
    source_planes = _planes(placed.Definition, placed, place.align)
    target_def = other.Definition if other is not None else definition
    targets = _planes(target_def, other, place.to.split(".", 1)[1])
    source_geometry = [plane.Plane for plane in source_planes]
    target_geometry = [plane.Plane for plane in targets]
    pairs = []
    used = set()
    for index, (target_plane, geometry) in enumerate(zip(targets, target_geometry)):
        normal = _xyz(geometry.Normal)
        source_index = max(range(3), key=lambda j: abs(_dot(normal, _xyz(source_geometry[j].Normal))))
        source = source_geometry[source_index]
        orientation = _dot(normal, _xyz(source.Normal))
        if source_index in used or not math.isclose(abs(orientation), 1., abs_tol=1e-8):
            raise CadError(CAPABILITY_UNSUPPORTED, f"Inventor placement axes must be parallel or orthogonal: {instance.id}")
        used.add(source_index)
        basis = [target_frame[i][index] for i in range(3)]
        direction = _dot(normal, basis)
        if not math.isclose(abs(direction), 1., abs_tol=1e-8):
            raise CadError(NATIVE_ERROR, f"Inventor coordinate plane does not match the planned axis: {instance.id}")
        delta = [b - a for a, b in zip(_xyz(geometry.RootPoint), _xyz(source.RootPoint))]
        offset = _offset_expression(_dot(normal, delta) / MM, place.offset[index], 1 if direction > 0 else -1, parameters)
        pairs.append((target_plane, source_planes[source_index], offset, orientation))
    for axis, specified, (target_plane, source_plane, offset, orientation) in zip(_AXES, place.offset, pairs):
        add = definition.Constraints.AddFlushConstraint if orientation > 0 else definition.Constraints.AddMateConstraint
        constraint = add(target_plane, source_plane, offset)
        constraint.Name = f"CADMCP_{instance.id}_{axis}"
        if isinstance(offset, str):
            variable = specified.strip()
            if not re.search(rf"\b{re.escape(variable)}\b", str(constraint.Offset.Expression), re.I):
                raise CadError(NATIVE_ERROR, f"Inventor did not retain the {variable} offset for {constraint.Name}")


def assembly_components(doc):
    components = []
    for occurrence in _items(doc.ComponentDefinition.Occurrences):
        if occurrence.Suppressed:
            continue
        descriptor = occurrence.ReferencedDocumentDescriptor
        components.append({"instance": occurrence.Name, "file": descriptor.ReferencedFileDescriptor.FullFileName,
                           "grounded": bool(occurrence.Grounded), "transform": _frame(occurrence.Transformation)})
    return components


def signed_placement_controls(definition):
    controls = set()
    for constraint in _items(definition.Constraints):
        if not re.fullmatch(r"CADMCP_.+_[XYZ]", constraint.Name):
            continue
        # These constraints link a single offset parameter, optionally plus a fixed distance.
        offset = getattr(constraint, "Offset", None)
        if offset is not None and (match := re.match(r"^-?\s*([A-Za-z][A-Za-z0-9_]*)\b", str(offset.Expression).strip())):
            controls.add(match[1].casefold())
    return controls


def measure_interference(adapter, doc):
    definition = doc.ComponentDefinition
    occurrences = adapter.app.TransientObjects.CreateObjectCollection()
    for item in _items(definition.Occurrences):
        if not item.Suppressed:
            occurrences.Add(item)
    if occurrences.Count < 2:
        return []
    results = definition.AnalyzeInterference(occurrences)
    findings = []
    for pair in _items(results):
        volume = float(pair.Volume) / MM ** 3
        if not math.isfinite(volume) or volume < 0:
            raise CadError(NATIVE_ERROR, "Inventor returned an invalid interference volume")
        if volume > 0:
            findings.append({"components": sorted((pair.OccurrenceOne.Name, pair.OccurrenceTwo.Name)), "volume_mm3": volume})
    return sorted(findings, key=lambda item: item["components"])


def build_assembly(adapter, spec, assembly, out_dir, component_files):
    path = _destination(out_dir, spec.name, adapter.ext["assembly"])
    components = {c.id: c for c in spec.components}
    instances = {item.id: item for item in assembly.instances}
    if len(instances) != len(assembly.instances):
        raise CadError(SPEC_INVALID, "Inventor occurrence names must be unique after array expansion")
    first = {}
    files = {}
    for instance in assembly.instances:
        first.setdefault(instance.component, instance.id)
        file = component_files.get(instance.component)
        if file is None or not Path(file).is_file():
            raise CadError(DOC_NOT_FOUND, f"No native Inventor file for {instance.component}")
        files[instance.id] = Path(file).resolve()
    dependency = {}
    for name, instance in instances.items():
        place = components[instance.component].place
        target = place.to.split(".", 1)[0] if place else "ASM"
        dependency[name] = first[target] if target != "ASM" else None
    order = TopologicalSorter({name: (() if target is None else (target,)) for name, target in dependency.items()})

    # Only literal parameters have a single unambiguous length unit for a native offset.
    used_parameters = {value.strip() for c in spec.components if c.place for value in c.place.offset if isinstance(value, str)}
    variables = {name: assembly.parameters[name] for name, value in spec.parameters.items()
                 if type(value) in (int, float) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name)
                 and name in used_parameters}
    loaded = adapter._loaded()
    doc = adapter._new_document("assembly")
    try:
        adapter._set_identity(doc, spec.part_no, spec.title)
        cd, tg = doc.ComponentDefinition, adapter.app.TransientGeometry
        for name, value in variables.items():
            cd.Parameters.UserParameters.AddByValue(name, value * MM, "mm")
        placed = {}
        for name in order.static_order():
            instance = instances[name]
            place = components[instance.component].place
            occurrence = cd.Occurrences.Add(str(files[name]), native_matrix(tg, instance.transform))
            occurrence.Name = name
            occurrence.Grounded = place is None
            placed[name] = occurrence
            if place:
                target = dependency[name]
                _constrain_occurrence(cd, occurrence, placed.get(target), instance, instances.get(target), place, variables)
        cd.BOM.StructuredViewEnabled = True
        cd.BOM.StructuredViewFirstLevelOnly = True
        adapter._update(doc)
        actual = {row["instance"]: row for row in assembly_components(doc)}
        if set(actual) != set(instances) or any(
            Path(actual[name]["file"]).resolve() != files[name]
            or actual[name]["grounded"] != (components[instance.component].place is None)
            or not same_frame(instance.transform, actual[name]["transform"], 1e-5)
            for name, instance in instances.items()
        ):
            raise CadError(NATIVE_ERROR, f"Inventor assembly did not retain the planned occurrence placement: {actual}")
        references, unresolved = adapter._native_references(doc)
        if unresolved or set(references) != set(files.values()):
            raise CadError(NATIVE_ERROR, f"Inventor assembly resolved unexpected components: {references}, {unresolved}")
        measured = adapter._solid(doc)
        interferences = measure_interference(adapter, doc)
        adapter._save_as(doc, path)
        return BuildResult(path, _regen(), {"source": "cad", **measured}, {"interferences": interferences})
    except CadError:
        raise
    except Exception as exc:
        raise CadError(NATIVE_ERROR, f"Inventor assembly build failed for {path.name}: {exc}") from exc
    finally:
        try:
            doc.Close(True)
        finally:
            adapter.unload_generated([p for p in adapter._loaded() if p not in loaded])
