"""视图与比例：视图尺寸与分格、图幅比例选择、布局、默认视图裁剪。"""
from __future__ import annotations

import math
from typing import Any

from ..chamfer_leader import plate_feature_leader
from ..errors import CadError, SPEC_INVALID
from ..expr import evaluate
from ..ir.drawing import DrawingSpec, sheet_dimensions, SHEETS
from ..ir.resolve import Box, open_rect_edge_step, ResolvedPart
from .base import (
    _extent, ISO_FACTOR, MARGIN, MIN_FEATURE_ON_PAPER, MIN_FILL, scale_label, SCALES, TITLE_BLOCK_H, VIEW_AXES,
    ViewPlan,)


def _open_step_side_anchor(pocket, bounds: Box, views: set[str]):
    """Find the retained wall of a full-width edge step in an end view."""
    if (step := open_rect_edge_step(bounds, pocket)) is None:
        return None
    axis, wall = step
    end_views = ("right", "left") if axis == "x" else ("front", "back")
    if (view := next((role for role in end_views if role in views), None)) is None:
        return None
    horizontal, _ = VIEW_AXES[view]
    z = bounds.zmin + pocket["depth"] / 2 if pocket["face"] == "bottom" else bounds.zmax - pocket["depth"] / 2
    return view, (-wall if horizontal.startswith("-") else wall, z)


def _view_size(b: Box, vtype: str, flat: tuple[float, float] | None) -> tuple[float, float]:
    if vtype == "flat_pattern" and flat:
        return flat
    if vtype == "iso":
        sx, sy, sz = b.size
        return (0.87 * (sx + sy) * ISO_FACTOR, (0.5 * (sx + sy) + sz) * ISO_FACTOR)
    h, v = VIEW_AXES[vtype]
    return (_extent(b, h), _extent(b, v))


# 投影布局。第一角（GB）：俯视图在主视图下方，左视图在主视图右方，右视图在左方，仰视图在上方。
CELLS = {
    "first_angle": {"front": (0, 0), "top": (0, 1), "bottom": (0, -1), "left": (1, 0), "right": (-1, 0),
                    "back": (2, 0), "iso": (1, 1), "flat_pattern": (1, 1)},
    "third_angle": {"front": (0, 0), "top": (0, -1), "bottom": (0, 1), "left": (-1, 0), "right": (1, 0),
                    "back": (2, 0), "iso": (1, -1), "flat_pattern": (1, 1)},
}


def _assign_cells(types: list[str], projection: str = "first_angle") -> list[tuple[int, int]]:
    pref = CELLS[projection]
    taken: set[tuple[int, int]] = set()
    out = []
    for t in types:
        cell = pref.get(t, (0, 0))
        if cell in taken and t == "flat_pattern" and (cell[0] + 1, cell[1]) not in taken:
            cell = (cell[0] + 1, cell[1])  # 展开图的格被轴测图占了：放在它右边（同一行），不去撑高主视图那一行
        n = 0
        while cell in taken:
            cell = (n % 3, n // 3)
            n += 1
        taken.add(cell)
        out.append(cell)
    c0, r0 = min(c for c, _ in out), min(r for _, r in out)
    return [(c - c0, r - r0) for c, r in out]


def _grid(b: Box, spec: DrawingSpec, flat):
    types = [v.type for v in spec.views]
    sizes = [_view_size(b, t, flat) for t in types]
    cells = _assign_cells(types, spec.projection)
    return types, sizes, cells


def _grid_spans(sizes, cells, axis: int) -> list[float]:
    spans = [0.0] * (max(cell[axis] for cell in cells) + 1)
    for size, cell in zip(sizes, cells, strict=True):
        spans[cell[axis]] = max(spans[cell[axis]], size[axis])
    return spans


GAP = 36  # 视图间距：容纳尺寸线与坐标尺寸
RIGHT_COL_W = 185.0
NOTES_H = 30.0  # 带展开图时：视图伸进右侧栏时，标题栏之上还要让出技术要求（约 4 条 + "其余"粗糙度）  # 右侧栏（标题栏 180 + 间隙）：技术要求、明细表、孔表都在这一栏


class PaperMM(float):
    """行高按图纸 mm 计（不随视图比例缩放），如局部放大图行（放大图有自己的比例）。"""


def _fits(size, widths, heights, notes_h: float = 0.0, portrait_notes_h: float = 0.0,
          left_reserve: float = 0.0, row_gap: float = GAP) -> bool:
    """视图区放得下：① 全宽、标题栏以上；或 ② 右侧栏以左、全高（标题栏/明细表只占右侧栏）。
    portrait_notes_h：竖放图幅（标题栏占满宽，技术要求只能写在其上方）另让出的技术要求高度。"""
    W, H = size
    if W < H:
        notes_h = max(notes_h, portrait_notes_h)
    vw, vh = sum(widths) + GAP * len(widths), sum(heights) + row_gap * len(heights)
    usable_width = W - 2 * MARGIN - left_reserve
    return (vw <= usable_width and vh <= H - 2 * MARGIN - TITLE_BLOCK_H - notes_h) or \
        (vw <= usable_width - RIGHT_COL_W and vh <= H - 2 * MARGIN)


def _fill(size, widths, heights, left_reserve: float = 0.0, row_gap: float = GAP) -> float:
    W, H = size
    avail_w = W - 2 * MARGIN - GAP * len(widths) - left_reserve
    avail_h = H - 2 * MARGIN - TITLE_BLOCK_H - row_gap * len(heights)
    return sum(widths) * sum(heights) / (avail_w * avail_h) if avail_w > 0 and avail_h > 0 else 0.0


def _choose(b: Box, col_w, row_h, sheet: str | None, min_feature: float, kind: str,
            notes_h: float = 0.0, max_scale: float | None = None, enlarge: bool = False,
            portrait_notes_h: float = 0.0, left_reserve: float = 0.0, *,
            orientation="auto", requested_scale="auto", paper_grid=None, row_gap: float = GAP,
            prefer_five: bool = False) -> tuple[str, float]:
    sheets = [sheet] if sheet and sheet != "auto" else list(SHEETS)

    def spans(scale):
        if paper_grid is not None:
            return paper_grid(scale)
        return [w * scale for w in col_w], [float(h) if isinstance(h, PaperMM) else h * scale for h in row_h]

    def fits(sh, scale, portrait_extra=0.0):
        widths, heights = spans(scale)
        return _fits(sheet_dimensions(sh, orientation), widths, heights, notes_h, portrait_extra, left_reserve, row_gap)

    if requested_scale != "auto":
        for sh in sheets:
            if fits(sh, requested_scale, portrait_notes_h):
                return sh, requested_scale
        raise CadError(SPEC_INVALID, f"{sheet} at {scale_label(requested_scale)} cannot fit the drawing layout")

    if kind == "part":
        # 工程师习惯：能 1:1 就 1:1；小件或孔太小才放大；图幅优先 A4/A3
        # enlarge：定位尺寸在 1:1 下写不进两界线之间（短轴上槽挨着轴肩），A4/A3 放得下 2:1 时放大
        tiny = max(b.size) <= 30 or (0 < min_feature < MIN_FEATURE_ON_PAPER)
        order = ([5.0, 2.0] if tiny or prefer_five else [2.0] if enlarge else []) + [1.0, 0.5, 0.2, 0.1, 0.05, 0.02]
        order = [s for s in order if max_scale is None or s <= max_scale + 1e-9]
        for group in ([s for s in sheets if s in ("A4", "A3")], [s for s in sheets if s not in ("A4", "A3")]):
            for s in order:
                if s > 1 and min_feature * s < MIN_FEATURE_ON_PAPER and max(b.size) > 30 and not enlarge:
                    continue  # 放大也看不清小结构（另画局部放大图）；为排开标注而放大时不受此限
                for sh in group:
                    if fits(sh, s, portrait_notes_h) and (min_feature <= 0 or min_feature * s >= MIN_FEATURE_ON_PAPER
                                                        or s <= 1 and min_feature * s >= 1.0):
                        return sh, s
    # 装配：最小的图幅，要求比例不小于 1:5 且填充率达标（给明细表留位）；
    # 但 A4 只能缩小画、A3 能放大一档比例时用 A3（A3 是常用图幅，小件不缩小画）
    if kind != "part" and (sheet is None or sheet == "auto"):
        s4 = next((s for s in SCALES if s <= 1 and fits("A4", s)), None)
        s3 = next((s for s in SCALES if s <= 1 and fits("A3", s)), None)
        if s4 is not None and s3 is not None and s4 < 1 and s3 > s4 and s3 >= 0.2:
            sheets = [s_ for s_ in sheets if s_ != "A4"]
    candidates = []
    for sh in sheets:
        s = next((s for s in SCALES if s <= 1 and (max_scale is None or s <= max_scale + 1e-9)
                  and fits(sh, s)), None)
        if s is None:
            continue
        if any(s <= s0 for _, s0 in candidates):
            continue  # 大图幅没换来更大比例：只会更空
        candidates.append((sh, s))
        if s >= 0.2 and _fill(sheet_dimensions(sh, orientation), *spans(s), left_reserve, row_gap) >= MIN_FILL[kind]:
            return sh, s
    if candidates:
        return max(candidates, key=lambda c: (c[1], -list(SHEETS).index(c[0])))
    return sheets[-1], SCALES[-1]


def _layout(b: Box, spec: DrawingSpec, flat, sheet: str | None, min_feature: float = 0.0, kind: str = "part",
            col_h: float = 0.0, max_scale: float | None = None, portrait_notes_h: float = 0.0,
            frame_left_mm: float = 5.0, facing_pockets: bool = False, gap_extra: float = 0.0):
    types, sizes, cells = _grid(b, spec, flat)
    factors = []
    for view in spec.views:
        if view.scale == "sheet":
            factors.append(None)
            continue
        scale = evaluate(view.scale, {})
        if not math.isfinite(scale) or scale <= 0:
            raise CadError(SPEC_INVALID, f"{view.type} view scale must be positive and finite")
        factors.append(scale / ISO_FACTOR if view.type == "iso" else scale)

    # 主、俯、左等投影视图要一样大，才能互相对齐着读
    projected = [f for f, view in zip(factors, spec.views, strict=True) if view.type not in ("iso", "flat_pattern")]
    if any(f is not None for f in projected) and (len(set(projected)) > 1):
        raise CadError(SPEC_INVALID, "主视图、俯视图、左视图等投影视图的比例必须相同",
                       hint="views 里不要单独写 scale，要换比例请改图纸的 scale；看不清的局部用局部放大图")

    def view_scales(sheet_scale):
        return [factor if factor is not None else sheet_scale for factor in factors]

    def paper_sizes(sheet_scale):
        return [(w * scale, h * scale) for (w, h), scale in zip(sizes, view_scales(sheet_scale), strict=True)]

    def paper_grid(sheet_scale):
        plans = paper_sizes(sheet_scale)
        widths = _grid_spans(plans, cells, 0)
        # gap_extra：视图间另留的标注空位（长配合代号），选图幅/比例时一并计入 → 放不下就缩视图或换图幅
        return [w + gap_extra for w in widths[:-1]] + widths[-1:], _grid_spans(plans, cells, 1)

    # Overall dimensions can extend 22 mm left of the view. Reserve another
    # 6 mm for the dimension text, datum symbol and clearance to the frame.
    grid_left = MARGIN + GAP / 2 + 8
    left_reserve = max(0.0, frame_left_mm + 28 - grid_left)
    # 展开图占右下格，正压在技术要求栏上：选图幅/比例时让出技术要求高度
    # Keep horizontal annotation lanes while allowing closely spaced rows on
    # a fixed landscape sheet at an explicitly specified drawing scale.
    gaps = (GAP, 24.0, 16.0) if sheet not in (None, "auto") and spec.orientation == "landscape" and spec.scale != "auto" else (GAP,)
    if facing_pockets and len(gaps) > 1 and {"front", "top", "bottom"} <= set(types):
        # The front ordinate/overall chain can occupy 22 mm; leave a further
        # 26 mm for facing pocket callouts when the specified sheet allows it.
        gaps = (48.0, *gaps)
    gaps = tuple(g + gap_extra for g in gaps)
    for row_gap in gaps:
        try:
            sh, s = _choose(b, (), (), sheet, min_feature, kind, max(col_h, NOTES_H if "flat_pattern" in types else 0.0),
                            max_scale=max_scale, portrait_notes_h=portrait_notes_h, left_reserve=left_reserve,
                            orientation=spec.orientation, requested_scale=spec.scale, paper_grid=paper_grid, row_gap=row_gap)
        except CadError:
            if row_gap == gaps[-1]:
                raise
        else:
            break
    W, H = sheet_dimensions(sh, spec.orientation)
    plans = paper_sizes(s)
    widths, heights = _grid_spans(plans, cells, 0), _grid_spans(plans, cells, 1)
    scales = view_scales(s)
    column_gap = GAP + gap_extra
    top_space = MARGIN + row_gap / 2
    # On the 25 mm binding frame the upper-left drawing number occupies
    # the first 22 mm from the paper edge. Even the tightest grid has
    # 8 mm of bottom padding above MARGIN that can be moved to the top.
    if kind == "assembly" and frame_left_mm >= 25 and top_space < 26:
        top_space = 26
    if row_gap < GAP and kind == "part" and len(widths) > 1:
        # Use the spare landscape width for labels between the view columns.
        space = W - (MARGIN + 18) - grid_left - left_reserve - sum(widths)
        column_gap = max(GAP, space / (len(widths) - 1))
        top_space += 10
    views = []
    for i, t in enumerate(types):
        c, r = cells[i]
        cx = grid_left + left_reserve + sum(widths[:c]) + column_gap * c + widths[c] / 2
        cy = H - top_space - sum(heights[:r]) - row_gap * r - heights[r] / 2
        views.append(ViewPlan(t, scales[i], plans[i], (cx, cy)))
    return sh, s, views


def prune_default_views(spec: DrawingSpec, p: ResolvedPart, min_feat: float, *,
                        frame_left_mm: float = 5.0) -> tuple[DrawingSpec, list[dict[str, Any]]]:
    """视图数量最少、表达完整（GB/T 17451）：用户没指定 views 时，
    - 拉伸类棱柱件左右两侧面上没有孔/型腔/凸台、也没有剖视落在左视图 → 左视图只重复主视图已表达的厚度，省略；
    - 轴测图是辅助视图：带它只能用更小比例（或更大图幅）时省略，保证主要视图清晰。
    返回（新 spec, info 级说明）。"""
    if p.tube_stock:
        from ..ir.drawing import ViewSpec
        # Never annotate a one-wall cut on the projection of the opposite wall.
        required = {"front", "top", *(h.face for h in p.holes)}
        if "views" not in spec.model_fields_set:
            views = [ViewSpec(type=v) for v in ("front", "top", "left", "right", "back") if v in required]
            return spec.model_copy(update={"views": views}), []
        if required.difference(v.type for v in spec.views) or spec.hole_table_opposite_groups:
            raise CadError(SPEC_INVALID, "tube drawing requires the end and each bore entry view")
    if "views" in spec.model_fields_set:
        return spec, []
    infos: list[dict[str, Any]] = []
    if p.base_type == "sheet_metal" and p.flat_box and all(v.type != "flat_pattern" for v in spec.views):
        from ..ir.drawing import ViewSpec
        spec = spec.model_copy(update={"views": [*spec.views, ViewSpec(type="flat_pattern")]})
        infos.append({"rule": "D021", "severity": "info", "message": "钣金件默认加展开图（下料依据，标注展开尺寸与折弯线）",
                      "fix": "不需要时在 views 中显式列出视图"})
    elif p.base_type != "extrude":
        return spec, []
    types = [v.type for v in spec.views]
    note_views = {note.view for note in spec.face_notes}
    side = {h.face for h in p.holes} | {pk["face"] for pk in p.pockets} | {b_.get("face", "top") for b_ in p.bosses}
    left_step = any(pk["face"] not in types and _open_step_side_anchor(pk, p.bbox, {"left"}) for pk in p.pockets)
    left_sec = isinstance(spec.sections, list) and any(s.view == "left" for s in spec.sections)
    if p.base_type == "extrude" and "left" in types and "left" not in note_views and "right" not in types \
            and side & {"left", "right"} == {"right"} \
            and not left_sec:  # 特征只在右侧面：改用右视图（GB/T 14692 六基本视图，第一角画法放主视图左侧），孔为可见实线
        spec = spec.model_copy(update={"views": [v.model_copy(update={"type": "right"}) if v.type == "left" else v
                                                 for v in spec.views]})
        types = [v.type for v in spec.views]
        infos.append({"rule": "D021", "severity": "info", "message": "左视图改为右视图：侧面特征只在右侧面，右视图中为可见轮廓",
                      "fix": "需要左视图时在 views 中显式列出 left 并指定 sections"})
    if (p.base_type == "extrude" and "left" in types and "left" not in note_views
            and not side & {"left", "right"} and not left_sec and not left_step
            and not (p.bosses and any((leader := plate_feature_leader(p, f, set(types), VIEW_AXES))
                                      and leader[0] == "left" for f in p.finishes))):
        types.remove("left")
        infos.append({"rule": "D021", "severity": "info", "message": "省略左视图：左右侧面无特征，厚度已在主视图表达",
                      "fix": "需要时在 views 中显式列出 left"})
    if "iso" in types and "iso" not in note_views:
        with_iso = spec.model_copy(update={"views": [v for v in spec.views if v.type in types]})
        no_iso = spec.model_copy(update={"views": [v for v in spec.views if v.type in types and v.type != "iso"]})
        try:
            sh1, s1, _ = _layout(p.bbox, with_iso, p.flat_pattern, spec.sheet, min_feat, "part", frame_left_mm=frame_left_mm)
        except CadError:
            if spec.scale == "auto":
                raise
            sh1, s1 = spec.sheet, None
        sh2, s2, _ = _layout(p.bbox, no_iso, p.flat_pattern, spec.sheet, min_feat, "part", frame_left_mm=frame_left_mm)
        if s1 is None or s2 > s1:
            types.remove("iso")
            message = (f"省略轴测图：在指定图幅 {sh2} 保留 {scale_label(s2)}"
                       if s1 is None else f"省略轴测图：带轴测图只能用 {sh1} {scale_label(s1)}，去掉后可用 {sh2} {scale_label(s2)}")
            infos.append({"rule": "D021", "severity": "info",
                          "message": message,
                          "fix": "需要时在 views 中显式列出 iso（或指定更大 sheet）"})
    if not infos:
        return spec, []
    return spec.model_copy(update={"views": [v for v in spec.views if v.type in types]}), infos
