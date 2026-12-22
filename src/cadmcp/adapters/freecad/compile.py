"""Translate resolved models into requests for the FreeCAD Python process."""
from __future__ import annotations

import math
from dataclasses import asdict

from ...errors import CAPABILITY_UNSUPPORTED, DOC_NOT_FOUND, SPEC_INVALID, CadError
from ...expr import evaluate
from ...ir.assembly import AssemblySpec
from ...ir.assembly_resolve import ResolvedAssembly, matmul, rotate_xyz, translate
from ...ir.resolve import ResolvedPart, ResolvedProfile, face_plane


def _point(center, radius, angle):
    return (center[0] + radius * math.cos(angle), center[1] + radius * math.sin(angle))


def _arc(center, radius, start, end):
    return {"arc": [_point(center, radius, a) for a in (start, (start + end) / 2, end)]}


def _closed_edges(arcs):
    edges = []
    for prev, arc in zip(arcs[-1:] + arcs[:-1], arcs):
        start, end = prev["arc"][-1], arc["arc"][0]
        if math.dist(start, end) > 1e-9:
            edges.append({"line": [start, end]})
        edges.append(arc)
    return edges


def _slot(a, b, width):
    if math.dist(a, b) <= 1e-9:
        return [{"circle": [a, width / 2]}]
    angle = math.atan2(b[1] - a[1], b[0] - a[0])
    half = math.pi / 2
    return _closed_edges([_arc(a, width / 2, angle + half, angle + 3 * half),
                          _arc(b, width / 2, angle - half, angle + half)])


def _profile(profile: ResolvedProfile) -> list[dict]:
    data = profile.data
    if profile.shape == "circle":
        return [{"circle": [data["center"], data["diameter"] / 2]}]
    if profile.shape == "slot":
        half = (data["length"] - data["width"]) / 2
        angle = math.radians(data["angle"])
        return _slot(_point(data["center"], -half, angle),
                     _point(data["center"], half, angle), data["width"])
    radius = data.get("corner_radius", 0)
    if profile.shape == "rect" and radius > 0:
        u0, u1, v0, v1 = profile.bbox2d
        centers = [(u0 + radius, v0 + radius), (u1 - radius, v0 + radius),
                   (u1 - radius, v1 - radius), (u0 + radius, v1 - radius)]
        return _closed_edges([_arc(c, radius, i * math.pi / 2, (i + 1) * math.pi / 2)
                              for i, c in enumerate(centers, start=2)])
    pts = profile.outline
    return [{"line": [a, b]} for a, b in zip(pts, pts[1:] + pts[:1])]


def compile_part(part: ResolvedPart) -> dict:
    if any(h.cbore and h.drill_point_depth for h in part.holes):
        raise CadError(CAPABILITY_UNSUPPORTED, "freecad: explicit counterbore drill point is unsupported")
    if part.base_type != "extrude" or part.profile is None or part.thickness is None:
        raise CadError(CAPABILITY_UNSUPPORTED, f"FreeCAD: base {part.base_type!r} is unsupported")
    if part.finishes or part.casting or part.gear:
        raise CadError(CAPABILITY_UNSUPPORTED, "FreeCAD: edge finishes, castings and gears are unsupported")

    def feature(kind, name, face, coord, depth, geometry, through=False, callout=None, follows_pad=False):
        return {"kind": kind, "label": name, "face": face, "coord": coord, "depth": depth,
                "geometry": geometry, "through": through, "callout": callout, "follows_pad": follows_pad}

    ops = [feature("pad", "Base pad", "top", 0, part.thickness, _profile(part.profile))]
    for boss in part.bosses:
        ops.append(feature("pad", boss["name"], boss["face"], boss["z0"], boss["height"], _profile(boss["profile"])))
    for pocket in part.pockets:
        coord = face_plane(pocket["face"], part.bbox, pocket["at"])
        ops.append(feature("pocket", pocket["name"], pocket["face"], coord, pocket["depth"],
                           _profile(pocket["profile"]), pocket["through"],
                           follows_pad=pocket["face"] == "top" and pocket["at"] is None and not part.bosses))
    for hole in part.holes:
        coord = face_plane(hole.face, part.bbox, hole.at)
        follows_pad = hole.face == "top" and hole.at is None and not part.bosses
        if hole.slot:
            geometry = [edge for inst in hole.instances for edge in
                        _slot(*hole.capsule(inst)[:2], hole.slot["width"])]
        else:
            geometry = [{"circle": [inst.uv, hole.drill / 2]} for inst in hole.instances]
        ops.append(feature("pocket", hole.name, hole.face, coord, hole.depth, geometry, hole.through,
                           callout=hole.callout, follows_pad=follows_pad))
        if hole.cbore or hole.csink:
            diameter, depth = hole.cbore or (hole.csink, (hole.csink - hole.drill) / 2)
            recess = [{"circle": [inst.uv, diameter / 2]} for inst in hole.instances]
            mouth = feature("loft" if hole.csink else "pocket", f"{hole.name} mouth", hole.face,
                            coord, depth, recess, follows_pad=follows_pad)
            if hole.csink:
                # One loft per pair of circles. A through-hole's lower loft section
                # ends at the wall of the existing cylindrical pocket.
                for i, (outer, inner) in enumerate(zip(recess, geometry), start=1):
                    ops.append({**mouth, "label": f"{mouth['label']} {i}", "geometry": [outer],
                                "lower_geometry": [inner]})
            else:
                ops.append(mouth)
    return {"label": part.name, "density": part.density, "operations": ops,
            "references": [asdict(ref) for ref in part.references.values()],
            "properties": {**part.properties, "PartNumber": part.part_no, "Title": part.title,
                           "MaterialName": part.material, "SurfaceTreatment": part.surface_treatment or ""}}


def compile_assembly(spec: AssemblySpec, model: ResolvedAssembly, component_files) -> dict:
    if len({instance.id for instance in model.instances}) != len(model.instances):
        raise CadError(SPEC_INVALID, "FreeCAD assembly instance names must be unique after array expansion")
    components = {c.id: c for c in spec.components}
    first = {}
    result = []
    for instance in model.instances:
        part = instance.source
        component = components[instance.component]
        file = component_files.get(component.id)
        if file is None:
            raise CadError(DOC_NOT_FOUND, f"missing FreeCAD document for {component.id}")
        matrix = instance.transform
        placeholder = component.source.startswith("lib:")
        # Generated library envelopes use z=0 at their bottom. Convert that
        # native model origin back to the coordinates recorded in the library.
        shift = part.bbox.zmin if placeholder else 0
        native_matrix = matmul(matrix, translate(0, 0, shift))
        item = {"id": instance.id, "component": component.id, "file": str(file.resolve()),
                "matrix": native_matrix, "placeholder": placeholder, "origin_shift": shift,
                "catalog_mass": part.mass_kg if placeholder else None}
        if component.id in first:
            origin = first[component.id]
            item["array_offset"] = [matrix[i][3] - origin[i][3] for i in range(3)]
        else:
            first[component.id] = matrix
            if (place := component.place) is not None:
                target, _, reference = place.to.partition(".")
                offset = [evaluate(v, model.parameters) for v in place.offset]
                rotation = [evaluate(v, model.parameters) for v in place.rotate]
                item["placement"] = {"own": place.align, "target": target, "reference": reference,
                                     "offset": matmul(translate(*offset), rotate_xyz(*rotation))}
        result.append(item)
    return {"name": model.name, "title": model.title, "part_no": model.part_no, "properties": model.properties,
            "instances": result}
