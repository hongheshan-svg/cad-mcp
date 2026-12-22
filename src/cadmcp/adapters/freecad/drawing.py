"""Translate a supported CADMCP drawing plan into FreeCAD TechDraw inputs."""
from __future__ import annotations

import math
import xml.etree.ElementTree as ET
from collections import defaultdict

from ...detailing import (BOM_COLS, ISO_FACTOR, REV_COLUMNS, VIEW_AXES, DrawingPlan, baseline_dim_positions,
                          bom_display, hole_view, notes_origin, radial_dim_positions, revision_rows, scale_label, vc, vrange)
from ...errors import CAPABILITY_UNSUPPORTED, CadError
from ...ir.assembly_resolve import ResolvedAssembly
from ...ir.resolve import ResolvedPart

_SVG = "http://www.w3.org/2000/svg"
_FREECAD = "http://www.freecadweb.org/wiki/index.php?title=Svg_Namespace"
_AXIS = {"x": (1, 0, 0), "y": (0, 1, 0), "z": (0, 0, 1)}


def _axis(name: str) -> tuple[int, ...]:
    sign = -1 if name.startswith("-") else 1
    return tuple(sign * x for x in _AXIS[name[-1]])


def _projection(view: str) -> tuple[tuple[int, ...], tuple[int, ...]]:
    if view == "iso":
        return (1, -1, 1), (1, 1, 0)
    horizontal, vertical = map(_axis, VIEW_AXES[view])
    hx, hy, hz = horizontal
    vx, vy, vz = vertical
    return (hy * vz - hz * vy, hz * vx - hx * vz, hx * vy - hy * vx), horizontal


def _template(plan: DrawingPlan) -> str:
    width, height = plan.sheet_size
    svg = ET.Element("svg", {"xmlns": _SVG, "xmlns:freecad": _FREECAD, "width": f"{width:g}mm",
                             "height": f"{height:g}mm", "viewBox": f"0 0 {width:g} {height:g}"})

    def rect(x, y, w, h, stroke):
        ET.SubElement(svg, "rect", {"x": f"{x:g}", "y": f"{height - y - h:g}", "width": f"{w:g}",
                                    "height": f"{h:g}", "fill": "none", "stroke": "black",
                                    "stroke-width": f"{stroke:g}"})

    def text(x, y, value, size=3, key=None):
        attrs = {"x": f"{x:g}", "y": f"{height - y:g}", "fill": "black",
                 "font-family": "sans-serif", "font-size": f"{size:g}"}
        if key:
            attrs["freecad:editable"] = key
        elem = ET.SubElement(svg, "text", attrs)
        ET.SubElement(elem, "tspan").text = value or " "

    ET.SubElement(svg, "rect", {"x": "0", "y": "0", "width": str(width), "height": str(height), "fill": "white"})
    rect(5, 5, width - 10, height - 10, 0.5)
    fields = (("名称", "name"), ("图号", "part_no"), ("材料", "material"), ("质量", "mass"),
              ("比例", "scale"), ("投影", "projection"), ("设计", "designer"), ("日期", "date"),
              ("其余表面", "surface_finish"), ("版本", "revision"))
    x0 = width - 185
    rows = revision_rows(plan)
    row_height = 5.6 if rows else 11.2
    for i, (label, key) in enumerate(fields):
        x, y = x0 + 90 * (i % 2), 61 - row_height * (i // 2 + 1)
        baseline = y + (row_height - 3) / 2 + 0.5
        rect(x, y, 90, row_height, 0.25)
        text(x + 2, baseline, label)
        text(x + 19, baseline, plan.title_block.get(key, ""), 3.5, key)

    if rows:
        columns = list(zip(REV_COLUMNS, ("rev", "description", "date", "by")))
        total = sum(w for (_, w), _ in columns)
        entries = [{k: label for (label, _), k in columns}, *rows]
        for i, row in enumerate(entries):
            x, y = x0, 33 - 4 * (i + 1)
            for (_, w), key in columns:
                w = 180 * w / total
                rect(x, y, w, 4, 0.25)
                value = row.get(key, "")[:26] if key == "description" else row.get(key, "")
                text(x + 1.5, y + 1.1, value, 2.6, f"rev_{i}_{key}" if i else None)
                x += w

    nx, ny = notes_origin(plan)
    for i, note in enumerate(reversed(plan.notes)):
        text(nx, ny + 5 * i, note, 3.5, f"note_{len(plan.notes) - i}")
    return ET.tostring(svg, encoding="unicode")


def _views(plan):
    if not plan.views or plan.sections or any(v.type not in {*VIEW_AXES, "iso"}
            or v.breaks or v.local_sections or v.full_section for v in plan.views):
        raise CadError(CAPABILITY_UNSUPPORTED, "FreeCAD TechDraw currently supports orthographic and isometric views")
    if len({v.type for v in plan.views}) != len(plan.views):
        raise CadError(CAPABILITY_UNSUPPORTED, "FreeCAD TechDraw expects one view per projection direction")
    result = {}
    for view in plan.views:
        direction, horizontal = _projection(view.type)
        result[view.type] = {"name": view.type, "direction": direction, "horizontal": horizontal,
                             "origin": view.origin_on_sheet, "scale": view.scale * ISO_FACTOR if view.type == "iso" else view.scale,
                             "hidden_lines": False, "holes": [], "centerlines": []}
    return result


def _page(plan, views, dimensions):
    return {"name": plan.name, "scale": plan.scale, "size": plan.sheet_size,
            "projection": {"first_angle": "First angle", "third_angle": "Third angle"}[plan.projection],
            "template": _template(plan), "views": list(views.values()), "dimensions": dimensions}


def compile_assembly_drawing(plan: DrawingPlan, assembly: ResolvedAssembly) -> dict:
    if plan.asm_section:
        raise CadError(CAPABILITY_UNSUPPORTED, "FreeCAD TechDraw does not yet support assembly sectioning")
    views = _views(plan)
    for view in plan.views:
        scale = views[view.type]["scale"]
        if not math.isclose(scale, plan.scale):
            views[view.type]["scale_caption"] = (scale_label(scale), view.size_mm[1] / 2 + 5)
    dimensions = []
    for dim in plan.dims:
        axes = VIEW_AXES.get(dim.view, ())
        detail = dim.extra or {}
        if dim.kind != "linear" or dim.axis not in axes or "sheet_pos" not in detail:
            raise CadError(CAPABILITY_UNSUPPORTED, f"FreeCAD TechDraw cannot place {dim.kind} ({dim.ref})")
        dimension = {"ref": dim.ref, "view": dim.view, "value": dim.value, "position": detail["sheet_pos"]}
        if dim.ref.startswith("overall_"):
            dimension["extent_axis"] = axes.index(dim.axis)
        elif detail.get("install") and "sheet_pts" in detail:
            view = views[dim.view]
            axis = axes.index(dim.axis)
            radius = detail["holes"][0][2]
            centers = []
            for point in detail["sheet_pts"]:
                centers.append(tuple((point[i] - view["origin"][i] - (radius if i != axis else 0)) / view["scale"]
                                     + sum(vrange(assembly.bbox, model_axis)) / 2 for i, model_axis in enumerate(axes)))
            dimension.update(axis=axis, projected_points=centers)
        else:
            raise CadError(CAPABILITY_UNSUPPORTED, f"FreeCAD TechDraw cannot associate assembly dimension {dim.ref}")
        dimensions.append(dimension)

    rows = [bom_display(row) + [row["part_no"]] for row in sorted(plan.bom, key=lambda row: -row["item"])]
    width = sum(column_width for _, column_width in BOM_COLS)
    table_height = 7 * (len(rows) + 1)
    bottom = notes_origin(plan)[1] + 1 + 5 * len(plan.notes)
    if rows and bottom + table_height > plan.sheet_size[1] - 5:
        raise CadError(CAPABILITY_UNSUPPORTED, "FreeCAD TechDraw has no room for the BOM on this sheet",
                       hint="指定更大图幅")
    if plan.balloons and plan.views[0].type not in VIEW_AXES:
        raise CadError(CAPABILITY_UNSUPPORTED, "FreeCAD TechDraw needs an orthographic primary view for balloons")
    return {**_page(plan, views, dimensions), "assembly": True,
            "bom": {"columns": BOM_COLS, "rows": rows,
                    "position": (plan.sheet_size[0] - 5 - width / 2, bottom + table_height / 2)},
            "balloons": plan.balloons, "balloon_view": plan.views[0].type,
            "instances": {row["part_no"]: row["instances"] for row in assembly.bom()},
            "axes": plan.axes}


def compile_drawing(plan: DrawingPlan, part: ResolvedPart) -> dict:
    if (part.base_type != "extrude" or part.profile is None or part.profile.shape != "rect"
            or part.pockets or part.bosses or part.finishes or part.casting or part.gear):
        raise CadError(CAPABILITY_UNSUPPORTED, "FreeCAD TechDraw currently supports rectangular plates")
    if any(h.face not in {"top", "bottom"} or h.type not in {"simple", "clearance"} or not h.through
           or h.at is not None or h.csink or h.circular or h.tolerance for h in part.holes):
        raise CadError(CAPABILITY_UNSUPPORTED, "FreeCAD TechDraw supports plain round through holes normal to the plate")
    if plan.hole_table or plan.missing_views:
        raise CadError(CAPABILITY_UNSUPPORTED, "FreeCAD TechDraw needs direct views and dimensions for the holes")
    views = _views(plan)
    for name, view in views.items():
        view["hidden_lines"] = bool(part.holes) and name not in {"top", "bottom", "iso"}

    def relative(point, axes):
        return tuple(coord - sum(vrange(part.bbox, axis)) / 2 for coord, axis in zip(point, axes))

    hole_groups = {}
    for h in part.holes:
        name = hole_view(h.face, views.keys())
        if name is None:
            raise CadError(CAPABILITY_UNSUPPORTED, f"FreeCAD TechDraw cannot project hole {h.name}")
        axes = VIEW_AXES[name]
        holes = [{"center": relative([vc(i.xyz, axis) for axis in axes], axes), "diameter": h.drill}
                 for i in h.instances]
        hole_groups[h.name] = holes
        views[name]["holes"].extend(holes)

    for view in views.values():
        alignments = []
        for axis in (0, 1):
            same_ordinate = defaultdict(list)
            for h in view["holes"]:
                same_ordinate[round(h["center"][axis], 3)].append(h)
            for holes in same_ordinate.values():
                if len(holes) > 1:
                    ends = sorted(holes, key=lambda h: h["center"][1 - axis])
                    alignments.append([ends[0], ends[-1]])
        view["centerlines"] = alignments

    baseline = baseline_dim_positions(plan) if part.holes else {}
    radial = radial_dim_positions(plan, part.bbox, baseline)
    origins = {(d.view, d.axis): d.ref for d in plan.dims if d.kind == "ordinate" and d.value == 0}
    used_origins = set()
    dimensions = []
    for dim in plan.dims:
        view_axes = VIEW_AXES.get(dim.view, ()) if dim.view in views else ()
        ex = dim.extra or {}
        if dim.kind == "linear" and dim.ref.startswith("overall_") and dim.axis in view_axes:
            dimensions.append({"ref": dim.ref, "view": dim.view, "value": dim.value,
                               "extent_axis": view_axes.index(dim.axis), "position": ex["sheet_pos"]})
        elif dim.kind == "radius" and dim.ref == "corner_radius" and dim.ref in radial:
            dimensions.append({"ref": dim.ref, "view": dim.view, "value": dim.value,
                               "arc_target": relative(dim.at, view_axes), "position": radial[dim.ref]})
        elif dim.kind == "callout" and dim.ref in hole_groups and dim.ref in radial:
            target = relative(dim.at, view_axes)
            hole = next((h for h in hole_groups[dim.ref] if math.dist(h["center"], target) < 1e-6), None)
            if hole is None:
                raise CadError(CAPABILITY_UNSUPPORTED, f"FreeCAD TechDraw cannot place the callout for {dim.ref}")
            prefix = f"{len(hole_groups[dim.ref])}×" if len(hole_groups[dim.ref]) > 1 else ""
            dimensions.append({"ref": dim.ref, "view": dim.view, "value": hole["diameter"], "diameter": hole,
                               "position": radial[dim.ref], "format": f"{prefix}⌀%.6w 通"})
        elif dim.kind == "ordinate" and dim.value == 0 and part.holes:
            # The origin is represented by the common start vertex of the positive offsets.
            continue
        elif dim.kind == "ordinate" and dim.ref in baseline:
            axis = view_axes.index(dim.axis)
            root = origins[(dim.view, dim.axis)]
            used_origins.add(root)
            dimensions.append({"ref": dim.ref, "view": dim.view, "value": dim.value, "axis": axis,
                               "baseline_ref": root, "center": relative(dim.at, view_axes),
                               "position": baseline[dim.ref]})
        elif dim.kind == "ordinate" and part.holes:
            raise CadError(CAPABILITY_UNSUPPORTED, f"FreeCAD TechDraw has no room for {dim.ref}",
                           hint="指定更大图幅或调整视图")
        elif dim.kind == "linear" and ex.get("pitch") and dim.axis in view_axes:
            axis = view_axes.index(dim.axis)
            group = hole_groups[dim.ref.removesuffix(".pitch")]
            group = sorted(group, key=lambda h: h["center"][axis])
            dimensions.append({"ref": dim.ref, "view": dim.view, "value": dim.value, "axis": axis,
                               "pitch": group, "position": ex["sheet_pos"],
                               "format": f"{len(group) - 1}×%.6w"})
        else:
            raise CadError(CAPABILITY_UNSUPPORTED, f"FreeCAD TechDraw cannot place {dim.kind} ({dim.ref})",
                           hint="检查标注类型、视图及图幅")
    if {d["ref"] for d in dimensions if "extent_axis" in d} != {"overall_x", "overall_y", "overall_z"}:
        raise CadError(CAPABILITY_UNSUPPORTED, "FreeCAD TechDraw needs views and dimensions for all three plate extents")
    if set(origins.values()) != used_origins:
        raise CadError(CAPABILITY_UNSUPPORTED, "FreeCAD TechDraw requires complete baseline dimensions")

    return _page(plan, views, dimensions)
