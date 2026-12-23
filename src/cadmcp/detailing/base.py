"""公共常量与数据结构（DrawingPlan / ViewPlan / Dim、视图轴向、标题栏与修订表尺寸）。"""
from __future__ import annotations

import dataclasses
import math
import re
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any
from unicodedata import normalize

from ..errors import CadError, SPEC_INVALID
from ..ir.counterbore_channels import side_channel_exit
from ..ir.resolve import Box, face_point, ResolvedPart


# GB/T 14690 优先比例
SCALES = [5.0, 2.0, 1.0, 0.5, 0.4, 0.25, 0.2, 0.1, 0.05, 0.02]  # 含允许比例 1:2.5、1:4
PRIMARY_SCALES = [5.0, 2.0, 1.0, 0.5, 0.2, 0.1, 0.05, 0.02]  # GB/T 14690 优先比例（零件图）
TITLE_BLOCK_H = 56  # 标题栏占用高度（mm，GB/T 10609.1 简化）
MARGIN = 10
_THROUGH_HOLE_NOTE = re.compile(
    r"(?:(?P<count>[1-9][0-9]*)\s*[×x]\s*)?[ΦφØø⌀∅]\s*"
    r"(?P<diameter>(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:e[+-]?[0-9]+)?)"
    r"(?:\s*H[0-9]+)?\s*(?P<mm>mm)?\s*通(?:孔)?(?:\s*(?P<circular>均布))?", re.I,
)


def parse_through_hole_callout(text: str, unit_to_mm: float | None) -> tuple[float, int, bool] | None:
    """Return diameter in mm, hole count and circular spacing from a plain through-hole note."""
    match = _THROUGH_HOLE_NOTE.fullmatch(normalize("NFKC", text).strip())
    if match:
        factor = 1.0 if match["mm"] else unit_to_mm
        if factor is not None:
            return float(match["diameter"]) * factor, int(match["count"] or 1), bool(match["circular"])
    return None


def check_through_hole_callouts(notes: list[dict[str, Any]], unit_to_mm: float | None) -> list[str]:
    """Compare a plain through-hole note with the circular edges attached to its leaders."""
    errors = []
    for note in notes:
        text = note["text"]
        diameters = note["circular_leader_diameters_mm"]
        callout = parse_through_hole_callout(text, unit_to_mm)
        if not callout or not diameters:
            continue
        nominal = callout[0]
        # The planner emits six significant digits. Allow for that formatting and CAD round-off.
        mismatches = [d for d in diameters if not math.isclose(d, nominal, rel_tol=5e-6, abs_tol=1e-5)]
        if mismatches:
            measured = ", ".join(f"{d:g}" for d in mismatches)
            errors.append(f"孔标注 {text!r} 的标称直径为 {nominal:g} mm，引线所指圆边的直径为 {measured} mm")
    return errors


def equally_spaced_on_circle(centers: list[list[float]], tolerance: float) -> bool:
    """Check that measured hole centers form a regular circle within the length tolerance."""
    count = len(centers)
    if count < 2:
        return False
    cx, cy = (math.fsum(axis) / count for axis in zip(*centers, strict=True))
    points = [(x - cx, y - cy) for x, y in centers]
    first_x, first_y = points[0]
    radius = math.hypot(first_x, first_y)
    if radius <= tolerance:
        return False
    first = math.atan2(first_y, first_x)
    angles = sorted((math.atan2(y, x) - first) % math.tau for x, y in points)
    step = math.tau / count
    return (all(abs(math.hypot(x, y) - radius) <= tolerance for x, y in points)
            and all(abs(angle - i * step) * radius <= tolerance for i, angle in enumerate(angles)))


# 视图 → (图面水平轴, 图面竖直轴)，基于零件坐标系；"-y" 表示该视图中 Y 轴向左（镜像）。
# 由观察方向推出：图面向右 = 视线方向 × 向上方向。
VIEW_AXES = {
    "front": ("x", "z"),    # 从 -Y 看
    "back": ("-x", "z"),    # 从 +Y 看
    "top": ("x", "y"),      # 从 +Z 看
    "bottom": ("-x", "y"),  # 从 -Z 看
    "left": ("-y", "z"),    # 从 -X 看（左视图）
    "right": ("y", "z"),    # 从 +X 看（右视图）
}


def vc(p3, axis: str) -> float:
    """三维点在视图轴上的坐标（带镜像符号）。"""
    v = p3["xyz".index(axis[-1])]
    return -v if axis[0] == "-" else v


def vrange(b: Box, axis: str) -> tuple[float, float]:
    lo, hi = getattr(b, axis[-1] + "min"), getattr(b, axis[-1] + "max")
    return (-hi, -lo) if axis[0] == "-" else (lo, hi)


# 孔所在面 → 优先显示该孔的视图（同向视图优先，其次对面视图：通孔两侧都是实形）
HOLE_FACE_VIEWS = {"top": ("top", "bottom"), "bottom": ("bottom", "top"), "front": ("front", "back"),
                   "back": ("back", "front"), "left": ("left", "right"), "right": ("right", "left")}
HOLE_FACE_VIEW = {k: v[0] for k, v in HOLE_FACE_VIEWS.items()}


def reverse_rims(part, hole, view):
    """Model-space exit circles for a leader that may move to any instance during layout."""
    from ..ir.resolve import dist_to_outline

    from ..ir.opposed_seats import opposed_seats

    paired = opposed_seats(part.holes, part.thickness) if hole.cbore and part.thickness else {}
    rims = []
    for inst in hole.instances:
        other = paired.get((hole.name, inst.index))
        depth = hole.depth - (other[0].cbore[1] if other else 0)
        for pocket in part.pockets:
            if pocket["face"] != view:
                depth = side_channel_exit(part, pocket, inst, depth, hole.drill/2)
                continue
            if dist_to_outline(inst.uv, pocket["profile"].outline) <= 0:
                continue
            start = face_point(view, inst.uv, part.bbox, pocket["at"])
            depth = min(depth, math.dist(inst.xyz, start) - pocket["depth"])
        center = [x - n * depth for x, n in zip(inst.xyz, inst.normal, strict=True)]
        rims.append({"instance": inst.index, "center_mm": center, "axis": list(inst.normal), "diameter_mm": hole.drill})
    return rims


def _slot_note_geometry(hole, part, view, *, grouped):
    """Project the unoriented slot axis and both selectable arcs into a true-shape view."""
    angle = hole.slot["angle"] % 180.
    # A single axial group needs no angle. Multiple groups in the same
    # view can have identical size text, so bind every note to its own arc.
    if not grouped and angle in (0., 90.):
        return {}
    if view not in HOLE_FACE_VIEWS[hole.face] or (view != hole.face and not hole.through):
        raise CadError(SPEC_INVALID, f"{hole.name}: slot needs a face view of its opening")
    # UV points along the positive model axes on both faces. Mirroring a
    # view reverses the apparent slope. A half turn leaves the slot unchanged.
    if angle and VIEW_AXES[view][0].startswith("-"):
        angle = 180. - angle
    rims = []
    for inst in hole.instances:
        first, second, _ = hole.capsule(inst)
        for cap in (first, second):
            pt = face_point(hole.face, cap, part.bbox, hole.at)
            if view != hole.face:
                pt = tuple(x - n * hole.depth for x, n in zip(pt, inst.normal, strict=True))
            rims.append(dict(instance=inst.index, center_mm=list(pt), axis=list(inst.normal),
                             diameter_mm=hole.drill))
    return dict(slot_angle_deg=angle, reverse_rims=rims)


def _slot_direction(angle):
    # Do not round a shallow slope to a horizontal or vertical slot.
    value = round(angle, 3)
    if value in (0., 90., 180.):
        value = angle
    return f" 自右逆时针{int(value) if value.is_integer() else value}°"


def slot_note_plan(plan):
    """Bind angled callouts to their chosen end arcs after layout."""
    notes = []
    for d in getattr(plan, "dims", ()):
        angle = (getattr(d, "extra", None) or {}).get("slot_angle_deg")
        if angle is None:
            continue
        if not (d.text or "").endswith(_slot_direction(angle)):
            raise CadError(SPEC_INVALID, f"{d.ref}: missing or incorrect projected slot angle")
        notes.append(dict(ref=d.ref, role=d.view, text=d.text, rim=reverse_callout_rim(d),
                          slot_angle_deg=angle))
    expected = getattr(plan, "required_slot_notes", {})
    if (len(notes) != len(expected) or
            any(expected.get(n["ref"]) != (n["role"], n["text"]) for n in notes)
            or len({n["ref"] for n in notes}) != len(notes)):
        raise CadError(SPEC_INVALID, "missing, duplicate or revised slot callout")
    return notes


def pilot_note_plan(plan):
    """Resolve the chosen side entries after layout, independent of CAD note names."""
    return [dict(ref=d.ref, role=d.view, text=d.text, rim=reverse_callout_rim(d), pilot=True)
            for d in getattr(plan, "dims", ()) if (getattr(d, "extra", None) or {}).get("pilot_depth_note")]


def reverse_callout_rim(dim):
    """Identify the chosen instance after label placement and collision retries."""
    choices = []
    rims = (dim.extra or {}).get("reverse_rims", ())
    for rim in rims:
        uv = tuple(vc(rim["center_mm"], axis) for axis in VIEW_AXES[dim.view])
        if dim.at and (abs(math.dist(dim.at, uv) - rim["diameter_mm"] / 2) <= .001
                       or (dim.extra.get("pilot_depth_note") and math.dist(dim.at, uv) <= .001)):
            if "slot_angle_deg" in dim.extra:
                # Only the half circle facing away from the opposite end is material.
                others = [r for r in rims if r is not rim and r["instance"] == rim["instance"]]
                if len(others) != 1:
                    continue
                other = tuple(vc(others[0]["center_mm"], axis) for axis in VIEW_AXES[dim.view])
                if sum((p - c) * (c - q) for p, c, q in zip(dim.at, uv, other, strict=True)) < -1e-9:
                    continue
            choices.append(rim)
    if len(choices) != 1:
        rim_type = "entry" if (dim.extra or {}).get("pilot_depth_note") else "exit"
        raise CadError(SPEC_INVALID, f"{dim.ref}: leader must point to exactly one {rim_type} rim")
    return choices[0]


def hole_view(face: str, vtypes: set[str]) -> str | None:
    return next((v for v in HOLE_FACE_VIEWS[face] if v in vtypes), None)


def scale_label(s: float) -> str:
    # GB/T 14690：1:2.5、2.5:1 等带小数的比例照写（不能取整）
    return f"{round(s, 2):g}:1" if s >= 1 else f"1:{round(1 / s, 2):g}"


def _extent(b: Box, axis: str) -> float:
    return {"x": b.xmax - b.xmin, "y": b.ymax - b.ymin, "z": b.zmax - b.zmin}[axis[-1]]


@dataclass
class Dim:
    view: str
    kind: str  # linear | angle | ordinate | diameter | callout
    axis: str | None
    value: float | None
    text: str
    ref: str  # 被标注对象，用于校验
    at: tuple[float, float] | None = None  # 模型坐标（视图平面内）
    extra: dict[str, Any] | None = None  # gtol/datum/roughness：法向 normal、框格内容 cells 等


@dataclass
class ViewPlan:
    type: str
    scale: float
    size_mm: tuple[float, float]  # 图纸上的尺寸
    origin_on_sheet: tuple[float, float]  # 视图中心在图纸上的位置
    label: str = ""  # 断面图名称（如 A-A）
    target: str = ""  # 断面图对应的特征
    full_section: dict | None = None  # 原位全剖（空心轴/套类主视图）：{boundary 图纸 mm 矩形, depth 模型 mm, cut_points 模型}
    local_sections: list = field(default_factory=list)  # 局部剖（轴类主视图竖直横孔）：[{boundary 图纸 mm, depth 模型 mm, zone 模型 (za, zb, y0, y1)}]
    cut_z: float | None = None  # 轴键槽移出断面：剖切面的模型 z（键槽平直段内；预览/SW/Creo 共用，见 shaft_cut_z）
    cut_letter: tuple = (1, 0.0)  # 剖切符号旁字母（只在预览里画，CAD 用原生剖切符号）：(1 右 / −1 左, 上下偏移 mm[, 再外移 mm])
    breaks: list = field(default_factory=list)  # 断开画法：去掉的模型 z 区间 [(a, b)]（轴类主视图），每处在图上留 BREAK_GAP
    break_gap_mm: float = 8.0
    channel_rims: list[dict[str, Any]] = field(default_factory=list)
    section_outline_samples_mm: list[tuple[float, float]] = field(default_factory=list)
    panel_outlines_mm: list[tuple[float, float, float, float]] = field(default_factory=list)
    panel_boxes_mm: list[tuple[float, ...]] = field(default_factory=list)
    detail: dict | None = None  # 局部放大图：{zc, yc 模型 mm（放大区域中心）, rm 模型半径, circle (cx, cy, r) 主视图图纸 mm,


    #                             label_at 主视图罗马数字位置, leader [(x, y), (x, y)]}


@dataclass
class DrawingPlan:
    model: str
    model_kind: str
    sheet: str
    sheet_size: tuple[float, float]
    scale: float
    projection: str
    views: list[ViewPlan]
    dims: list[Dim]
    notes: list[str]
    title_block: dict[str, str]
    bom: list[dict[str, Any]] = field(default_factory=list)
    balloons: list[dict[str, Any]] = field(default_factory=list)
    sections: list[Any] = field(default_factory=list)  # section.SectionPlan（剖视图）
    hole_table: list[dict[str, Any]] = field(default_factory=list)  # 孔表行：tag/x/y/size
    hole_table_view: str = ""
    hole_table_box: tuple[float, float, float, float] | None = None  # 孔表占位（图纸 mm：x0, y0, x1, y1）
    extra_findings: list[dict[str, Any]] = field(default_factory=list)  # 规划阶段发现的问题
    section_skipped: bool = False  # 有内部结构但 sections="none"
    revisions: list[dict[str, str]] = field(default_factory=list)
    flat_pattern: tuple[float, float] | None = None
    name: str = ""  # 图纸文件名（默认 <model>_DRW）
    missing_views: list[str] = field(default_factory=list)  # 有孔但缺少能显示其实形的视图
    layout: str = "standard"  # standard | shaft（轴线水平 + 移出断面）
    cut_list: list[dict[str, Any]] = field(default_factory=list)  # 焊接件切割清单
    asm_section: dict[str, Any] = field(default_factory=dict)  # 装配图主视图全剖（见 plan_asm_section）
    # 有子装配时预览用的剖视（按展开后的零件规划：子装配里的轴不剖、轴承规定画法）；CAD 端用 asm_section（顶层组件）
    asm_section_flat: dict[str, Any] = field(default_factory=dict)
    axes: list[dict[str, Any]] = field(default_factory=list)  # 装配图回转件轴线/中心线：{view, pts:[(x,y),(x,y)]}（图纸 mm）
    gear_table: dict[str, Any] = field(default_factory=dict)  # 齿轮参数表：origin/columns/rows/row_height/size
    lines: list[dict[str, Any]] = field(default_factory=list)  # 视图中附加的细线（非模型几何）：{view, pts, style center|thin, ref}
    shaft_axis: list[Any] = field(default_factory=list)  # 轴线在居中直径文字处断开时的各段（图纸 mm，见 shaft_axis_segments）
    general_ra_at: tuple[float, float] | None = None  # "其余"粗糙度位置的出图检查改放结果（见 _general_ra_retry）
    # "其余"粗糙度右侧栏放不下时可否挪到图纸左侧：零件图不许（用户定：挨着标题栏，放不下就缩视图/换大图幅重排）
    ra_left_ok: bool = True
    # 明细表排法（GB/T 10609.2）：above = 全在标题栏上方；left = 上方排满后紧靠标题栏左边自下而上续排
    # （bom_split = 上方的行数）；pages = 主图不画，按 A4 续页由上而下单独给出（见 bom_segments）
    bom_layout: str = "above"
    bom_split: int = 0
    balloon_view: str = ""  # 序号所在视图（空 = 主视图 views[0]，见 balloon_view_type）
    frame_left_mm: float = 5.0  # 从纸张左边到图框，含装订边
    prefer_notes_left: bool = False  # 优先在标题栏左方排技术要求，空出标题栏上方
    face_notes: list[dict[str, Any]] = field(default_factory=list)
    place_notes: list[dict[str, Any]] = field(default_factory=list)  # 装配图引线说明，见 assembly_notes
    slot_grid: dict[str, Any] = field(default_factory=dict)
    parameterized_notes: bool = False
    required_slot_notes: dict[str, tuple[str, str]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["scale_label"] = scale_label(self.scale)
        return d


ISO_FACTOR = 0.5  # 轴测图按半比例放置（辅助视图）
MIN_FILL = {"part": 0.28, "assembly": 0.15, "weldment": 0.2}  # 视图占可用区域的最低比例（装配图需给明细表留位）
MIN_FEATURE_ON_PAPER = 2.0  # 最小孔在图纸上至少 2 mm


def drawing_mass_label(mass_kg: float, decimals: int = 3, *, unit: str = "kg") -> str:
    amount = mass_kg if unit == "kg" else mass_kg * 1000
    formatted = f"{amount:.{decimals}f}"
    if amount > 0 and float(formatted) == 0:
        grams = Decimal(f"{mass_kg * 1000:.3g}")
        return f"{grams:f} g"
    return f"{formatted} {unit}"


def _as_body(p: ResolvedPart) -> ResolvedPart:
    """以普通零件规划焊接件视图（避免递归进入焊接件分支）。"""
    import dataclasses
    return dataclasses.replace(p, base_type="weldment_body")


BOM_ROW_H = 7.0


def bom_above_rows(plan: "DrawingPlan") -> int:
    """标题栏上方实际画的明细表行数（右侧栏高度按它算）。"""
    if not plan.bom or plan.bom_layout == "pages":
        return 0
    return plan.bom_split if plan.bom_layout == "left" else len(plan.bom)


def bom_above_h(plan: "DrawingPlan") -> float:
    n = bom_above_rows(plan)
    return BOM_ROW_H * (n + 1) if n else 0.0


def _project(view, a, p3: tuple[float, float, float]) -> tuple[float, float]:
    ha, va = VIEW_AXES[view.type]
    (ulo, uhi), (wlo, whi) = vrange(a.bbox, ha), vrange(a.bbox, va)
    cx, cy = view.origin_on_sheet
    return (cx + (vc(p3, ha) - (ulo + uhi) / 2) * view.scale, cy + (vc(p3, va) - (wlo + whi) / 2) * view.scale)


REV_COLUMNS = (("版本", 14), ("更改内容", 78), ("日期", 24), ("签名", 18))  # (表头, 列宽 mm)，与 render_svg 一致
REV_MAX_ROWS = 6
REV_W = sum(w for _, w in REV_COLUMNS)


def rev_stacked(W: float) -> bool:
    """标题栏（180 mm）左侧放不下修订表（A4 竖放/横放）：修订表改放标题栏正上方（右对齐），技术要求栏随之上移。"""
    return W - 5 - 180 - REV_W < 5


def title_h(W: float, n_rev: int) -> float:
    """右下角标题栏区高度（图纸 mm）：标题栏 56，修订表叠在其上时加上修订表（表头 + 至多 REV_MAX_ROWS 行，每行 7）。"""
    return 56.0 + (7.0 * (min(n_rev, REV_MAX_ROWS) + 1) if n_rev and rev_stacked(W) else 0.0)


def _tbh(plan) -> float:
    return title_h(plan.sheet_size[0], len(getattr(plan, "revisions", None) or []))


@dataclass(frozen=True)
class DrawingRevisionPlan:
    name: str
    sheet_size: tuple[float, float]
    title_block: dict[str, str]
    revisions: list[dict[str, str]]


def revision_rows(plan: DrawingPlan | DrawingRevisionPlan) -> list[dict[str, str]]:
    """图上显示的修订行：最新在上，最多 REV_MAX_ROWS 行（render_svg 与 SW 修订表共用）。"""
    return list(plan.revisions[::-1][:REV_MAX_ROWS])


def revision_table_origin(plan: DrawingPlan | DrawingRevisionPlan) -> tuple[float, float]:
    """修订表左下角（图纸 mm）：标题栏左侧，底边与标题栏对齐；图幅窄（A4）放不下时叠在标题栏正上方、右对齐（同 render_svg）。"""
    W, _ = plan.sheet_size
    if rev_stacked(W):
        return (W - 5 - REV_W, 5.0 + 56.0)
    return (W - 5 - 180 - REV_W, 5.0)


def check_revision_table(plan: "DrawingPlan", rendered: dict[str, Any]) -> list[dict[str, Any]]:
    """D020 图上修订表行数与方案不一致。"""
    if "revision_rows" not in rendered or not plan.revisions:
        return []
    want = len(revision_rows(plan))
    if rendered["revision_rows"] != want:
        return [{"rule": "D020", "severity": "error",
                 "message": f"修订表 {rendered['revision_rows']} 行，方案要求 {want} 行",
                 "fix": "核对 InsertRevisionTable2 / AddRevision 回读"}]
    return []


def _view_box(v: "ViewPlan") -> tuple[float, float, float, float] | None:
    """视图本体包围框（图纸坐标）。"""
    if not v.size_mm:
        return None
    cx, cy = v.origin_on_sheet
    w, h = v.size_mm
    return (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)
