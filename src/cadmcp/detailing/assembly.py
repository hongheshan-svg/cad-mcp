"""装配图：规划、剖视与剖面线区域、装配/配合尺寸。"""
from __future__ import annotations

import math
from datetime import date
from typing import Any

from .. import general_tolerances
from ..errors import CadError, SPEC_INVALID
from ..expr import evaluate
from ..ir.assembly_resolve import ResolvedAssembly
from ..ir.drawing import DrawingSpec, SectionSpec, sheet_dimensions, SHEETS
from .balloons import choose_balloon_view, layout_balloons
from .base import (
    bom_above_h, Dim, drawing_mass_label, DrawingPlan, _extent, MARGIN, _project, scale_label, _tbh, vc, VIEW_AXES,
    ViewPlan, vrange,)
from .assembly_notes import acceptance_notes, add_remarks, location_dims, place_notes
from .bom import bom_left_box, bom_pages, bom_sheet_count, choose_bom_layout, sheet_label
from .dim_sheets import overall_dim_sheet
from .geometry import (
    _box_hit, _leader_enters_box, dim_line_overlaps, text_width, _uv_sheet, view_overlaps)
from .notes import parameter_notes, with_deviations, wrap_note
from .sheet_space import _balance_views, _fit_iso_beside_column
from .views import GAP, _layout


MAX_BALLOONS = 150  # 一张总图最多排这么多个序号：实测约 100 种起 A1/A0 四周就排不开，再多只会白算几分钟


def _balloons_unreadable(plan: DrawingPlan) -> bool:
    """有序号圈出了图框，或两个圈叠在一起。"""
    W, H = plan.sheet_size
    at = [b["pos"] for b in plan.balloons if "pos" in b]
    return any(not (plan.frame_left_mm + 4 <= x <= W - 9 and 9 <= y <= H - 9) for x, y in at) or any(
        math.dist(p, q) < 7.9 for i, p in enumerate(at) for q in at[i + 1:])


def plan_assembly_drawing(spec: DrawingSpec, a: ResolvedAssembly, today: date | None = None, *,
                          frame_left_mm: float = 5.0) -> DrawingPlan:
    """装配图规划。自动图幅时序号排不下（大装配：序号槽位不够、重叠或出框）就换大一号图幅重排。"""
    if spec.hole_table_opposite_groups:
        raise CadError(SPEC_INVALID, "hole_table_opposite_groups requires a part drawing")
    if spec.edge_distances:
        raise CadError(SPEC_INVALID, "edge_distances requires a part drawing")
    if spec.hole_midplane_offset:
        raise CadError(SPEC_INVALID, "hole_midplane_offset requires a part drawing")
    if spec.overall_plus_minus_mm or spec.overall_deviations_mm:
        raise CadError(SPEC_INVALID, "overall tolerances require a rectangular part")
    if spec.balloons and (kinds := sum(bool(r["instances"]) for r in a.bom())) > MAX_BALLOONS:
        raise CadError(SPEC_INVALID, f"{a.name} 有 {kinds} 种零件，一张总图排不下这么多序号（最多 {MAX_BALLOONS}）",
                       hint="按工位或功能拆成子装配分别出装配图，总图只标子装配和零散件")
    plan = _plan_assembly(spec, a, today, frame_left_mm=frame_left_mm)
    gap_extra = 0.0
    long_fits = [d for d in plan.dims if (d.extra or {}).get("fit") and "(" in d.text]
    if long_fits and (problems := _fit_problems(plan, a)):
        # 配合代号带极限偏差后变长，视图间距里写不下：加宽间距重排（比例/图幅随之缩小或加大），取第一个排得开的
        need = max(0.0, max(text_width(d.text, 3.5) for d in long_fits) + 10 - GAP)
        sizes = list(SHEETS)
        bigger_sheets = sizes[sizes.index(plan.sheet) + 1:] if spec.sheet in (None, "auto") else []
        tries = [(None, extra) for extra in (need, need + 12, need + 26, need + 44)]
        # 几个配合挤在同一薄板上时上下错不开：换大图幅（比例随之放大）
        tries += [(sh, extra) for sh in bigger_sheets for extra in (need, need + 26)]
        for sheet, extra in tries:
            try:
                wider = _plan_assembly(spec.model_copy(update={"sheet": sheet}) if sheet else spec, a, today,
                                       frame_left_mm=frame_left_mm, gap_extra=extra)
            except CadError:
                continue  # 指定的图幅/比例放不下更大的间距
            if (left := _fit_problems(wider, a)) < problems:
                plan, problems, gap_extra = wider, left, extra
            if not problems:
                break
    names = list(SHEETS)
    if any(b.get("overflow") for b in plan.balloons) and spec.sheet in (None, "auto") \
            and names.index(plan.sheet) + 1 < len(names):
        # 比例不变、加大一号图幅（视图四周多出放序号的地方）；不更好就不换
        bigger = _plan_assembly(spec.model_copy(update={"sheet": names[names.index(plan.sheet) + 1]}), a, today,
                                max_scale=plan.scale, frame_left_mm=frame_left_mm, gap_extra=gap_extra)
        if not any(b.get("overflow") for b in bigger.balloons):
            plan = bigger
    if any(b.get("overflow") for b in plan.balloons):
        plan.extra_findings.append({"rule": "D025", "severity": "error" if _balloons_unreadable(plan) else "warning",
                                    "message": f"序号 {len(plan.balloons)} 个在 {plan.sheet} 上排不开（引线交叉或穿过别的序号）",
                                    "fix": "按子装配分别出图（总装图只标子装配和零散件），或指定更大图幅（sheet）"})
    if spec.balloon_children:
        planned = {b["instance"]: b for b in plan.balloons}
        for instance, path in spec.balloon_children.items():
            if instance not in planned or not spec.bom_table or "pos" not in planned[instance]:
                raise CadError(SPEC_INVALID, f"no positioned BOM balloon for {instance}")
            if isinstance(path, list):
                from ..native_bom import shared_balloon_children

                try:
                    candidates = shared_balloon_children(path)
                except ValueError as exc:
                    raise CadError(SPEC_INVALID, str(exc)) from exc
                if len(candidates) != 1:
                    raise CadError(SPEC_INVALID, f"expected one shared balloon target for {instance}",
                                   details={"candidates": candidates})
                planned[instance]["child_identity"] = path[0][candidates[0]]
                path = candidates[0]
            planned[instance]["child_path"] = path
    add_remarks(spec.bom_remarks, plan.bom, a)
    while spec.place_notes and not place_notes(plan, spec.place_notes, a):
        larger = names[names.index(plan.sheet) + 1:]
        if spec.sheet not in (None, "auto") or not larger:
            raise CadError(SPEC_INVALID, f"{plan.sheet} 上放不下 {len(spec.place_notes)} 条引线说明",
                           hint="指定更大的 sheet，或减少 place_notes，把不必指位置的写进 notes")
        plan = _plan_assembly(spec.model_copy(update={"sheet": larger[0]}), a, today, max_scale=plan.scale,
                              frame_left_mm=frame_left_mm, gap_extra=gap_extra)
        add_remarks(spec.bom_remarks, plan.bom, a)
    for view in plan.views:
        view.panel_outlines_mm = _panel_outlines(view, a)
    if any(view.panel_outlines_mm for view in plan.views):
        for view in plan.views:
            if view.type == "iso":
                view.panel_boxes_mm = [(b.xmin, b.xmax, b.ymin, b.ymax, b.zmin, b.zmax)
                                       for b in (i.world_bbox for i in a.instances)]
    return plan


def _fit_problems(plan: "DrawingPlan", a: ResolvedAssembly) -> int:
    """按渲染结果数压字、出框和视图/尺寸线重叠（判断配合尺寸是否排得开）。"""
    from ..render_svg import render

    _, out = render(plan, a)
    return sum(len(out.get(k) or ()) for k in ("crossings", "collisions", "outside", "frame_clashes")) \
        + len(view_overlaps(plan)) + len(dim_line_overlaps(plan))


def _panel_outlines(view, assembly):
    """Project disjoint edge-on rectangular panels, where interior scan lines can be empty."""
    if view.type not in VIEW_AXES or not 2 <= len(assembly.instances) <= 64:
        return []
    rectangles = []
    for inst in assembly.instances:
        if not inst.source.plain_block or any(max(map(abs, row[:3])) < 1 - 1e-12 for row in inst.transform[:3]):
            return []
        box = inst.world_bbox
        a = _project(view, assembly, (box.xmin, box.ymin, box.zmin))
        b = _project(view, assembly, (box.xmax, box.ymax, box.zmax))
        x, u = sorted((a[0], b[0]))
        y, v = sorted((a[1], b[1]))
        short, long = sorted((u - x, v - y))
        if short < .35 or long < 10 * short:
            return []
        if any(min(u, r) - max(x, l) > -.35 and min(v, t) - max(y, d) > -.35
               for l, d, r, t in rectangles):
            return []
        rectangles.append((x, y, u, v))
    return rectangles


def _assembly_rim_dims(rim, assembly, views):
    """Replace the two transverse spans only on explicit, matching rim evidence."""
    part = next((i for i in assembly.instances if i.id == rim.component), None)
    if part is None or not part.source.source.startswith(("part:", "file:")) or part.source.kind == "assembly":
        raise CadError(SPEC_INVALID, "assembly_rim needs a top-level part instance")
    source = part.source.source
    if sum(i.source.source.casefold() == source.casefold() for i in assembly.instances) != 1:
        raise CadError(SPEC_INVALID, "assembly_rim part must have a unique occurrence")
    for axis in "xyz":
        if axis == rim.axis:
            continue
        if (abs(_extent(assembly.bbox, axis) - rim.diameter_mm) > .001
                or math.dist(vrange(part.world_bbox, axis), vrange(assembly.bbox, axis)) > .001):
            raise CadError(SPEC_INVALID, "assembly_rim must span both transverse assembly extents")
    for view in views:
        axes = VIEW_AXES.get(view.type, ())
        if not any(axis[-1] == rim.axis for axis in axes):
            continue
        along = int(axes[1][-1] == rim.axis)
        axial, radial = axes[along], axes[1 - along]
        mid = sum(vrange(part.world_bbox, axial)) / 2
        picks = [_uv_sheet(view, assembly.bbox, (q, mid) if along else (mid, q))
                 for q in vrange(part.world_bbox, radial)]
        length = _extent(assembly.bbox, axial)
        return [Dim(view.type, "linear", radial, rim.diameter_mm, f"Φ{rim.diameter_mm:g}", f"overall_{radial[-1]}",
                    extra={"assembly_rim_source": source, "disc_rim": True, "pick_pts": picks}),
                Dim(view.type, "linear", axial, length, f"{length:g}", f"overall_{rim.axis}")]
    raise CadError(SPEC_INVALID, "assembly_rim needs a view showing the cylinder axis in projection")


def _plan_assembly(spec: DrawingSpec, a: ResolvedAssembly, today: date | None = None,
                   max_scale: float | None = None, *, frame_left_mm: float = 5.0,
                   gap_extra: float = 0.0) -> DrawingPlan:
    sheet, scale, views = _layout(a.bbox, spec, None, spec.sheet, kind="assembly", max_scale=max_scale,
                                  frame_left_mm=frame_left_mm, gap_extra=gap_extra)
    size = sheet_dimensions(sheet, spec.orientation)
    dims: list[Dim] = []
    if spec.assembly_rim is None and spec.dimensions != "none":
        done: set[str] = set()
        for v in views:
            for axis in VIEW_AXES.get(v.type, ()):
                physical_axis = axis[-1]
                if physical_axis not in done:
                    # Display rounding must not change the target for native
                    # associative dimensions on oblique assembly geometry.
                    extent = _extent(a.bbox, axis)
                    dims.append(Dim(v.type, "linear", axis, extent, f"{extent:g}", f"overall_{physical_axis}"))
                    done.add(physical_axis)
    bom = a.bom() if (spec.bom_table or spec.balloons) else []
    # 视图组上下居中（先定视图位置，序号气泡与安装尺寸再按新位置排）
    probe = DrawingPlan(a.name, "assembly", sheet, size, scale, spec.projection, views, [],
                        ["技术要求："] + ["x"] * (len(asm_notes(a)) + 1 + len(spec.notes)), {},
                        bom=bom if spec.bom_table else [], frame_left_mm=frame_left_mm)
    probe.notes += acceptance_notes(spec.acceptance) + assembly_step_notes(spec.assembly_steps, a, bom)
    probe.revisions = list(spec.revisions)
    if probe.bom:
        choose_bom_layout(probe)  # 明细表放不下标题栏上方：左边续排或 A4 续页（含视图上下居中）
    if probe.bom_layout == "above":
        _balance_views(probe)
    if not any(v.type == "iso" and v.scale != "sheet" for v in spec.views):
        _fit_iso_beside_column(probe)
    if spec.assembly_rim is not None:
        if spec.dimensions != "auto" or spec.sections != "none":
            raise CadError(SPEC_INVALID, "assembly_rim requires automatic dimensions and sections='none'")
        dims = _assembly_rim_dims(spec.assembly_rim, a, views)
    balloons: list[dict[str, Any]] = []
    fdims = fit_dims(a, views, None, size, frame_left_mm=frame_left_mm, fit_deviations=spec.fit_deviations) if spec.dimensions != "none" else []
    avoid = []
    if (lb_ := bom_left_box(probe)) is not None:  # 标题栏左边续排的明细表：序号气泡与引线让开
        avoid.append((lb_[0] - 3, lb_[1], lb_[2], lb_[3] + 3))
    for d in fdims:  # 配合尺寸先排，序号气泡让开：文字框 + 尺寸线（细长框）
        ex = d.extra
        (ax_, ay_), (bx_, by_) = ex["sheet_pts"]
        px_, py_ = ex["sheet_pos"]
        tw_ = text_width(d.text, 3.5)
        if ex["orient"] == "h":
            avoid += [(px_ - 1, py_ - 1, px_ + tw_ + 1, py_ + 4.5),
                      (min(ax_, px_), ay_ - 0.3, max(bx_, px_ + tw_), ay_ + 0.3)]
        else:
            avoid += [(px_ - 4.5, py_ - 1, px_ + 1, py_ + tw_ + 1),
                      (ax_ - 0.3, min(ay_, py_), ax_ + 0.3, max(by_, py_ + tw_))]
    bview = choose_balloon_view(bom, a, views, getattr(spec, "balloon_view", "auto")) if spec.balloons and bom else views[0]
    if spec.balloon_targets_mm and (not spec.balloons or not bom or bview.type != spec.balloon_view
                                    or bview.type not in VIEW_AXES):
        raise CadError(SPEC_INVALID, "balloon targets require an explicit orthographic balloon view")
    if spec.balloons and bom:
        dim_lines_ = []
        if spec.dimensions != "none" and bview.type in VIEW_AXES:  # 总体尺寸（视图左侧竖直、下方水平，见 overall_dim_sheet）
            ha_, va_ = VIEW_AXES[bview.type]
            (ul, uh), (wl, wh) = vrange(a.bbox, ha_), vrange(a.bbox, va_)
            (X0, Y0), (X1, Y1) = _uv_sheet(bview, a.bbox, (ul, wl)), _uv_sheet(bview, a.bbox, (uh, wh))
            # Reserve a corridor on both sides of each overall dimension.
            # Thin extension lines may still be crossed.
            ym_, xm_ = (Y0 + Y1) / 2, (X0 + X1) / 2
            tv_ = text_width(f"{_extent(a.bbox, va_):g}", 3.5) / 2 + 1
            th_ = text_width(f"{_extent(a.bbox, ha_):g}", 3.5) / 2 + 1
            # 只算这个视图上真正注出的总体尺寸（另一方向可能注在别的视图上）
            drawn_ = {d.axis for d in dims if d.view == bview.type and (d.ref or "").startswith("overall_")}
            dim_lines_ = [line for axis, line in ((va_, ((X0 - 10, Y0), (X0 - 10, Y1))), (ha_, ((X0, Y0 - 10), (X1, Y0 - 10))))
                          if axis in drawn_ and not fdims]  # 有配合尺寸时总体尺寸稍后还可能外移，此处位置不作准
            avoid += [(X0 - 11, min(Y0, Y1)-2, X0 - 9, max(Y0, Y1)+2), (X0 - 16, ym_ - tv_, X0 - 9, ym_ + tv_),
                      (min(X0, X1)-2, Y0 - 11, max(X0, X1)+2, Y0 - 9), (xm_ - th_, Y0 - 11, xm_ + th_, Y0 - 4)]
        bom0_ = bom
        W_, _ = size
        forbid = [(W_ - 5 - 180 - 2, 0.0, W_, 5 + _tbh(probe) + 12 + 5 * len(probe.notes) + bom_above_h(probe) + 2)]
        if (lb_ := bom_left_box(probe)) is not None:
            forbid.append((lb_[0] - 2, 0.0, lb_[2], lb_[3] + 2))
        # 其他视图（正投影视图连同左侧、下方的总体尺寸带，见 overall_dim_sheet）：只用于槽位分配
        views_forbid = [(v.origin_on_sheet[0] - v.size_mm[0] / 2 - (18 if v.type in VIEW_AXES else 3),
                    v.origin_on_sheet[1] - v.size_mm[1] / 2 - (14 if v.type in VIEW_AXES else 3),
                    v.origin_on_sheet[0] + v.size_mm[0] / 2 + 3, v.origin_on_sheet[1] + v.size_mm[1] / 2 + 3)
                   for v in views if v is not bview]
        bom, balloons = layout_balloons(bom, a, bview, size, avoid, forbid=forbid, slot_forbid=views_forbid,
                                       frame_left_mm=frame_left_mm, targets=spec.balloon_targets_mm, dim_lines=dim_lines_)
        if fdims and balloons:  # 序号引线穿过配合代号：带着序号（圆圈 + 引线）把配合尺寸重排
            def thru(fd):
                return sum(_leader_enters_box(b_["anchor"], b_["pos"], _fit_text_box(d_)) for d_ in fd
                           for b_ in balloons if "pos" in b_ and "anchor" in b_)
            if thru(fdims):
                f2 = fit_dims(a, views, balloons, size, frame_left_mm=frame_left_mm,
                              fit_deviations=spec.fit_deviations)
                if thru(f2) < thru(fdims):
                    fdims = f2
    step_notes = acceptance_notes(spec.acceptance) + assembly_step_notes(spec.assembly_steps, a, bom)
    if not spec.bom_table:
        bom = []
    base_notes = asm_notes(a)
    if spec.tolerance_reference:
        base_notes = general_tolerances.drawing_notes(spec, include_geometry=False) + base_notes
    inst_dims, inst_note = install_dims(a, views) if spec.dimensions != "none" else ([], None)
    dims += inst_dims
    dims += location_dims(spec.location_dims, a, views, inst_dims)
    dims += fdims
    if inst_note:
        base_notes.append(inst_note)
    notes = ["技术要求："] + [f"{i}. {t}" for i, t in enumerate(base_notes, 1)]
    notes += [f"{i}. {t}" for i, t in enumerate(parameter_notes(spec.notes, a.parameters), len(notes))]
    if spec.fit_deviations:
        notes = [with_deviations(line) for line in notes]
    notes += step_notes
    tb = {"name": a.title, "part_no": a.part_no, "material": "", "scale": scale_label(scale),
          "mass": drawing_mass_label(a.mass_kg, decimals=2), "sheet": sheet,
          "projection": "第一角" if spec.projection == "first_angle" else "第三角",
          "designer": "", "checker": "", "approver": "", "date": (today or date.today()).isoformat()}
    tb.update(spec.title_block)
    plan = DrawingPlan(a.name, "assembly", sheet, size, scale, spec.projection, views, dims, notes, tb,
                       parameterized_notes=any("[[=" in line for line in spec.notes),
                       bom=bom, balloons=balloons, revisions=list(spec.revisions),
                       bom_layout=probe.bom_layout if bom else "above", bom_split=probe.bom_split if bom else 0,
                       balloon_view=bview.type if balloons and bview is not views[0] else "", frame_left_mm=frame_left_mm)
    if bom_pages(plan):
        plan.title_block.setdefault("sheets", sheet_label(bom_sheet_count(plan), 1))
    flat_ = a.flattened()
    if spec.sections == "auto":
        plan.asm_section = plan_asm_section(a, views)
        if flat_ is not a and plan.asm_section:
            plan.asm_section_flat = plan_asm_section(flat_, views)
    elif isinstance(spec.sections, list) and spec.sections:
        if len(spec.sections) != 1:
            raise CadError(SPEC_INVALID, "Assembly drawings support one full front section")
        plan.asm_section = plan_asm_section(a, views, spec.sections[0])
        if flat_ is not a and plan.asm_section:
            plan.asm_section_flat = plan_asm_section(flat_, views, spec.sections[0])
        for dim in dims:
            if dim.view != "front" or dim.ref not in {"overall_x", "overall_y", "overall_z"}:
                continue
            alternatives = [(v.type, axis) for v in views if v.type != "front"
                            for axis in VIEW_AXES.get(v.type, ()) if axis[-1] == dim.ref[-1]]
            if alternatives:
                dim.view, dim.axis = alternatives[0]
    plan.axes = asm_axes(a.flattened(), views)
    overall_dim_sheet(plan, a)
    _push_overall_past_fits(plan)
    moved = []  # 总体尺寸改注到视图右侧：尺寸界线/尺寸线的占位，序号气泡重排让开
    for d in plan.dims:
        ex = d.extra or {}
        if ex.get("pushed") and ex.get("orient") == "v" and d.view == bview.type:
            (_, ay_), (_, by_) = ex["sheet_pts"]
            px_ = ex["sheet_pos"][0]
            vr_ = bview.origin_on_sheet[0] + bview.size_mm[0] / 2
            if px_ > vr_:
                lo_, hi_ = min(ay_, by_), max(ay_, by_)
                tv_ = text_width(d.text, 3.5) / 2 + 1
                ym_ = (lo_ + hi_) / 2  # 尺寸线（细长：气泡不压、引线可穿）+ 居中竖写的数字框（引线也不穿）
                moved += [(vr_, lo_ - 0.5, px_ + 2, lo_ + 0.5), (vr_, hi_ - 0.5, px_ + 2, hi_ + 0.5),
                          (px_ - 0.5, lo_, px_ + 0.5, hi_), (px_ - 5, ym_ - tv_, px_ + 1, ym_ + tv_)]
    if moved and balloons:
        bom2, balloons2 = layout_balloons(bom0_, a, bview, size, avoid + moved, forbid=forbid,
                                          slot_forbid=views_forbid, frame_left_mm=frame_left_mm,
                                          targets=spec.balloon_targets_mm)
        plan.balloons = balloons2
        if spec.bom_table:
            plan.bom = bom2
    return plan


def _collinear(a, b) -> bool:
    """两条水平（或竖直）线段同线且投影重叠。"""
    for i, j in ((1, 0), (0, 1)):
        if all(abs(p[i] - a[0][i]) < 1.0 for p in (*a, *b)):
            (a0, a1), (b0, b1) = sorted((a[0][j], a[1][j])), sorted((b[0][j], b[1][j]))
            return min(a1, b1) - max(a0, b0) > 0.1
    return False


def _fit_text_box(d: "Dim") -> tuple[float, float, float, float]:
    px_, py_ = d.extra["sheet_pos"]
    tw_ = text_width(d.text, 3.5)
    return (px_ - 1, py_ - 1, px_ + tw_ + 1, py_ + 4.5) if d.extra["orient"] == "h" else \
        (px_ - 4.5, py_ - 1, px_ + 1, py_ + tw_ + 1)


def _push_overall_past_fits(plan: "DrawingPlan") -> None:
    """配合尺寸文字落在总体尺寸带上（薄件小比例时，向左/向下伸出的配合代号）→ 该总体尺寸整体外移到配合文字之外
    （extra["pushed"]，预览与 CAD 都按 sheet_pos 画）。外移后出图框则不动。"""
    W, H = plan.sheet_size
    for v in plan.views:
        fits = [_fit_text_box(d) for d in plan.dims if d.view == v.type and (d.extra or {}).get("fit")]
        if not fits:
            continue
        for d in plan.dims:
            ex = d.extra or {}
            if d.view != v.type or d.kind != "linear" or d.at is not None or "sheet_pos" not in ex \
                    or ex.get("fit") or ex.get("install") or ex.get("pitch") or ex.get("hubkw"):
                continue
            (ax_, ay_), (bx_, by_) = ex["sheet_pts"]
            px_, py_ = ex["sheet_pos"]
            if ex["orient"] == "v":
                band = (px_ - 5, min(ay_, by_), px_ + 1.5, max(ay_, by_))
                hits = [b for b in fits if _box_hit(b, band) > 0]
                nx = min((b[0] for b in hits), default=px_) - 2
                if hits and nx - 5 > MARGIN + 2:
                    d.extra = {**ex, "sheet_pos": (round(nx, 2), py_), "pushed": True}
                elif hits:  # 左侧推不开（贴图框）：改注到视图右侧，在右侧配合文字之外
                    cx_, cy_ = v.origin_on_sheet
                    vw_, vh_ = v.size_mm
                    ylo, yhi = min(ay_, by_), max(ay_, by_)
                    rx = max([cx_ + vw_ / 2] + [b[2] for b in fits if b[1] < yhi and b[3] > ylo and b[0] > cx_]) + 8
                    others_ = [(o.origin_on_sheet[0] - o.size_mm[0] / 2, o.origin_on_sheet[1] - o.size_mm[1] / 2,
                                o.origin_on_sheet[0] + o.size_mm[0] / 2, o.origin_on_sheet[1] + o.size_mm[1] / 2)
                               for o in plan.views if o is not v]
                    if rx + 2 < W - MARGIN - 2 and not any(_box_hit((rx - 5, ylo, rx + 2, yhi), o) > 0 for o in others_):
                        d.extra = {**ex, "sheet_pos": (round(rx, 2), py_), "pushed": True}
            else:
                band = (min(ax_, bx_), py_ - 1.5, max(ax_, bx_), py_ + 5)
                hits = [b for b in fits if _box_hit(b, band) > 0]
                ny = min((b[1] for b in hits), default=py_) - 6
                if hits and ny - 2 > MARGIN + 2:
                    d.extra = {**ex, "sheet_pos": (px_, round(ny, 2)), "pushed": True}


def asm_notes(a: ResolvedAssembly) -> list[str]:
    """装配图技术要求（按组件内容生成，不含序号）：清洗去毛刺；有螺钉 → 拧紧与防松；有滚动轴承 → 润滑与转动灵活；
    有配合 → 配合面清洗涂油、不得强行敲击。"""
    from ..ir.assembly_resolve import assembly_fits
    srcs = [i.source for i in a.instances] + [s_ for s_, _, _ in a.extras]
    out = ["装配前零件清洗去毛刺，不得有磕碰、划伤和锈蚀。"]
    if any(s_.properties.get("CADMCP_REVIEW") for s_ in srcs):
        out.insert(0, "含待审复核件，禁止投产。")
    if any(s_.threads or s_.title.find("螺钉") >= 0 or s_.title.find("螺栓") >= 0 for s_ in srcs):
        out.append("装配前核对紧固件规格、拧紧扭矩和防松要求。")
    if any(s_.kind in ("standard", "purchased") and s_.revolve and any(sg[3] > 0 for sg in s_.revolve)
           or "轴承" in s_.title for s_ in srcs):
        out.append("滚动轴承装配时加注锂基润滑脂（约占内部空间 1/3），装配后用手转动应灵活、无卡滞。")
    if assembly_fits(a):
        out.append("配合面装配前清洗并涂润滑油，不得强行敲击装入。")
    return out


def assembly_step_notes(steps, a: ResolvedAssembly, bom: list[dict[str, Any]]) -> list[str]:
    """装配步骤文字，件号取明细表序号。实例写错或有零件没安排到步骤里时报错。"""
    if not steps:
        return []
    row_of = {i: r for r in bom for i in r["instances"]}
    by_part_no: dict[str, list[dict[str, Any]]] = {}
    for r in bom:
        if r["part_no"]:
            by_part_no.setdefault(r["part_no"], []).append(r)
    lines, placed, unknown = ["装配步骤："], set(), []
    for n, step in enumerate(steps, 1):
        used: dict[int, tuple[dict[str, Any], set[str] | None]] = {}
        for name in step.parts:
            if name in row_of:
                r = row_of[name]
                ids = used.setdefault(r["item"], (r, set()))[1]
                if ids is not None:
                    ids.add(name)
                placed.add(name)
            elif name in by_part_no:
                for r in by_part_no[name]:
                    used[r["item"]] = (r, None)
                    placed.update(r["instances"])
            else:
                unknown.append(name)
        names = []
        for item, (r, ids) in sorted(used.items()):
            qty = r["qty"] if ids is None else len(ids)
            names.append(f"件{item}" + (f"（{r['title']}）" if r["title"] else "") + (f"×{qty:g}" if qty != 1 else ""))
        line = f"{n}) {'、'.join(names)}：{' '.join(step.do.split())}"
        lines += wrap_note(line)
    left = [i.id for i in a.instances if i.id not in placed]
    if unknown or left:
        raise CadError(SPEC_INVALID, "装配步骤和装配体对不上：" + "；".join(
            ([f"没有这些件：{'、'.join(unknown)}"] if unknown else [])
            + ([f"没安排到步骤里：{'、'.join(left)}"] if left else [])),
            hint="parts 填顶层实例 ID 或图号，每个件都要安排到某一步",
            details={"instances": {i.id: i.source.part_no for i in a.instances}})
    return lines + _position_notes(a, row_of)


def _position_notes(a: ResolvedAssembly, row_of: dict[str, dict[str, Any]], limit: int = 30) -> list[str]:
    """各件装好后占的范围，自总装最左、最前、最低处量起。斜装件的范围不是实测值，不写数。"""
    if not 2 <= len(a.instances) <= limit:
        return []
    lines = ["安装位置（自总装最左、最前、最低处量起，mm。模型改动后须重新出图）："]
    for i in sorted(a.instances, key=lambda i: row_of[i.id]["item"]):
        r = row_of[i.id]
        name = f"件{r['item']}" + (f"（{r['title']}）" if r["title"] else "")
        if any(max(map(abs, row[:3])) < 1 - 1e-6 for row in i.transform[:3]):
            lines += wrap_note(f"{name}：斜装，位置按模型")
            continue
        spans = [f"{label} {low - base:.6g}～{high - base:.6g}" for label, axis in (("左右", "x"), ("前后", "y"), ("高低", "z"))
                 for (low, high), base in [([round(v, 2) for v in vrange(i.world_bbox, axis)], round(vrange(a.bbox, axis)[0], 2))]]
        lines += wrap_note(f"{name}：" + "，".join(spans))
    return lines


def asm_axes(a: ResolvedAssembly, views: list[ViewPlan], ext: float = 3.0) -> list[dict[str, Any]]:
    """装配图各正投影视图中回转件（轴、轴承、齿轮、螺钉）的轴线（细点画线，伸出轮廓 ext mm）；
    轴线朝向观察者的视图画十字中心线（长度 = 外圆 + ext）。同一直线上相交/相接的轴线合并成一条。"""
    from ..ir.assembly_resolve import apply
    out = []
    for v in views:
        if v.type not in VIEW_AXES:
            continue
        ha, va = VIEW_AXES[v.type]
        dep = next(c for c in "xyz" if c not in (ha[-1], va[-1]))

        def S(q):
            return _uv_sheet(v, a.bbox, (vc(q, ha), vc(q, va)))
        segs = []  # (方向 'h'|'v', 常坐标, lo, hi)
        for inst in a.instances:
            rev = inst.source.revolve
            if not rev:
                continue
            zs = [z for sg in rev for z in sg[:2]]
            R = max(sg[2] for sg in rev) / 2
            p0, p1 = apply(inst.transform, (0.0, 0.0, min(zs))), apply(inst.transform, (0.0, 0.0, max(zs)))
            a0, a1 = S(p0), S(p1)
            if math.hypot(a1[0] - a0[0], a1[1] - a0[1]) < 1e-6:  # 端视：十字中心线
                if abs(p1["xyz".index(dep)] - p0["xyz".index(dep)]) < 1e-9:
                    continue
                r = R * v.scale + ext
                segs += [("h", a0[1], a0[0] - r, a0[0] + r), ("v", a0[0], a0[1] - r, a0[1] + r)]
            elif abs(a0[1] - a1[1]) < 1e-6:
                segs.append(("h", a0[1], min(a0[0], a1[0]) - ext, max(a0[0], a1[0]) + ext))
            elif abs(a0[0] - a1[0]) < 1e-6:
                segs.append(("v", a0[0], min(a0[1], a1[1]) - ext, max(a0[1], a1[1]) + ext))
        segs.sort()
        merged: list[list[Any]] = []
        for o, c, lo, hi in segs:
            if merged and merged[-1][0] == o and abs(merged[-1][1] - c) < 1e-3 and lo <= merged[-1][3] + 1e-6:
                merged[-1][3] = max(merged[-1][3], hi)
            else:
                merged.append([o, c, lo, hi])
        for o, c, lo, hi in merged:
            pts = [(round(lo, 2), round(c, 2)), (round(hi, 2), round(c, 2))] if o == "h" else \
                [(round(c, 2), round(lo, 2)), (round(c, 2), round(hi, 2))]
            out.append({"view": v.type, "pts": pts})
    return out


def plan_asm_section(a: ResolvedAssembly, views: list[ViewPlan], request: SectionSpec | None = None) -> dict[str, Any]:
    """装配图主视图沿主轴线全剖（GB/T 4458.6）：有回转件（轴、轴承）且其轴线平行于主视图时，剖切面取过该轴线、
    平行于主视图的平面。实心轴与标准件（螺钉、销）纵向剖切按不剖绘制（exclude）；被剖零件剖面线方向/间隔相邻错开。
    剖切面过装配体对称面时省略标注，否则在俯视图上画剖切符号 A。"""
    from ..ir.assembly_resolve import apply
    front = next((v for v in views if v.type == "front"), None)
    top = next((v for v in views if v.type == "top"), None)
    if request is not None:
        if request.kind != "full" or request.view != "front" or len(request.at) != 1 or request.through:
            raise CadError(SPEC_INVALID, "An assembly section needs kind=full, view=front and one assembly Y coordinate in at")
        if front is None or top is None:
            raise CadError(SPEC_INVALID, "An assembly section needs both front and top views")
        yc = evaluate(request.at[0], a.parameters)
        if not math.isfinite(yc):
            raise CadError(SPEC_INVALID, "The assembly section Y coordinate must be finite")
    else:
        if front is None:
            return {}
        yc = None
        for inst in a.instances:
            if not inst.source.revolve or inst.source.threads:  # 螺钉不决定剖切面
                continue
            o, z1 = apply(inst.transform, (0.0, 0.0, 0.0)), apply(inst.transform, (0.0, 0.0, 1.0))
            if abs(z1[1] - o[1]) < 1e-6:  # 轴线垂直于 Y（主视图视向）→ 平行于主视图
                yc = o[1]
                break
        if yc is None:
            return {}
    cut = [i for i in a.instances if i.world_bbox.ymin < yc - 1e-6 < yc + 1e-6 < i.world_bbox.ymax]
    if request is not None and not cut:
        raise CadError(SPEC_INVALID, "The specified assembly section does not cross the interior of any occurrence")
    exclude = [i.id for i in cut if i.source.kind == "standard" and not any(sg[3] > 0 for sg in i.source.revolve)
               or (i.source.revolve and all(sg[3] <= 0 for sg in i.source.revolve))]
    bearings = [i.id for i in cut if i.id not in exclude and i.source.kind in ("standard", "purchased")
                and i.source.revolve and any(sg[3] > 0 for sg in i.source.revolve)]
    hatch = {}
    for k, i in enumerate(x for x in cut if x.id not in exclude and x.id not in bearings):
        hatch[i.id] = (45 if k % 2 == 0 else 135, (2.5, 2.5, 3.5, 3.5)[k % 4])
    sym = abs(yc - (a.bbox.ymin + a.bbox.ymax) / 2) < 1e-6
    label = (request.label or "A") if request is not None else ("" if sym else "A")
    out = {"view": "front", "parent": "top", "axis": "y", "plane": yc, "exclude": exclude, "hatch": hatch,
           "bearings": bearings, "label": label}
    if top is not None:
        out["cut_points"] = [(x, yc, a.bbox.zmax) for x in (a.bbox.xmin - 4, a.bbox.xmax + 4)]
        out["cut_line"] = [tuple(round(u, 2) for u in _uv_sheet(top, a.bbox, (x, y))) for x, y, _ in out["cut_points"]]
    return out


def _rect_minus(base, voids):
    """矩形 base 减去若干矩形 voids → 网格单元（x0, y0, x1, y1）列表与边界线段（实体/空交界）。"""
    xs = sorted({base[0], base[2], *[min(max(v[k], base[0]), base[2]) for v in voids for k in (0, 2)]})
    ys = sorted({base[1], base[3], *[min(max(v[k], base[1]), base[3]) for v in voids for k in (1, 3)]})

    def solid(i, j):
        if i < 0 or j < 0 or i >= len(xs) - 1 or j >= len(ys) - 1:
            return False
        cx, cy = (xs[i] + xs[i + 1]) / 2, (ys[j] + ys[j + 1]) / 2
        return not any(v[0] < cx < v[2] and v[1] < cy < v[3] for v in voids)
    cells, edges = [], []
    for i in range(len(xs) - 1):
        for j in range(len(ys) - 1):
            if xs[i + 1] - xs[i] < 1e-6 or ys[j + 1] - ys[j] < 1e-6 or not solid(i, j):
                continue
            cells.append((xs[i], ys[j], xs[i + 1], ys[j + 1]))
            if not solid(i - 1, j):
                edges.append(((xs[i], ys[j]), (xs[i], ys[j + 1])))
            if not solid(i + 1, j):
                edges.append(((xs[i + 1], ys[j]), (xs[i + 1], ys[j + 1])))
            if not solid(i, j - 1):
                edges.append(((xs[i], ys[j]), (xs[i + 1], ys[j])))
            if not solid(i, j + 1):
                edges.append(((xs[i], ys[j + 1]), (xs[i + 1], ys[j + 1])))
    return cells, edges


def _radial_in_plane(inst) -> tuple[float, float]:
    """回转件零件坐标中、装配后与 Y（主视图视向）垂直的径向（取零件 X 或 Y）。"""
    from ..ir.assembly_resolve import apply
    o, xt = apply(inst.transform, (0.0, 0.0, 0.0)), apply(inst.transform, (1.0, 0.0, 0.0))
    return (1.0, 0.0) if abs(xt[1] - o[1]) < 1e-6 else (0.0, 1.0)


def gear_pitch_lines(inst, S, ext: float = 2.5) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """齿轮段分度线（GB/T 4459.2 细点画线，两端伸出轮廓约 2.5 mm）：轴线平行于图面的视图中、轴线两侧各一条（图纸坐标）。
    S 为装配坐标 → 图纸坐标的投影；端视（轴线朝向观察者）返回空。"""
    from ..ir.assembly_resolve import apply
    out = []
    if not inst.source.gears:
        return out
    o, zt = apply(inst.transform, (0.0, 0.0, 0.0)), apply(inst.transform, (0.0, 0.0, 1.0))
    if abs(zt[1] - o[1]) > 1e-6:
        return out
    rad = _radial_in_plane(inst)
    for g in inst.source.gears:
        r = g["d"] / 2
        for sg in (1, -1):
            a = S(apply(inst.transform, (rad[0] * r * sg, rad[1] * r * sg, g["z0"])))
            b = S(apply(inst.transform, (rad[0] * r * sg, rad[1] * r * sg, g["z1"])))
            L = ((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2) ** 0.5 or 1.0
            ux, uy = (b[0] - a[0]) / L, (b[1] - a[1]) / L
            out.append(((a[0] - ux * ext, a[1] - uy * ext), (b[0] + ux * ext, b[1] + uy * ext)))
    return out


def asm_section_regions(a: ResolvedAssembly, view: ViewPlan, sec: dict[str, Any]) -> list[dict[str, Any]]:
    """全剖主视图中各零件的图纸几何：{id, state(cut|excluded|behind), cells, edges, rects}。
    cut：剖面区域单元（回转件 = 轴线两侧的环带；其它 = 包围盒减去剖切面切到的孔）与边界；
    excluded：不剖的轴/标准件，按段画外形；behind：剖切面后方的零件，按包围盒（由渲染按剖面区域消隐）。"""
    from ..ir.assembly_resolve import apply, solid_boxes
    ha, va = VIEW_AXES[view.type]
    yc = sec["plane"]

    def S(q):
        return _uv_sheet(view, a.bbox, (vc(q, ha), vc(q, va)))

    def rect(p0, p1):
        (x0, y0), (x1, y1) = S(p0), S(p1)
        return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
    out = []
    for inst in a.instances:
        b = inst.world_bbox
        if b.ymax <= yc + 1e-6 and b.ymin < yc - 1e-6:
            continue  # 剖切面之前：移去
        if b.ymin >= yc - 1e-6 and not (b.ymin < yc < b.ymax):
            out.append({"id": inst.id, "state": "behind", "rects": [rect((b.xmin, b.ymin, b.zmin), (b.xmax, b.ymin, b.zmax))]})
            continue
        if inst.id in sec["exclude"]:
            rects = [rect((bb.xmin, yc, bb.zmin), (bb.xmax, yc, bb.zmax)) for bb, _ in solid_boxes(inst)]
            out.append({"id": inst.id, "state": "excluded", "rects": rects, "chain": gear_pitch_lines(inst, S)})
            continue
        cells, edges, thin, thick, cones, plain = [], [], [], [], [], []
        if inst.source.revolve:
            rad = _radial_in_plane(inst)
            for z0, z1, do, di in inst.source.revolve:
                ro, ri = do / 2, di / 2
                g = next((g for g in inst.source.gears if g["z0"] < z1 - 1e-6 and g["z1"] > z0 + 1e-6
                          and abs(g["da"] - do) < 1e-6), None)
                rf = g["df"] / 2 if g else ro
                for s0, s1 in ((-rf, -ri), (ri, rf)):  # 剖面区（齿轮：轮齿按不剖，剖面线只到齿根圆）
                    pa = apply(inst.transform, (rad[0] * s0, rad[1] * s0, z0))
                    pb = apply(inst.transform, (rad[0] * s1, rad[1] * s1, z1))
                    c_, e_ = _rect_minus(rect(pa, pb), [])
                    cells += c_
                    edges += e_
                if g:
                    for s0, s1 in ((-ro, -rf), (rf, ro)):  # 轮齿：只画轮廓（齿顶线、齿根线粗实线）
                        pa = apply(inst.transform, (rad[0] * s0, rad[1] * s0, z0))
                        pb = apply(inst.transform, (rad[0] * s1, rad[1] * s1, z1))
                        c_, e_ = _rect_minus(rect(pa, pb), [])
                        plain += c_
                        edges += e_
        else:
            voids, thin, thick, cones = [], [], [], []

            def band(q0, q1, d):
                """轴线 q0→q1（平行于剖切面、沿坐标轴）、直径 d 的圆柱被剖切面切出的矩形；切不到为 None。"""
                e = abs(q0[1] - yc)
                if abs(q1[1] - q0[1]) > 1e-6 or e >= d / 2:
                    return None
                hw = (d * d / 4 - e * e) ** 0.5
                ux = 1.0 if abs(q1[0] - q0[0]) < 1e-9 else 0.0  # 孔轴线竖直（沿 z）→ 孔宽沿 x
                lo = (min(q0[0], q1[0]) - hw * ux, yc, min(q0[2], q1[2]) - hw * (1 - ux))
                hi = (max(q0[0], q1[0]) + hw * ux, yc, max(q0[2], q1[2]) + hw * (1 - ux))
                return rect(lo, hi), hw, ux
            for f in inst.source.fits:
                if f["role"] not in ("hole", "tap", "bore"):
                    continue
                q0, q1 = apply(inst.transform, f["p0"]), apply(inst.transform, f["p1"])
                if f["role"] == "tap":  # 内螺纹（GB/T 4459.1）：小径（钻孔）挖空、剖面线画到小径；大径细实线；终止线粗实线；钻孔锥角 118°
                    q2 = apply(inst.transform, f["p2"])
                    r_ = band(q0, q2, f["drill"])
                    if r_ is None:
                        continue
                    voids.append(r_[0])
                    bm = band(q0, q1, f["d"])
                    ux = r_[2]
                    if bm is not None:
                        x0, y0, x1, y1 = bm[0]
                        if ux:  # 竖直孔：大径线竖直
                            thin += [((x0, y0), (x0, y1)), ((x1, y0), (x1, y1))]
                        else:
                            thin += [((x0, y0), (x1, y0)), ((x0, y1), (x1, y1))]
                        if not f["through"]:
                            pe = S(q1)
                            thick.append(((x0, pe[1]), (x1, pe[1])) if ux else ((pe[0], y0), (pe[0], y1)))
                    if not f["through"]:  # 锥底：底孔端点外伸 0.3×钻孔径（≈118° 锥角）
                        u = [q2[k] - q0[k] for k in range(3)]
                        L = sum(c * c for c in u) ** 0.5 or 1.0
                        tip = tuple(q2[k] + u[k] / L * 0.3 * f["drill"] for k in range(3))
                        x0, y0, x1, y1 = r_[0]
                        pe, pt = S(q2), S(tip)
                        base = ((x0, pe[1]), (x1, pe[1])) if ux else ((pe[0], y0), (pe[0], y1))
                        cones.append([base[0], base[1], pt])
                    continue
                r_ = band(q0, q1, f["d"])
                if r_ is not None:
                    voids.append(r_[0])
                if f["role"] == "bore" and f.get("cbore"):
                    D, dep = f["cbore"]
                    u = [q1[k] - q0[k] for k in range(3)]
                    L = sum(c * c for c in u) ** 0.5 or 1.0
                    rc = band(q0, tuple(q0[k] + u[k] / L * dep for k in range(3)), D)
                    if rc is not None:
                        voids.append(rc[0])
            cells, edges = _rect_minus(rect((b.xmin, yc, b.zmin), (b.xmax, yc, b.zmax)), voids)

            def on_base(e_):  # 锥底处没有轮廓线（钻孔圆柱直接过渡到锥面）
                for c_ in cones:
                    (ax_, ay_), (bx_, by_) = c_[0], c_[1]
                    if all(min(ax_, bx_) - 1e-6 <= q[0] <= max(ax_, bx_) + 1e-6 and
                           min(ay_, by_) - 1e-6 <= q[1] <= max(ay_, by_) + 1e-6 for q in e_):
                        return True
                return False
            edges = [e_ for e_ in edges if not on_base(e_)]
        if inst.id in sec.get("bearings", []):  # 滚动轴承通用画法（GB/T 4459.7）：矩形线框 + 中央正十字，不画剖面线
            crosses = []
            for x0, y0, x1, y1 in cells:
                cx_, cy_, h_ = (x0 + x1) / 2, (y0 + y1) / 2, min(x1 - x0, y1 - y0) / 3
                crosses += [((cx_ - h_, cy_), (cx_ + h_, cy_)), ((cx_, cy_ - h_), (cx_, cy_ + h_))]
            out.append({"id": inst.id, "state": "bearing", "cells": cells, "edges": edges, "crosses": crosses})
            continue
        out.append({"id": inst.id, "state": "cut", "cells": cells, "edges": edges, "hatch": sec["hatch"].get(inst.id, (45, 2.5)),
                    "thin": thin, "thick": thick, "cones": cones, "plain": plain, "chain": gear_pitch_lines(inst, S)})
    return out


def fit_dims(a: ResolvedAssembly, views: list[ViewPlan], balloons: list[dict[str, Any]] | None = None,
             sheet_size: tuple[float, float] = (420.0, 297.0), *, frame_left_mm: float = 5.0,
             fit_deviations: bool = True) -> list[Dim]:
    """两种候选顺序（中点优先 / 两端优先）各排一遍，取总冲突少的（多个配合挤在同一段时两端优先才排得开）。"""
    best = None
    for ts in ((0.5, 0.2, 0.8, 0.35, 0.65, 0.1, 0.9), (0.15, 0.85, 0.5, 0.3, 0.7)):
        dims, cost = _fit_dims(a, views, balloons, sheet_size, ts, frame_left_mm, fit_deviations)
        if best is None or cost < best[1]:
            best = (dims, cost)
    return best[0]


def _fit_dims(a, views, balloons, sheet_size, ts, frame_left_mm, fit_deviations=True) -> tuple[list[Dim], int]:
    """配合尺寸（GB/T 4458.5，装配图注 Φd 孔公差带/轴公差带）：在轴线平行于图面的第一个视图上，
    于重叠段中点横跨直径画尺寸线（箭头抵两侧轮廓），尺寸线延伸出视图包络后写配合代号。"""
    from ..ir.assembly_resolve import assembly_fits
    out: list[Dim] = []
    obst = [(b_["pos"][0] - 5, b_["pos"][1] - 5, b_["pos"][0] + 5, b_["pos"][1] + 5) for b_ in (balloons or []) if "pos" in b_]
    bsegs = [(b_["anchor"], b_["pos"]) for b_ in (balloons or []) if "pos" in b_ and "anchor" in b_]  # 序号引线
    total = 0
    segs: list[tuple[tuple[float, float], tuple[float, float]]] = []  # 已排配合尺寸的尺寸线
    texts: list[tuple[float, float, float, float]] = []

    def seg_box(a_, b_, bx):  # 线段与矩形是否相交（取样）
        return any(bx[0] <= a_[0] + (b_[0] - a_[0]) * k_ / 40 <= bx[2] and bx[1] <= a_[1] + (b_[1] - a_[1]) * k_ / 40 <= bx[3]
                   for k_ in range(41))
    all_fits = assembly_fits(a)
    for k, f in enumerate(all_fits):
        u = [f["p1"][i] - f["p0"][i] for i in range(3)]
        for v in views:
            if v.type not in VIEW_AXES:
                continue
            ha, va = VIEW_AXES[v.type]
            n_ax = ({"x", "y", "z"} - {ha[-1], va[-1]}).pop()
            if abs(u["xyz".index(n_ax)]) > 1e-6:
                continue  # 轴线不平行于图面
            p0 = _uv_sheet(v, a.bbox, (vc(f["p0"], ha), vc(f["p0"], va)))
            p1 = _uv_sheet(v, a.bbox, (vc(f["p1"], ha), vc(f["p1"], va)))
            r = f["d"] / 2 * v.scale
            cx, cy = v.origin_on_sheet
            vw, vh = v.size_mm
            vertical_axis = abs(p1[0] - p0[0]) < abs(p1[1] - p0[1])
            label = with_deviations(f["text"]) if fit_deviations else f["text"]
            tw = text_width(label, 3.5)
            best = None
            # 候选：沿重叠段取点 × 文字再外移；文字框不压已排的配合文字与序号气泡
            others = [(o.origin_on_sheet[0] - o.size_mm[0] / 2 - 2, o.origin_on_sheet[1] - o.size_mm[1] / 2 - 2,
                       o.origin_on_sheet[0] + o.size_mm[0] / 2 + 2, o.origin_on_sheet[1] + o.size_mm[1] / 2 + 2)
                      for o in views if o is not v]
            for o in views:  # 总体尺寸带：视图左侧（竖直）与下方（水平），见 overall_dim_sheet
                ox, oy = o.origin_on_sheet
                ow, oh = o.size_mm
                others.append((ox - ow / 2 - 16, oy - oh / 2, ox - ow / 2 - 2, oy + oh / 2))
                others.append((ox - ow / 2, oy - oh / 2 - 16, ox + ow / 2, oy - oh / 2 - 2))
            # 别的配合处（销、轴）的投影区：引出线横穿过去不好看（尺寸线应从就近一侧引出）
            parts_ = []
            for g in all_fits:
                if g is f or (g["inst_hole"], g["inst_shaft"]) == (f["inst_hole"], f["inst_shaft"]):
                    continue
                q0 = _uv_sheet(v, a.bbox, (vc(g["p0"], ha), vc(g["p0"], va)))
                q1 = _uv_sheet(v, a.bbox, (vc(g["p1"], ha), vc(g["p1"], va)))
                if (abs(q0[0] - p0[0]) < 1e-6 and abs(q1[0] - p1[0]) < 1e-6) or \
                        (abs(q0[1] - p0[1]) < 1e-6 and abs(q1[1] - p1[1]) < 1e-6):
                    continue  # 同轴（轴承内外圈）：不算
                rg = g["d"] / 2 * v.scale
                parts_.append((min(q0[0], q1[0]) - rg, min(q0[1], q1[1]) - rg, max(q0[0], q1[0]) + rg, max(q0[1], q1[1]) + rg))
            W_, H_ = sheet_size
            # 先试离配合处近的一侧（左半边的孔往左引，右半边往右），免得尺寸线横穿别的零件
            near = (p0[0] + p1[0]) / 2 < cx if vertical_axis else (p0[1] + p1[1]) / 2 < cy
            sides = (-1, 1) if near else (1, -1)
            cands = [(t_, push, side) for push in (0.0, 1.0, 2.0) for side in sides
                     for t_ in ts]
            for t_, push, side in cands:
                mx, my = p0[0] + (p1[0] - p0[0]) * t_, p0[1] + (p1[1] - p0[1]) * t_
                if vertical_axis:  # 尺寸线水平，伸出视图右侧（或左侧）写代号
                    pts = [(round(mx - r, 2), round(my, 2)), (round(mx + r, 2), round(my, 2))]
                    x_ = max(cx + vw / 2, mx + r) + 3 + push * 10 if side > 0 else min(cx - vw / 2, mx - r) - 3 - push * 10 - tw
                    pos = (round(x_, 2), round(my, 2))
                    box = (pos[0] - 1, my - 1, pos[0] + tw + 1, my + 4.5)
                    line = ((pts[0] if side > 0 else pts[1]), (pos[0] + tw, my) if side > 0 else (pos[0], my))
                    orient, axis = "h", ha
                else:  # 尺寸线竖直，伸出视图上方（或下方）
                    pts = [(round(mx, 2), round(my - r, 2)), (round(mx, 2), round(my + r, 2))]
                    y_ = max(cy + vh / 2, my + r) + 3 + push * 10 if side > 0 else min(cy - vh / 2, my - r) - 3 - push * 10 - tw
                    pos = (round(mx, 2), round(y_, 2))
                    box = (mx - 4.5, pos[1] - 1, mx + 1, pos[1] + tw + 1)
                    line = ((pts[0] if side > 0 else pts[1]), (mx, pos[1] + tw) if side > 0 else (mx, pos[1]))
                    orient, axis = "v", va
                out_ = box[0] < frame_left_mm + 2 or box[1] < 7 or box[2] > W_ - 7 or box[3] > H_ - 7
                hit = 10 * out_ + 3 * sum(_box_hit(box, o) > 0 for o in obst + texts + others) \
                    + 3 * sum(seg_box(*sg, box) for sg in segs) + 3 * sum(seg_box(*line, t__) for t__ in texts) \
                    + sum(seg_box(*line, t__) for t__ in obst + others) \
                    + 3 * sum(seg_box(*line, t__) for t__ in parts_) \
                    + 3 * sum(seg_box(*sg, box) for sg in bsegs) \
                    + 3 * sum(_collinear(line, sg) for sg in segs)
                if best is None or hit < best[0]:
                    best = (hit, pts, pos, box, orient, axis, line, side)
                if hit == 0:
                    break
            total += best[0]
            _, pts, pos, box, orient, axis, line, side = best
            texts.append(box)
            segs.append(line)
            out.append(Dim(v.type, "linear", axis, f["d"], label, f"fit:{f['inst_hole']}.{f['hole']}",
                           extra={"fit": True, "sheet_pts": pts, "sheet_pos": pos, "orient": orient, "side": side,
                                  "prefix": "Φ", "suffix": label.split(f"{f['d']:g}", 1)[1],  # CAD：Φ<DIM>H7/k6
                                  "pair": [f["inst_hole"], f["inst_shaft"]]}))
            break
    return out, total


def install_dims(a: ResolvedAssembly, views: list[ViewPlan]) -> tuple[list[Dim], str | None]:
    """安装尺寸（GB/T 4458.1 装配图应注 规格/装配/安装/外形 尺寸）：最底层基础件上成组通孔的孔距，
    标在俯视图或仰视图上方（横向）与右侧（纵向），尺寸界线引自孔心；孔规格写进技术要求。"""
    from ..ir.assembly_resolve import apply
    v = next((v for v in views if v.type == "top"), None)
    if v is None:
        v = next((v for v in views if v.type == "bottom"), None)
    if v is None or not a.instances:
        return [], None
    base = min((i for i in a.instances if i.source.install_holes), key=lambda i: i.world_bbox.zmin, default=None)
    if base is None or base.world_bbox.zmin > a.bbox.zmin + 1e-6:
        return [], None
    # These groups are through the part's local top/bottom. A top-view
    # circular rim exists only when its local Z is parallel to assembly Z.
    # Projected centre spacing on a tilted plate is not its true pitch.
    if math.hypot(base.transform[0][2], base.transform[1][2]) > 1e-9:
        return [], None
    hg = max(base.source.install_holes, key=lambda h: len(h["pts"]))
    w = [apply(base.transform, q) for q in hg["pts"]]
    ha, va = VIEW_AXES[v.type]
    (x0, y0), (x1, y1) = _uv_sheet(v, a.bbox, (vrange(a.bbox, ha)[0], vrange(a.bbox, va)[0])), \
        _uv_sheet(v, a.bbox, (vrange(a.bbox, ha)[1], vrange(a.bbox, va)[1]))
    r = hg["dia"] / 2 * v.scale
    holes = [[*(round(c, 2) for c in _uv_sheet(v, a.bbox, (vc(q, ha), vc(q, va)))), round(r, 2)] for q in w]
    out, sizes = [], []
    for axis, orient in ((ha, "h"), (va, "v")):
        vals = sorted({round(vc(q, axis), 3) for q in w})
        if len(vals) < 2:
            continue
        lo, hi = vals[0], vals[-1]
        # 两端各取最靠近尺寸线（上方/右侧）的孔，且同排/同列：CAD 生成水平/竖直尺寸而不是斜向对齐尺寸
        sh = [_uv_sheet(v, a.bbox, (vc(q, ha), vc(q, va))) for q in w]
        k = 1 if orient == "h" else 0

        def pick(val):
            return max((s_ for q, s_ in zip(w, sh) if abs(vc(q, axis) - val) < 1e-3), key=lambda s_: s_[k])
        sa, sb = pick(lo), pick(hi)
        if orient == "h":  # 孔圆周上远离尺寸线一侧的点：CAD 选到圆，按圆心标注
            pts = [(round(sa[0], 2), round(sa[1] + r, 2)), (round(sb[0], 2), round(sb[1] + r, 2))]
            pos = (round((sa[0] + sb[0]) / 2, 2), round(max(y0, y1) + 10, 2))
        else:
            pts = [(round(sa[0] + r, 2), round(sa[1], 2)), (round(sb[0] + r, 2), round(sb[1], 2))]
            pos = (round(max(x0, x1) + 10, 2), round((sa[1] + sb[1]) / 2, 2))
        out.append(Dim(v.type, "linear", axis, round(hi - lo, 2), f"{hi - lo:g}", f"install_{axis[-1]}",
                       extra={"install": True, "holes": holes, "sheet_pts": pts, "sheet_pos": pos, "orient": orient}))
        sizes.append(f"{hi - lo:g}")
    if not out:
        return [], None
    # The extrema of a staggered group do not define a rectangular mounting pattern.
    centers = {(round(vc(q, ha), 3), round(vc(q, va), 3)) for q in w}
    if len({x for x, _ in centers}) * len({y for _, y in centers}) != len(centers):
        return out, f"{hg['label']}（{base.source.part_no or base.id}），孔心跨度 {'×'.join(sizes)}，孔位见零件图。"
    # The native dimensions span the extreme rows. With intermediate rows
    # this is never the pitch between adjacent holes, even on a regular grid.
    label = "孔心跨度" if any(len({c[i] for c in centers}) > 2 for i in (0, 1)) else "孔距"
    view = "俯视图" if v.type == "top" else "仰视图"
    return out, f"安装孔 {hg['label']}（{base.source.part_no or base.id}），{label} {'×'.join(sizes)}，见{view}。"
