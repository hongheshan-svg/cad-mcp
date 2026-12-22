"""CATIA V5 generative drawing views and native review sheet metadata."""
from __future__ import annotations

import math
from itertools import product
from pathlib import Path

from ...detailing import VIEW_AXES, notes_origin
from ...errors import CAPABILITY_UNSUPPORTED, NATIVE_ERROR, CadError
from .balloons import BALLOON_NAME, author_balloons, read_balloons
from .bom import author_table, read_table
from .datum import ORIGIN_NAME, author_origin, read_origin
from .dimensioning import compile_hole_positions, generate_dimensions, read_hole_manifest, read_managed_dimensions, verify_manifest
from .revision import REVIEW_NOTICE, read_revision


# CAA V5 Drafting and InfInterfaces type libraries use zero-based enumeration values.
PAPER = {"A0": 2, "A1": 3, "A2": 4, "A3": 5, "A4": 6}
PAPER_NAME = {value: name for name, value in PAPER.items()}
PROJECTION = {"first_angle": 0, "third_angle": 1}
PROJECTIONS_FROM_FRONT = {"right": 0, "left": 1, "top": 2, "bottom": 3, "back": 4}
VIEW_TYPE = {"front": 1, "left": 2, "right": 3, "top": 4, "bottom": 5, "back": 6, "iso": 8}
BACKGROUND = 0
VIEW_PREFIX = "CADMCP_"
SOURCE_FILENAME_PARAM = "CADMCP_SourceFile"
VISIBLE_EDGES_ONLY = 1
FIXED_AXES = 1
UNUPDATABLE_DIMENSION = 1
ISO_AXES = ((1 / math.sqrt(2), 1 / math.sqrt(2), 0.),
            (-1 / math.sqrt(6), 1 / math.sqrt(6), 2 / math.sqrt(6)))


def _items(collection):
    return (collection.Item(i) for i in range(1, collection.Count + 1))


def _axes(kind):
    if kind == "iso":
        return ISO_AXES
    directions = []
    for axis in VIEW_AXES[kind]:
        sign = -1. if axis.startswith("-") else 1.
        directions.append(tuple(sign if c == axis[-1] else 0. for c in "xyz"))
    return tuple(directions)


def _projected_bounds(kind, bounds):
    corners = list(product(bounds[0:2], bounds[2:4], bounds[4:6]))
    ranges = []
    for axis in _axes(kind):
        coords = [math.fsum(p * d for p, d in zip(point, axis)) for point in corners]
        ranges.append((min(coords), max(coords)))
    return ranges


def _axis_origin(view, bounds):
    centers = ((lo + hi) / 2 for lo, hi in _projected_bounds(view.type, bounds))
    return tuple(paper - model * view.scale for paper, model in zip(view.origin_on_sheet, centers))


def verify_part_layout(report, bounds):
    width, height = report["size_mm"]
    tolerance = .2
    for name, view in report["views"].items():
        (xmin, xmax), (ymin, ymax) = _projected_bounds(name, bounds)
        x, y = view["axis_on_sheet_mm"]
        scale = view["scale"]
        left, bottom, right, top = x + xmin * scale, y + ymin * scale, x + xmax * scale, y + ymax * scale
        if (not math.isfinite(scale) or scale <= 0 or not all(math.isfinite(n) for n in (left, bottom, right, top))
                or min(left, bottom) < -tolerance or right > width + tolerance or top > height + tolerance):
            raise CadError(NATIVE_ERROR, f"CATIA plate outline in {name} no longer fits the drawing sheet")


def validate_plan(plan):
    views = [view.type for view in plan.views]
    if (plan.model_kind not in {"part", "assembly"} or not views or any(name not in VIEW_TYPE for name in views)
            or len(views) != len(set(views)) or (any(v in PROJECTIONS_FROM_FRONT for v in views) and "front" not in views)
            or plan.sections or plan.asm_section or any(v.full_section or v.local_sections or v.breaks or v.detail for v in plan.views)):
        raise CadError(CAPABILITY_UNSUPPORTED, "CATIA V5 review drawings require standard views and a front parent for projections")


def _texts(plan):
    title = plan.title_block
    width, height = plan.sheet_size
    rows = [title["name"], f"图号 {title['part_no']}    比例 {title['scale']}    {title['projection']}",
            title["sheet"] if plan.model_kind == "assembly" else f"材料 {title['material']}    {title['sheet']}",
            f"设计 {title['designer']}    校对 {title['checker']}    审核 {title['approver']}    {title['date']}"]
    notes = list(plan.notes)
    if title.get("surface_finish"):
        notes.insert(0, f"其余表面 {title['surface_finish']}")
    x, y = notes_origin(plan)
    return [(REVIEW_NOTICE, 12., height - 11.),
            *((text, width - 175, 48 - 5 * i) for i, text in enumerate(rows)),
            *((text, x, y + 5 * (len(notes) - 1 - i)) for i, text in enumerate(notes))]


def _add_view(sheet, model, item, bounds, front):
    name = VIEW_PREFIX + item.type
    view = sheet.Views.Add(name)
    behavior = view.GenerativeBehavior
    behavior.Document = model
    if item.type in PROJECTIONS_FROM_FRONT:
        behavior.DefineProjectionView(front.GenerativeBehavior, PROJECTIONS_FROM_FRONT[item.type])
        view.ReferenceView = front
        view.UnAlignedWithReferenceView()
    else:
        horizontal, vertical = _axes(item.type)
        if item.type == "front":
            behavior.DefineFrontView(*horizontal, *vertical)
        else:
            behavior.DefineIsometricView(*horizontal, *vertical)
    behavior.HiddenLineMode = VISIBLE_EDGES_ONLY if item.type == "iso" else 0
    view.Scale2 = item.scale
    behavior.Update()
    view.Name = name
    view.xAxisData, view.yAxisData = _axis_origin(item, bounds)
    view.FrameVisualization = False
    return view


def author_sheet(read_array, drawing, model, plan, bounds, *, table, dimensions, hole_dims, hole_features, assembly):
    drawing.Parameters.CreateString(SOURCE_FILENAME_PARAM, Path(model.FullName).name)
    sheet = drawing.Sheets.Item(1)
    sheet.PaperSize = PAPER[plan.sheet]
    sheet.Orientation = int(plan.sheet_size[0] > plan.sheet_size[1])
    sheet.ProjectionMethod = PROJECTION[plan.projection]
    sheet.GenViewsPosMode = FIXED_AXES
    sheet.Scale2 = plan.scale
    front = None
    # A projection refers to the parent behavior even when the plan lists that parent later.
    orthographic = sorted((view for view in plan.views if view.type != "iso"), key=lambda v: v.type != "front")
    top = None
    for item in orthographic:
        view = _add_view(sheet, model, item, bounds, front)
        if item.type == "front":
            front = view
        elif item.type == "top":
            top = view
    positions = compile_hole_positions(plan, hole_features)
    with_dimensions = bool(orthographic and (dimensions or hole_dims or positions))
    managed = {}
    if with_dimensions:
        # CATIA chooses a view for each generated dimension. Offer only orthographic views.
        sheet.ForceUpdate()
        managed = generate_dimensions(read_array, drawing, sheet, plan, dimensions, hole_dims, positions, hole_features, VIEW_PREFIX)
    for item in plan.views:
        if item.type == "iso":
            _add_view(sheet, model, item, bounds, front)
    background = next(v for v in _items(sheet.Views) if int(v.ViewType) == BACKGROUND)
    for text, x, y in _texts(plan):
        background.Texts.Add(text, x, y)
    author_table(drawing, background, table)
    if not with_dimensions:
        sheet.ForceUpdate()
    balloons = author_balloons(drawing, sheet.Views.Item(VIEW_PREFIX + plan.views[0].type), background, plan, table,
                               assembly) if assembly is not None and plan.balloons else []
    origin = top is not None and author_origin(drawing, top, plan, bounds, managed)
    return managed, origin, balloons


def read_sheet(adapter, drawing):
    if drawing.Sheets.Count != 1:
        raise CadError(NATIVE_ERROR, "CATIA review drawing must contain one sheet")
    sheet = drawing.Sheets.Item(1)
    views, background, associative, origins, balloons = {}, None, [], [], []
    hole_manifest = read_hole_manifest(drawing)
    dangling = 0
    for view in _items(sheet.Views):
        if int(view.ViewType) == BACKGROUND:
            background = view
        if not view.IsGenerative():
            continue
        name = view.Name.removeprefix(VIEW_PREFIX)
        if name not in VIEW_TYPE or int(view.ViewType) != VIEW_TYPE[name] or name in views:
            raise CadError(NATIVE_ERROR, f"CATIA returned an unexpected generative view {view.Name!r}")
        behavior = view.GenerativeBehavior
        try:
            model = behavior.Document
            source = Path(getattr(model, "FullName", None) or model.Parent.FullName)
        except Exception as exc:
            raise CadError(NATIVE_ERROR, f"CATIA view {name} could not load its model link",
                           hint="核对源模型文件及 CATIA 的 Load referenced documents 设置") from exc
        if not source.is_absolute() or not source.is_file() or source.suffix.casefold() not in {".catpart", ".catproduct"}:
            raise CadError(NATIVE_ERROR, f"CATIA view {name} did not resolve to a saved CATPart or CATProduct")
        if name in PROJECTIONS_FROM_FRONT and behavior.ParentView.Name != VIEW_PREFIX + "front":
            raise CadError(NATIVE_ERROR, f"CATIA projected view {name} lost its front parent")
        axes = adapter._array("ViewAxes", behavior)
        horizontal, vertical = _axes(name)
        expected_axes = (*horizontal, *vertical)
        if len(axes) != 6 or not all(math.isclose(a, b, abs_tol=1e-4) for a, b in zip(axes, expected_axes)):
            raise CadError(NATIVE_ERROR, f"CATIA view {name} projection orientation is incorrect")
        size = adapter._array("ViewBounds", view)
        if len(size) != 4 or size[1] <= size[0] or size[3] <= size[2]:
            raise CadError(NATIVE_ERROR, f"CATIA view {name} has no printable outline")
        dimensions = view.Dimensions
        texts = list(_items(view.Texts))
        origins.extend((name, text) for text in texts if str(getattr(text, "Name", "")) == ORIGIN_NAME)
        balloons.extend((name, text) for text in texts if str(getattr(text, "Name", "")).startswith(BALLOON_NAME))
        dangling += sum(int(dim.DimStatus) == UNUPDATABLE_DIMENSION for dim in _items(dimensions))
        associative.extend(read_managed_dimensions(adapter._array, adapter._dim_text, name, dimensions, hole_manifest))
        views[name] = {"source": str(source.resolve()), "axis_on_sheet_mm": [float(view.xAxisData), float(view.yAxisData)],
                       "scale": float(view.Scale2), "bounds_mm": list(size), "dimensions": int(dimensions.Count),
                       "texts": [text.Text for text in texts]}
    references = sorted({view["source"] for view in views.values()})
    if not views or len(references) != 1 or background is None:
        raise CadError(NATIVE_ERROR, "CATIA review drawing lost its generative model or background")
    source_filename = str(drawing.Parameters.Item(SOURCE_FILENAME_PARAM).Value)
    if Path(references[0]).name.casefold() != source_filename.casefold():
        raise CadError(NATIVE_ERROR, "CATIA review drawing resolved the wrong source filename")
    notes = [text.Text for text in _items(background.Texts)]
    size = [float(sheet.GetPaperWidth()), float(sheet.GetPaperHeight())]
    revision = read_revision(drawing, background, size)
    bom = read_table(drawing, background, size)
    verify_manifest(drawing, associative, hole_manifest)
    return {"kind": "drawing", "sheet": PAPER_NAME[int(sheet.PaperSize)],
            "size_mm": size, "bom": bom, "balloons": read_balloons(adapter._array, drawing, balloons, bom),
            "associative_dimensions": sorted(associative, key=lambda row: row["ref"]),
            "coordinate_origin": read_origin(adapter._array, drawing, origins),
            "review_only": revision is None, "revision": revision,
            "projection": next(name for name, value in PROJECTION.items() if value == int(sheet.ProjectionMethod)),
            "scale": float(sheet.Scale2), "views": views, "references": references, "notes": notes, "dangling": dangling}


def _dimension_bindings(rows):
    return {row["ref"]: {key: value for key, value in row.items() if key not in {"ref", "value_mm"}} for row in rows}


def verify_sheet(plan, source, bounds, dimensions, origin, balloons, report):
    if (report["references"] != [str(source.resolve())] or report["sheet"] != plan.sheet
            or report["projection"] != plan.projection or set(report["views"]) != {v.type for v in plan.views}
            or not math.isclose(report["scale"], plan.scale, abs_tol=1e-6)
            or not all(math.isclose(a, b, abs_tol=.5) for a, b in zip(report["size_mm"], plan.sheet_size))
            or not {text for text, _, _ in _texts(plan)} <= set(report["notes"])):
        raise CadError(NATIVE_ERROR, "CATIA saved drawing lost its model link, sheet layout or notes")
    if dimensions != _dimension_bindings(report["associative_dimensions"]):
        raise CadError(NATIVE_ERROR, "CATIA saved drawing lost or moved its generated dimensions")
    if origin != bool(report["coordinate_origin"]):
        raise CadError(NATIVE_ERROR, "CATIA saved drawing lost its coordinate origin")
    verify_balloons(balloon_before=balloons, balloon_after=report["balloons"], compare_tips=True)
    for view in plan.views:
        read = report["views"][view.type]
        xmin, xmax, ymin, ymax = read["bounds_mm"]
        if (not math.isclose(read["scale"], view.scale, abs_tol=1e-6)
                or not all(math.isclose(a, b, abs_tol=.2) for a, b in zip(read["axis_on_sheet_mm"], _axis_origin(view, bounds)))
                or any(actual < 0.6 * expected for actual, expected in zip((xmax - xmin, ymax - ymin), view.size_mm))):
            raise CadError(NATIVE_ERROR, f"CATIA saved view {view.type} has the wrong position, scale or outline")


def verify_refresh(before, after, *, same_bounds, allow_dangling=False):
    if after["dangling"] and not allow_dangling:
        raise CadError(NATIVE_ERROR, f"CATIA drawing has {after['dangling']} unupdatable native dimensions")
    if (any(before[key] != after[key] for key in ("sheet", "size_mm", "projection", "scale", "references", "notes",
                                                  "bom", "model_package_files", "coordinate_origin", "review_only", "revision"))
            or before["views"].keys() != after["views"].keys()):
        raise CadError(NATIVE_ERROR, "CATIA drawing update changed its sheet, model link, notes or view set")
    old_dims, new_dims = before["associative_dimensions"], after["associative_dimensions"]
    if (_dimension_bindings(old_dims) != _dimension_bindings(new_dims)
            or same_bounds and any(not math.isclose(a["value_mm"], b["value_mm"], abs_tol=.005)
                                   for a, b in zip(old_dims, new_dims, strict=True))):
        raise CadError(NATIVE_ERROR, "CATIA drawing update changed or lost its native dimension bindings")
    verify_balloons(before["balloons"], after["balloons"], compare_tips=same_bounds)
    for name, original in before["views"].items():
        current = after["views"][name]
        coordinates = ("axis_on_sheet_mm", "bounds_mm") if same_bounds else ("axis_on_sheet_mm",)
        if (any(original[key] != current[key] for key in ("scale", "source", "dimensions", "texts"))
                or any(not math.isclose(a, b, abs_tol=.02) for key in coordinates
                       for a, b in zip(original[key], current[key], strict=True))):
            raise CadError(NATIVE_ERROR, f"CATIA drawing update changed the saved layout or annotations of {name}")


def verify_balloons(balloon_before, balloon_after, *, compare_tips):
    coordinates = {"text_mm", "tip_mm"}
    if (len(balloon_before) != len(balloon_after)
            or any(any(a[key] != b.get(key) for key in a.keys() - coordinates)
                   or math.dist(a["text_mm"], b["text_mm"]) > .03
                   or (compare_tips and math.dist(a["tip_mm"], b["tip_mm"]) > .03)
                   for a, b in zip(balloon_before, balloon_after, strict=True))):
        raise CadError(NATIVE_ERROR, "CATIA saved drawing changed a balloon's item, location or occurrence")


def relocate_drawing(report, source_root, destination_root):
    def relocated(path):
        source = Path(path)
        if not source.is_relative_to(source_root):
            raise CadError(NATIVE_ERROR, f"CATIA drawing reference is outside the packaged workspace: {path}")
        return str(destination_root / source.relative_to(source_root))

    return {**report, "references": sorted(map(relocated, report["references"])),
            "model_package_files": sorted(map(relocated, report["model_package_files"])),
            "views": {name: {**view, "source": relocated(view["source"])} for name, view in report["views"].items()}}


def verify_packaged_drawing(before, after, source_root, destination_root):
    verify_refresh(relocate_drawing(before, source_root, destination_root), after, same_bounds=True)


def verify_revision_preserved(before, after):
    old_mark = REVIEW_NOTICE if before["review_only"] else before["revision"]["title"]
    new_mark = REVIEW_NOTICE if after["review_only"] else after["revision"]["title"]
    expected = {**before, "notes": [note for note in before["notes"] if note != old_mark],
                "revision": after["revision"], "review_only": after["review_only"]}
    current = {**after, "notes": [note for note in after["notes"] if note != new_mark]}
    verify_refresh(expected, current, same_bounds=True)
