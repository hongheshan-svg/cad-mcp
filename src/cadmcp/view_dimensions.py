"""Bind native dimensions and their witnesses to a per-view print plan."""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .pdf_delivery import inspect_native_drawing_pdf, inspect_title_block_print, inspect_view_dimension_print

_Name = Annotated[str, Field(min_length=1, pattern=r"\S")]
_Number = Annotated[float, Field(strict=True, allow_inf_nan=False, ge=0)]
_Coord = Annotated[float, Field(strict=True, allow_inf_nan=False)]
_Point = tuple[_Coord, _Coord, _Coord]
_Edge = tuple[_Point, _Point]
_EPS = 1e-6


def _same_edge(a, b):
    return len(a) == len(b) == 2 and any(
        math.dist(a[0], x) <= _EPS and math.dist(a[1], y) <= _EPS for x, y in (b, b[::-1]))


class OrdinateReference(BaseModel):
    """Projected locations along one dimension axis in paper coordinates."""

    model_config = ConfigDict(extra="forbid")
    axis: Literal["x", "y"]
    datum_mm: _Number = Field(description="沿所选轴的图纸零点坐标 mm")
    witness_mm: _Number = Field(description="沿所选轴的图纸测量点坐标 mm，非文字位置")


class LinearPrintTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value_mm: _Number
    ordinate: OrdinateReference | None = None
    chamfer_edges_mm: list[_Edge] | None = Field(default=None, min_length=1, max_length=64,
        description="45°等边倒角每处斜边的两个端点，零件坐标 mm。须列全标注数量，斜边跨两个主轴")
    chamfer_span_mm: _Coord | None = Field(default=None, description="可选，沿斜边端点不变的坐标轴给出倒角面有符号延伸量 mm")
    region_mm: list[_Number] = Field(min_length=4, max_length=4, description="图纸左下角起算，尺寸文字位置 [左,下,右,上] mm")

    @model_validator(mode="after")
    def ordered(self):
        l, b, r, t = self.region_mm
        if l >= r or b >= t:
            raise ValueError("expected positive print region width and height")
        if self.chamfer_span_mm is not None and (not self.chamfer_edges_mm or abs(self.chamfer_span_mm) <= 2*_EPS):
            raise ValueError("chamfer span requires edges and a nonzero offset")
        if self.chamfer_edges_mm:
            if self.ordinate or self.value_mm <= 2*_EPS:
                raise ValueError("expected a positive chamfer leg without ordinate references")
            for a, b in self.chamfer_edges_mm:
                legs = sorted(abs(x-y) for x, y in zip(a, b, strict=True))
                if legs[0] > _EPS or any(abs(v-self.value_mm) > _EPS for v in legs[1:]):
                    raise ValueError("expected a 45 degree edge with two matching legs")
        return self


class DimensionView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sheet: _Name
    view: _Name
    model: _Name = Field(description="工作区中视图引用的模型文件路径")
    configuration: _Name
    scope: Literal["all", "ordinates", "chamfers"] = Field(default="all", description="默认全部尺寸，专项可只核对全部坐标尺寸或全部倒角尺寸")
    dimensions: list[LinearPrintTarget] = Field(min_length=1, description="指定范围内全部简单公制线性、坐标或 C 倒角尺寸")

    @model_validator(mode="after")
    def ordinate_groups(self):
        if self.scope == "ordinates" and any(d.ordinate is None for d in self.dimensions):
            raise ValueError("ordinate scope requires an ordinate reference for every dimension")
        if self.scope == "chamfers" and any(not d.chamfer_edges_mm for d in self.dimensions):
            raise ValueError("chamfer scope requires edges for every dimension")
        edges = [e for d in self.dimensions for e in d.chamfer_edges_mm or ()]
        if len(edges) > 256 or any(_same_edge(e, f) for i, e in enumerate(edges) for f in edges[:i]):
            raise ValueError("duplicate or excessive chamfer edges in view")
        for axis in ("x", "y"):
            group = [d for d in self.dimensions if d.ordinate and d.ordinate.axis == axis]
            if not group:
                continue
            zeros = [d for d in group if d.value_mm == 0]
            if len(group) < 2 or len(zeros) != 1:
                raise ValueError(f"axis {axis} requires one zero and at least one ordinate")
            datum = zeros[0].ordinate.datum_mm
            for dim in group:
                ref = dim.ordinate
                if ref.datum_mm != datum or (dim.value_mm == 0) != (ref.witness_mm == datum):
                    raise ValueError(f"inconsistent datum on axis {axis}")
        return self


class PrintTitleCell(BaseModel):
    model_config = ConfigDict(extra="forbid")
    page: int = Field(strict=True, ge=1)
    property: _Name
    text: _Name
    bounds_mm: list[_Number] = Field(min_length=4, max_length=4, description="图框格线 [左,下,右,上] mm")

    @model_validator(mode="after")
    def ordered(self):
        l, b, r, t = self.bounds_mm
        if l >= r or b >= t:
            raise ValueError("expected positive cell width and height")
        return self


class ViewDimensionCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    views: list[DimensionView] = Field(min_length=1)
    title_cells: list[PrintTitleCell] = Field(default_factory=list, description="另行核对标题栏的格线、文字与跨格情况")

    @model_validator(mode="after")
    def unique(self):
        if len({(v.sheet, v.view) for v in self.views}) != len(self.views):
            raise ValueError("duplicate sheet/view")
        if len({(c.page, *c.bounds_mm) for c in self.title_cells}) != len(self.title_cells):
            raise ValueError("duplicate title cell")
        return self


def _contains(region, x, y):
    l, b, r, t = region
    return l <= x <= r and b <= y <= t


def _check_ordinate(label, dim, target):
    ref = target.ordinate
    scale = dim.get("scale")
    points = dim.get("references_mm") or []
    if (dim.get("axis") != ref.axis or dim.get("dangling") is not False or len(points) < 2
            or not isinstance(scale, (int, float)) or not math.isfinite(scale) or scale <= 0):
        raise ValueError(f"{label}: invalid ordinate axis, attachment, scale or reference points for {dim['name']}")
    axis = 0 if ref.axis == "x" else 1
    # Paper coordinates are signed relative to the datum. A reversed ordinate
    # can have the same absolute numeric label on the other side of the part.
    projected = abs(ref.witness_mm - ref.datum_mm)
    if not math.isclose(projected, target.value_mm * scale, rel_tol=0, abs_tol=.002):
        raise ValueError(f"{label}: ordinate span differs from view scale for {dim['name']}")
    if any(len(p) != 2 or not math.isclose(p[axis], ref.witness_mm, rel_tol=0, abs_tol=.002) for p in points[:2]):
        raise ValueError(f"{label}: ordinate witness differs from projected position for {dim['name']}")


def _adjacent(lines, point, opposite):
    """Find the two possible axis directions away from the cut, at this endpoint."""
    for line in lines:
        for start, end in (line, line[::-1]):
            if math.dist(start, point) > _EPS:
                continue
            axes = [i for i in range(3) if abs(end[i]-start[i]) > _EPS]
            if len(axes) == 1:
                i, = axes
                delta = start[i]-opposite[i]
                if abs(delta) > _EPS and (end[i]-start[i])*delta > 0:
                    yield i, line


def _matches_span(face, edge, span):
    a, b = edge
    axis, = [i for i in range(3) if abs(a[i]-b[i]) <= _EPS]
    c, d = list(a), list(b)
    c[axis] += span
    d[axis] += span
    area = math.dist(a, b)*abs(span)
    lines = face.get("lines") or []
    return (face.get("kind") == "plane" and not face.get("arcs") and len(lines) == 4
            and math.isclose(face["area_mm2"], area, abs_tol=_EPS, rel_tol=1e-8)
            and all(sum(_same_edge(side, line) for line in lines) == 1
                    for side in (edge, (c, d), (a, c), (b, d))))


def _check_chamfer(label, native, dim, target, claimed):
    text = dim["print_nominal"]["text"]
    match = re.fullmatch(r"((?:([1-9][0-9]{0,2})[-×])?)C([0-9]+(?:[.,][0-9]+)?)", text)
    expected = target.chamfer_edges_mm
    if (not match or dim.get("prefix") != match[1] or int(match[2] or 1) != len(expected)
            or dim.get("dangling") is not False or not math.isclose(dim["angle_deg"], 45, abs_tol=_EPS, rel_tol=0)
            or any(not math.isclose(v, target.value_mm, abs_tol=_EPS, rel_tol=0)
                   for v in (dim["value_mm"], float(match[3].replace(",", "."))))):
        raise ValueError(f"{label}: chamfer angle, size, prefix, count or association mismatch")
    attached = dim.get("attachments_mm") or []
    refs = dim.get("model_reference_mm") or []
    witnessed = []
    for index, sides in enumerate(_chamfer_profile(label, native, expected, target.chamfer_span_mm, claimed)):
        edge = expected[index]
        if _same_edge(edge, refs) and len(attached) == 2 and any(
                _same_edge(edge, first) and any(_same_edge(second, side) for _, side in sides)
                for first, second in (attached, attached[::-1])):
            witnessed.append(index)
    if len(witnessed) != 1:
        raise ValueError(f"{label}: expected one chamfer attachment with its adjacent edge")
    return witnessed[0]


def _chamfer_profile(label, native, expected, span, claimed):
    lines = native.get("profile_lines_mm") or []
    sides = []
    for index, edge in enumerate(expected):
        hits = [i for i, line in enumerate(lines) if _same_edge(edge, line)]
        if len(hits) != 1 or hits[0] in claimed:
            raise ValueError(f"{label}: missing, ambiguous or reused visible chamfer edge {index+1}")
        claimed.add(hits[0])
        if span is not None:
            faces = [f for f in native.get("chamfer_faces", []) if f["line_index"] == hits[0]]
            if sum(_matches_span(f, edge, span) for f in faces) != 1:
                raise ValueError(f"{label}: missing or ambiguous chamfer face span at edge {index+1}")
        a, b = lines[hits[0]]
        left, right = list(_adjacent(lines, a, b)), list(_adjacent(lines, b, a))
        if len(left) != 1 or len(right) != 1 or left[0][0] == right[0][0]:
            raise ValueError(f"{label}: missing or ambiguous chamfer sides at edge {index+1}")
        sides.append(left+right)
    return sides


def corner_note_plan(plan):
    """Only generated leader notes for four full-height outer corners."""
    return [dict(ref=d.ref, role=d.view, text=d.text, anchor_mm=(d.extra.get("label") or {}).get("anchor"), **spec)
            for d in (getattr(plan, "dims", None) or ())
            if (spec := (getattr(d, "extra", None) or {}).get("corner_chamfer"))]


def corner_edges(bounds_mm, thickness_mm, leg_mm):
    x0, x1, y0, y1 = bounds_mm
    z, c = thickness_mm, leg_mm
    return [((x, y+dy, z), (x+dx, y, z)) for x, dx in ((x0, c), (x1, -c)) for y, dy in ((y0, c), (y1, -c))]


def verify_corner_notes(pdf, planned, observed):
    """Check a leader against independent part dimensions and its own printed glyphs."""
    if not planned:
        return []
    if len(planned) != 1 or len(observed) != 1:
        raise ValueError("expected a single unambiguous four-corner chamfer note")
    spec, = planned
    note, = observed
    x0, x1, y0, y1 = spec["bounds_mm"]
    z, c = spec["thickness_mm"], spec["leg_mm"]
    match = re.fullmatch(r"4×C([0-9]+(?:\.[0-9]+)?)", spec["text"])
    nominal = note.get("print_nominal")
    if (not match or abs(float(match[1])-c) > _EPS or not 0 < 2*c < min(x1-x0, y1-y0) or not z > 0
            or note.get("role") != spec["role"] or note.get("text") != spec["text"]
            or not nominal or nominal.get("text") != spec["text"] or nominal.get("page") != 1):
        raise ValueError(f"{spec['ref']}: corner note size, text or view mismatch")
    anchor, midpoint = spec["anchor_mm"], note.get("midpoint_mm")
    if not anchor or not midpoint or not math.dist(midpoint, anchor) <= .02:
        raise ValueError(f"{spec['ref']}: expected corner leader at {anchor} mm, attached edge projects to {midpoint} mm")
    edges = corner_edges(spec["bounds_mm"], z, c)
    _chamfer_profile(spec["ref"], note, edges, -z, set())
    hits = [i for i, edge in enumerate(edges) if _same_edge(edge, note.get("attached_mm") or [])]
    if len(hits) != 1:
        raise ValueError(f"{spec['ref']}: leader is not attached to a planned corner")
    check, = inspect_view_dimension_print(pdf, [note])
    return [dict(check, ref=spec["ref"], attached_index=hits[0], edges_mm=edges, span_mm=-z,
                 count=4, leg_mm=c, angle_deg=45, span_verified=True, leader_attached=True)]


def verify_view_dimensions(pdf: Path, plan: ViewDimensionCheck, models: dict[str, Path], evidence: dict) -> dict:
    sizes = tuple(evidence["sizes_mm"])
    inspection = inspect_native_drawing_pdf(pdf, sizes)
    expected = {(v.sheet, v.view): v for v in plan.views}
    rows, targets, excluded = [], {}, []
    for native in evidence["views"]:
        key = native["sheet"], native["view"]
        view = expected.pop(key, None)
        label = "/".join(key)
        if view is None or native["configuration"] != view.configuration or Path(native["model"]).resolve() != models[view.model]:
            raise ValueError(f"{label}: unexpected view, model or configuration")
        dims = native["dimensions"]
        if view.scope != "all":
            wanted = {"ordinates": "ordinate", "chamfers": "chamfer"}[view.scope]
            for dim in dims:
                if dim.get("kind") == wanted:
                    continue
                if dim.get("kind") not in {"linear", "ordinate", "diameter", "angular", "radial", "arc_length", "chamfer"}:
                    raise ValueError(f"{label}: unclassified display dimension")
                excluded.append({"sheet": key[0], "view": key[1], "name": dim["name"], "kind": dim["kind"]})
            dims = [dim for dim in dims if dim["kind"] == wanted]
        if len(dims) != len(view.dimensions):
            raise ValueError(f"{label}: expected {len(view.dimensions)} dimensions, found {len(dims)}")
        used, claimed = set(), set()
        for dim in dims:
            name = dim["name"]
            ident = (*key, name)
            nominal = dim.get("print_nominal")
            if (not name or ident in targets or dim.get("kind") not in {"linear", "ordinate", "chamfer"} or not dim.get("associative")
                    or not dim["nominal"] or not nominal or nominal["page"] != native["page"]):
                raise ValueError(f"{label}: unsupported, overridden, duplicate or detached dimension {name}")
            matches = [i for i, d in enumerate(view.dimensions) if _contains(d.region_mm, *nominal["anchor_mm"])]
            if len(matches) != 1 or matches[0] in used:
                raise ValueError(f"{label}: ambiguous or misplaced dimension {name}")
            used.add(matches[0])
            target = view.dimensions[matches[0]]
            if ((target.ordinate is not None) != (dim["kind"] == "ordinate")
                    or bool(target.chamfer_edges_mm) != (dim["kind"] == "chamfer")):
                raise ValueError(f"{label}: unexpected dimension type for {name}")
            if target.ordinate:
                _check_ordinate(label, dim, target)
            if target.chamfer_edges_mm:
                index = _check_chamfer(label, native, dim, target, claimed)
                dim = dict(dim, attached_index=index)
            else:
                for value in (dim["value_mm"], float(nominal["text"].replace(",", ".").replace("−", "-"))):
                    if not math.isclose(value, target.value_mm, abs_tol=1e-6, rel_tol=0):
                        raise ValueError(f"{label}: {name} expected {target.value_mm:.12g} mm, found {value:.12g} mm")
            targets[ident] = (view, target, dim)
            rows.append({"sheet": key[0], "view": key[1], "name": name, "print_nominal": nominal})
    if expected:
        raise ValueError(f"missing drawing views: {list(expected)}")
    checks = inspect_view_dimension_print(pdf, rows)
    for check in checks:
        view, target, dim = targets[(check["sheet"], check["view"], check["name"])]
        box = check["bounds_mm"]
        if not (_contains(target.region_mm, *box[:2]) and _contains(target.region_mm, *box[2:])):
            raise ValueError(f"{view.view}: printed dimension {check['name']} outside planned region")
        check.update(model=view.model, configuration=view.configuration, **target.model_dump(exclude_none=True))
        if target.ordinate:
            check.update(scope=view.scope, scale=dim["scale"], references_mm=dim["references_mm"])
        if target.chamfer_edges_mm:
            check.update(scope=view.scope, angle_deg=dim["angle_deg"], attached_index=dim["attached_index"],
                         visible_count=len(target.chamfer_edges_mm), span_verified=target.chamfer_span_mm is not None)
    if any(view.scope != "all" for view in plan.views):
        inspection["excluded_dimensions"] = excluded
    if plan.title_cells:
        cells = inspect_title_block_print(pdf, [cell.model_dump() for cell in plan.title_cells])
        for cell in cells:
            if cell["status"] != "verified":
                cause = cell.get("reason", cell["status"])
                raise ValueError(f"page {cell['page']} title cell {cell['property']}: {cause}")
        inspection["title_cell_checks"] = cells
    return {**inspection, "view_dimension_checks": checks}
