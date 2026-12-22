"""Resolve instance-level hole moves without replacing the base pattern."""
from __future__ import annotations

import math
import re
from dataclasses import replace
from itertools import combinations
from typing import Any

from pydantic import Field, FiniteFloat, model_validator

from ..errors import CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, NATIVE_ERROR, SPEC_INVALID, CadError
from ..expr import names_in
from .common import Strict
from .part import ExtrudeBase, PartSpec, parameterized_coordinate_references
from .resolve import ResolvedPart, resolve_part


class HoleMove(Strict):
    group: str = Field(description="孔特征名称")
    index: int = Field(ge=1, description="孔组内的规格顺序，从 1 开始")
    x: FiniteFloat | None = Field(None, description="零件坐标系中的绝对 X，单位 mm")
    y: FiniteFloat | None = Field(None, description="零件坐标系中的绝对 Y，单位 mm")

    @model_validator(mode="after")
    def _has_coordinate(self):
        if self.x is None and self.y is None:
            raise ValueError("specify at least one coordinate")
        return self


def plate_holes(part: ResolvedPart) -> dict[tuple[str, int], tuple[tuple[float, float], float]]:
    return {(h.name, i.index + 1): (i.uv, h.drill) for h in part.holes for i in h.instances}


def _is_plain_plate(spec: PartSpec, part: ResolvedPart) -> bool:
    return (part.base_type == "extrude" and part.profile.shape == "rect" and not part.profile.data["corner_radius"]
            and not (spec.casting or spec.gear) and all(f.feature == "hole" for f in spec.features)
            and not any(ref.hole for ref in spec.references) and bool(part.holes)
            and all(h.plain_through_hole and h.face in {"top", "bottom"} and not h.slot and h.at is None
                    for h in part.holes))


def independent_thickness_parameter(spec: PartSpec, part: ResolvedPart) -> str | None:
    """A single named driver can change depth without moving separately authored geometry."""
    if not isinstance(spec.base, ExtrudeBase) or spec.gear or spec.casting or part.bosses:
        return None
    managed = parameterized_coordinate_references(spec)
    if any(ref.origin[2] != 0 and name not in managed and not (name == "MP_Top" and ref.auto)
           for name, ref in part.references.items()):
        return None
    value = spec.base.thickness
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name := value.strip()):
        return None
    if type(spec.parameters.get(name)) not in (int, float) or sum(k.upper() == name.upper() for k in spec.parameters) != 1:
        return None
    affected = {name}
    dependencies = {key: names_in(expr) for key, expr in spec.parameters.items() if isinstance(expr, str)}
    while dependent := {key for key, used in dependencies.items() if used & affected} - affected:
        affected.update(dependent)
    pattern = re.compile(r"\b(?:" + "|".join(re.escape(key) for key in sorted(affected)) + r")\b")
    other_references = [ref for ref in spec.references if ref.name not in managed]
    if any(pattern.search(item.model_dump_json()) for item in (spec.base.profile, *spec.features, *other_references)):
        return None
    return name


def plate_thickness_parameter(spec: PartSpec, part: ResolvedPart, updates) -> str:
    parameter = independent_thickness_parameter(spec, part)
    if (not _is_plain_plate(spec, part) or parameter is None or set(updates) != {parameter}
            or type(updates[parameter]) not in (int, float) or not math.isfinite(updates[parameter]) or updates[parameter] <= 0):
        raise CadError(CAPABILITY_UNSUPPORTED, "native thickness revision requires one independent numeric thickness parameter "
                       "on a rectangular plate with ordinary through holes")
    return parameter


def retain_plate_datum_views(before, after):
    """Keep face datum placements on unchanged plan projections during a thickness-only edit."""
    previous = {dim.ref: dim for dim in before.dims if dim.kind == "datum" and dim.view in {"top", "bottom"}}
    old_views = {view.type: view for view in before.views}
    new_views = {view.type: view for view in after.views}
    for index, dim in enumerate(after.dims):
        if (dim.kind != "datum" or (old := previous.get(dim.ref)) is None or dim.view == old.view
                or (dim.text, dim.value) != (old.text, old.value) or old.view not in new_views):
            continue
        old_view, new_view = old_views[old.view], new_views[old.view]
        if ((old_view.scale, old_view.size_mm) != (new_view.scale, new_view.size_mm)
                or not old.extra or not {"sheet_at", "sheet_pos"} <= old.extra.keys()):
            continue
        shift = [new - prior for new, prior in zip(new_view.origin_on_sheet, old_view.origin_on_sheet, strict=True)]
        positions = {key: tuple(round(coord + offset, 2) for coord, offset in zip(old.extra[key], shift, strict=True))
                     for key in ("sheet_at", "sheet_pos")}
        after.dims[index] = replace(old, extra={**old.extra, **positions})


def plan_thickness_dimensions(before, after, native: list[dict[str, Any]], roles: dict[str, str], *,
                              assembly_extents: bool = False) -> dict[tuple, float]:
    """Identify the original associative dimensions whose planned values must change."""
    def layout(plan):
        return plan.sheet, plan.projection, [(view.type, view.label, view.scale) for view in plan.views]

    def dims(plan):
        return {(dim.view, dim.ref, dim.kind, dim.axis): (dim.value, dim.text) for dim in plan.dims}

    old, new = dims(before), dims(after)
    def section_requirements(plan):
        return {key: value for key, value in plan.asm_section.items() if key not in ("cut_points", "cut_line")}

    assembly_section_changed = (section_requirements(before) != section_requirements(after) if assembly_extents
                                else bool(before.asm_section or after.asm_section))
    if (layout(before) != layout(after) or len(old) != len(before.dims) or len(new) != len(after.dims)
            or old.keys() != new.keys() or before.notes != after.notes
            or before.sections or after.sections or assembly_section_changed
            or before.hole_table != after.hole_table):
        raise CadError(CAPABILITY_UNSUPPORTED, "the thickness change requires a new drawing layout or annotations")
    targets = {}
    for key, (value, text) in old.items():
        next_value, next_text = new[key]
        if (value, text) == (next_value, next_text):
            continue
        ref, kind, axis = key[1:]
        overall = (kind == "linear" and axis and axis[-1] in ("x", "y", "z")
                   and ref == f"overall_{axis[-1]}") if assembly_extents else key[1:] == ("overall_z", "linear", "z")
        if not overall or value is None or next_value is None:
            raise CadError(CAPABILITY_UNSUPPORTED, f"native thickness revision would change drawing requirement {key[1]}")
        if (name := roles.get(key[0])) is None:
            raise CadError(CAPABILITY_UNSUPPORTED, f"could not identify the original {key[0]} dimension view")
        matches = [row for row in native if row["view"].casefold() == name.casefold()
                   and row["kind"] == "linear" and row.get("associative") is True
                   and row.get("nominal") is True and math.isclose(row["value_mm"], value, rel_tol=0, abs_tol=0.02)]
        if len(matches) != 1:
            extent = "extent" if assembly_extents else "vertical extent"
            raise CadError(CAPABILITY_UNSUPPORTED, f"expected one identifiable original {value:g} mm {extent} dimension in {name}")
        targets[native_dimension_key(matches[0])] = next_value
    return targets


def _layout_boxes(layout, plan, code):
    width, height = layout["size_mm"]
    views, roles = layout["views"], layout["roles"]
    if not all(math.isfinite(value) and value > 0 for value in (width, height)):
        raise CadError(code, f"{plan.name} returned invalid native sheet dimensions")
    if not roles or not set(roles.values()) <= views.keys() or len(set(roles.values())) != len(roles):
        raise CadError(code, f"{plan.name} returned missing or ambiguous native projection identities")
    boxes = {}
    for name, row in views.items():
        x0, y0, x1, y1 = row["outline_mm"]
        scale = row["scale"]
        if (not all(math.isfinite(value) for value in (x0, y0, x1, y1, scale))
                or x1 <= x0 or y1 <= y0 or scale <= 0):
            raise CadError(code, f"{plan.name} returned an invalid native outline for {name}")
        boxes[name] = x0, y0, x1, y1
    return boxes


def _check_outline_growth(before, after, size, hole_table, name, code):
    """Reject new or increasing interference while tolerating existing CAD outline margins."""
    tolerance = 0.05  # sheet mm
    width, height = size

    def outside(box):
        return -box[0], -box[1], box[2] - width, box[3] - height

    def overlap(a, b):
        return min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1])

    def check_pair(label, original, revised):
        if min(revised) > tolerance and (min(original) <= tolerance or
                                         any(b > a + tolerance for a, b in zip(original, revised, strict=True))):
            raise CadError(code, f"{name} thickness revision causes or increases overlap between {label}")

    for view, box in after.items():
        if any(b > max(0, a) + tolerance for a, b in zip(outside(before[view]), outside(box), strict=True)):
            raise CadError(code, f"{name} thickness revision extends {view} outside the native sheet")
        if hole_table is not None:
            check_pair(f"{view} and the hole table", overlap(before[view], hole_table), overlap(box, hole_table))
    for a, b in combinations(after, 2):
        check_pair(f"{a} and {b}", overlap(before[a], before[b]), overlap(after[a], after[b]))


def plan_thickness_layout(before, after, report):
    layout = report["plate_layout"]
    code = CAPABILITY_UNSUPPORTED
    boxes = _layout_boxes(layout, before, code)
    planned = boxes.copy()
    originals = {view.type: view for view in before.views}
    for view in after.views:
        # Restoring a release may replan an optional view. Only outline actual native views here.
        if (native := layout["roles"].get(view.type)) is None:
            continue
        old = originals.get(view.type)
        if old is None or old.scale <= 0 or old.scale != view.scale:
            raise CadError(code, f"{after.name} thickness revision requires a new drawing layout")
        # The planned isometric paper size already accounts for its half-scale convention.
        planned_scale = old.scale * (0.5 if view.type == "iso" else 1)
        scale_ratio = layout["views"][native]["scale"] / planned_scale
        dx, dy = (max(0, b - a) * scale_ratio / 2 for a, b in zip(old.size_mm, view.size_mm, strict=True))
        x0, y0, x1, y1 = boxes[native]
        planned[native] = x0 - dx, y0 - dy, x1 + dx, y1 + dy
    _check_outline_growth(boxes, planned, layout["size_mm"], report.get("hole_table_box"), after.name, code)


def verify_thickness_layout(plan, original, saved):
    before, after = original["plate_layout"], saved["plate_layout"]
    code = CHECKS_NOT_PASSED
    boxes = _layout_boxes(before, plan, code)
    revised = _layout_boxes(after, plan, code)
    if (boxes.keys() != revised.keys() or before["roles"] != after["roles"]
            or math.dist(before["size_mm"], after["size_mm"]) > 0.02):
        raise CadError(code, f"{plan.name} changed the original native sheet or view identities")
    _check_outline_growth(boxes, revised, after["size_mm"], saved.get("hole_table_box"), plan.name, code)


def native_dimension_key(row):
    return row["view"], row["name"], row.get("id")


def verify_resized_dimensions(original, saved, targets):
    before = {native_dimension_key(row): row for row in original}
    after = {native_dimension_key(row): row for row in saved}
    if len(before) != len(original) or len(after) != len(saved) or before.keys() != after.keys():
        raise CadError(CHECKS_NOT_PASSED, "native drawing dimensions changed identity")
    for key, row in before.items():
        final = after[key]
        expected = targets.get(key, row["value_mm"])
        if (not math.isclose(final["value_mm"], expected, rel_tol=0, abs_tol=0.02)
                or {k: v for k, v in final.items() if k != "value_mm"} != {k: v for k, v in row.items() if k != "value_mm"}):
            raise CadError(CHECKS_NOT_PASSED, f"native dimension {key[1]} did not retain its association and expected value")
    return [{"before": before[key], "after": after[key], "expected_mm": expected} for key, expected in targets.items()]


def move_plate_holes(spec: PartSpec, part: ResolvedPart, moves: list[HoleMove]):
    if not _is_plain_plate(spec, part):
        raise CadError(CAPABILITY_UNSUPPORTED, "hole moves require a rectangular plate with ordinary through holes and independent references")

    if not moves:
        raise CadError(SPEC_INVALID, "specify at least one hole move")
    original = plate_holes(part)
    data = spec.model_dump()
    groups = {feature["name"]: feature["position_overrides"] for feature in data["features"]}
    seen = set()
    changes = []
    for move in moves:
        key = move.group, move.index
        if key in seen or key not in original:
            reason = "duplicate" if key in seen else "unknown"
            raise CadError(SPEC_INVALID, f"{reason} plate hole {move.group}[{move.index}]")
        seen.add(key)
        axes = dict(zip("xy", (move.x, move.y)))
        before, _ = original[key]
        changed = {axis: value for axis, old in zip("xy", before) if (value := axes[axis]) is not None and value != old}
        if changed:
            overrides = groups[move.group]
            previous = overrides.get(move.index, (None, None))
            overrides[move.index] = tuple(changed.get(axis, old) for axis, old in zip("xy", previous))
            changes.append({"group": move.group, "index": move.index, "old": dict(zip("xy", before)), "updates": changed})

    if not changes:
        return spec, part, changes
    updated = PartSpec.model_validate(data)
    return updated, resolve_part(updated), changes


def plate_bounds(part: ResolvedPart) -> tuple[float, ...]:
    box = part.bbox
    return box.xmin, box.xmax, box.ymin, box.ymax, box.zmin, box.zmax


def verify_native_plate(report: dict[str, Any], part: ResolvedPart) -> dict[tuple[str, int], dict[str, str]]:
    def near(actual, expected):
        return len(actual) == len(expected) and all(math.isclose(a, b, abs_tol=0.002, rel_tol=0)
                                                     for a, b in zip(actual, expected))

    if report.get("source") != "cad" or report.get("kind") != "part":
        raise CadError(CAPABILITY_UNSUPPORTED, "target did not return native plate measurements")
    bounds = plate_bounds(part)
    if (not near(report.get("bbox_bounds_mm", ()), bounds)
            or not math.isclose(report.get("volume_mm3", math.inf), part.volume_mm3, rel_tol=5e-6, abs_tol=0.03)):
        raise CadError(NATIVE_ERROR, "native plate bounds or volume differ from the registered specification")

    expected = plate_holes(part)
    bindings = {}
    used_controls = set()
    for hole in report.get("through_holes", report.get("holes", ())):
        names = hole.get("coordinate_controls", {})
        index = hole.get("position_index")
        if type(index) is not int or set(names) != {"x", "y"}:
            raise CadError(CAPABILITY_UNSUPPORTED, "native plate lacks verified signed X/Y controls for each hole")
        key = hole["name"], index
        if key not in expected or key in bindings or used_controls.intersection(names.values()) or names["x"] == names["y"]:
            raise CadError(NATIVE_ERROR, "native hole identifiers or controls are ambiguous")
        center, diameter = expected[key]
        if (not near(hole["center_mm"], center) or not near(hole["depth_bounds_mm"], bounds[-2:])
                or not near([hole["diameter_mm"]], [diameter])):
            raise CadError(NATIVE_ERROR, f"native hole {key[0]}[{index}] differs from the registered specification")
        used_controls.update(names.values())
        bindings[key] = names
    if bindings.keys() != expected.keys():
        raise CadError(CAPABILITY_UNSUPPORTED, "target did not report native signed coordinates for all plate holes")
    return bindings
