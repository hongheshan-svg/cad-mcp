"""Translate resolved instances and verify NX's measured assembly state."""
from __future__ import annotations

from collections import defaultdict
from math import isfinite
from pathlib import Path
from xml.etree import ElementTree as ET

from ...errors import CAPABILITY_UNSUPPORTED, DOC_NOT_FOUND, NATIVE_ERROR, SPEC_INVALID, CadError
from ...ir.assembly_resolve import same_frame


def _vector(node, key, length):
    try:
        values = [float(n) for n in node.attrib[key].split()]
    except (KeyError, ValueError) as exc:
        raise CadError(NATIVE_ERROR, f"NX returned an invalid {key} vector") from exc
    if len(values) != length or not all(isfinite(n) for n in values):
        raise CadError(NATIVE_ERROR, f"NX returned an invalid {key} vector")
    return values


def compile_assembly(spec, resolved, directory, component_files, version):
    specs = {item.id: item for item in spec.components}
    instances = {item.id: item for item in resolved.instances}
    if len({name.casefold() for name in instances}) != len(resolved.instances):
        raise CadError(SPEC_INVALID, "NX component instance names must be unique regardless of case")
    paths, first = {}, {}
    for instance in resolved.instances:
        file = component_files.get(instance.component)
        if file is None or not file.is_file():
            raise CadError(DOC_NOT_FOUND, f"NX component {instance.component} has no native file")
        path = file.resolve()
        if path.parent != directory or path.suffix.lower() != ".prt":
            raise CadError(CAPABILITY_UNSUPPORTED, f"NX component {instance.component} must be a .prt beside its assembly")
        paths[instance.id] = path
        first.setdefault(instance.component, instance.id)

    parent = {}
    for name, instance in instances.items():
        place = specs[instance.component].place
        target = place.to.split(".", 1)[0] if place else "ASM"
        parent[name] = first[target] if target != "ASM" else None
    groups = defaultdict(list)
    for name in instances:
        root = name
        while parent[root] is not None:
            root = parent[root]
        if name != root:
            groups[root].append(name)

    request = ET.Element("build_assembly", version=version, package=str(directory), part_no=spec.part_no, title=spec.title)
    expected_constraints = set()
    for root in (name for name, target in parent.items() if target is None):
        members = [root, *groups[root]]
        group = ET.SubElement(request, "group", root=root)
        for name in members:
            m = instances[name].transform
            ET.SubElement(group, "member", instance=name, source=str(paths[name]),
                          origin=" ".join(str(m[i][3]) for i in range(3)),
                          axes=" ".join(str(m[i][j]) for j in range(3) for i in range(3)))
        expected_constraints.add(("fix", (root,)))
        if len(members) > 1:
            expected_constraints.add(("bond", tuple(sorted(members))))
    return request, paths, {name: item.transform for name, item in instances.items()}, expected_constraints


def read_assembly(result):
    envelope = result.find("envelope")
    if envelope is None:
        raise CadError(NATIVE_ERROR, "NX did not measure assembly occurrence solids")
    bounds = _vector(envelope, "bounds", 6)
    size = [hi - lo for lo, hi in zip(bounds[:3], bounds[3:])]
    if any(length <= 0 for length in size):
        raise CadError(NATIVE_ERROR, "NX returned an invalid assembly envelope")
    components = []
    for item in result.findall("component"):
        origin = _vector(item, "origin", 3)
        axes = _vector(item, "axes", 9)
        pose = [[axes[i + 3*j] for j in range(3)] + [origin[i]] for i in range(3)] + [[0., 0., 0., 1.]]
        components.append({"instance": item.attrib["instance"], "file": item.attrib["source"], "transform": pose})
    constraints = [{"type": item.attrib["type"].lower(), "status": item.attrib["status"].lower(),
                    "components": sorted(ref.attrib["instance"] for ref in item.findall("member"))}
                   for item in result.findall("constraint")]
    return {"source": "cad", "kind": "assembly", "bbox_mm": size,
            "bbox_bounds_mm": [bounds[i] for i in (0, 3, 1, 4, 2, 5)], "components": components,
            "constraints": constraints}


def check_assembly(result, expected_files, expected_poses, expected_constraints):
    report = read_assembly(result)
    parts = {item["instance"]: item for item in report["components"]}
    if len(parts) != len(report["components"]) or parts.keys() != expected_files.keys() or any(
        Path(parts[name]["file"]).resolve() != file or not same_frame(parts[name]["transform"], expected_poses[name], 1e-5)
        for name, file in expected_files.items()
    ):
        raise CadError(NATIVE_ERROR, f"NX assembly did not retain the planned component references and placements: {parts}")
    constraints = report["constraints"]
    known = {(c["type"], tuple(c["components"])) for c in constraints}
    if (len(constraints) != len(expected_constraints) or known != expected_constraints
            or any(c["status"] != "solved" for c in constraints)):
        raise CadError(NATIVE_ERROR, f"NX assembly constraints did not solve for the planned component groups: {constraints}")
    return report


def read_interference(result):
    check = result.find("interference")
    if check is None:
        raise CadError(NATIVE_ERROR, "NX did not return a native interference measurement")
    return [{"components": sorted((hit.attrib["first"], hit.attrib["second"]))} for hit in check.findall("pair")]
