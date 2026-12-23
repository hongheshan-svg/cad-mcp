"""Drawing spec: what a mechanical engineer decides when detailing a part/assembly."""
from __future__ import annotations

import math
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator

from .common import FileName, Num, Strict, Vec2, Vec3

ViewType = Literal["front", "top", "bottom", "left", "right", "back", "iso", "flat_pattern"]
SheetOrientation = Literal["auto", "portrait", "landscape"]
DESIGNER_KEYS = frozenset({"drawnby", "designedby", "designer", "设计", "设计人", "设计者"})
# Historical identity fields are observations, never standing signatures for a new job.
SIGNATURE_KEYS = DESIGNER_KEYS | frozenset({
    "制图", "绘图", "制图人", "绘图人", "drafter", "drawn by", "designed by",
    "checker", "checkedby", "checked by", "校对", "校核", "校对人", "校核人",
    "reviewer", "reviewedby", "reviewed by", "审核", "审核人", "审定", "标准化", "工艺",
    "approver", "approvedby", "approved by", "批准", "批准人",
})

SHEETS = {"A4": (210, 297), "A3": (420, 297), "A2": (594, 420), "A1": (841, 594), "A0": (1189, 841)}


def sheet_dimensions(sheet: str, orientation: SheetOrientation = "auto") -> tuple[int, int]:
    width, height = SHEETS[sheet]
    if orientation == "landscape":
        return max(width, height), min(width, height)
    if orientation == "portrait":
        return min(width, height), max(width, height)
    return width, height


def sheet_template_key(sheet: str, size: tuple[float, float]) -> str:
    if tuple(size) == sheet_dimensions(sheet):
        return sheet
    return f"{sheet}_{'landscape' if size[0] > size[1] else 'portrait'}"


def view_paper_bounds(center, size) -> tuple[float, float, float, float]:
    """Return left, bottom, right and top in paper millimetres."""
    x, y = center
    w, h = size
    if not all(math.isfinite(value) for value in (x, y, w, h)) or w < 0 or h < 0:
        raise ValueError("invalid paper position or dimensions")
    return x - w / 2, y - h / 2, x + w / 2, y + h / 2


def view_paper_overflow(bounds, sheet) -> dict[str, float]:
    left, bottom, right, top = bounds
    width, height = sheet
    edges = (("left", -left), ("bottom", -bottom), ("right", right - width), ("top", top - height))
    return {edge: round(distance, 3) for edge, distance in edges if distance > 0.02}


class ViewSpec(Strict):
    type: ViewType
    scale: Num | Literal["sheet"] = Field("sheet", description="正投影视图默认跟随图纸比例，轴测图默认半比例。数字指定图上实际比例。")


class SectionSpec(Strict):
    """剖视图。主视或左视剖面替代原视图，俯向侧孔全剖另占一行。"""
    kind: Literal["full", "half", "step", "local"] = Field(
        "full", description="全剖 / 半剖（对称件）/ 阶梯剖（多个平行剖切面）/ 局部剖（只剖开 through 特征附近，波浪线分界，视图保留）")
    view: Literal["front", "left", "top"] = Field("front", description="front/left 替换原视图。top 在主视图画剖切线，附加平行于俯视图的全剖，through 列出全部同高侧盲孔组。")
    at: list[Num] = Field([], description="剖切面位置（主视图剖视为 Y 坐标，左视图剖视为 X 坐标）；阶梯剖可给多个")
    through: list[str] = Field([], description="剖切面穿过这些特征（孔/型腔名）的中心；比 at 更常用")
    label: str | None = Field(None, description="剖切符号字母，默认 A、B…")


class FaceNoteSpec(Strict):
    text: str = Field(description="指向零件面的工艺说明。需要换行时使用换行符。")
    view: Literal["front", "top", "bottom", "left", "right", "back", "iso"] = "iso"
    point: Vec3 = Field(description="引线指向的模型面内点 (x, y, z)，mm，可引用零件参数")

    @field_validator("text")
    @classmethod
    def visible_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("face note text cannot be blank")
        return value


class HoleMidplaneOffset(Strict):
    """Horizontal distance from a top hole column to a rectangular plate's midplane."""
    hole: str = Field(min_length=1, description="顶面同一 X 坐标的一列普通圆孔，按特征名指定")
    plus_minus_mm: float = Field(strict=True, gt=0, allow_inf_nan=False)
    line_y_mm: float = Field(strict=True, allow_inf_nan=False, description="尺寸线的模型 Y 坐标，单位 mm")


class EdgeDistance(Strict):
    """Distance between parallel edges, in model coordinates on a principal plane."""
    name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,47}$")
    view: Literal["front", "top", "bottom"]
    points: tuple[Vec2, Vec2] = Field(description="两条直边的投影取点。主视图填 X,Z，顶面和底面均填模型 X,Y，允许表达式。")
    side: Literal["above", "below", "left", "right"]
    offset_mm: float = Field(default=10, gt=0, allow_inf_nan=False, description="尺寸线离视图轮廓的纸面距离")
    plus_minus_mm: float = Field(strict=True, gt=0, allow_inf_nan=False)


class DrawingToleranceReference(Strict):
    file: str = Field(min_length=1, description="用于复刻或比对的原图文件")
    notes: list[str] = Field(min_length=1, description="从该图取得的未注公差技术要求原文")


class ShaftBreakSpec(Strict):
    start_mm: float = Field(gt=0, description="断开区起点，沿模型轴线距左端的毫米数")
    end_mm: float = Field(gt=0, description="断开区终点，沿模型轴线距左端的毫米数")
    gap_mm: float = Field(8, gt=0, description="断开区在图纸上的保留间隙，mm")


class OverallDeviation(Strict):
    lower: float = Field(strict=True, allow_inf_nan=False, description="外形下偏差，mm")
    upper: float = Field(strict=True, allow_inf_nan=False, description="外形上偏差，mm")

    @model_validator(mode="after")
    def check_limits(self):
        if self.lower >= self.upper or any(round(v, 6) != v for v in (self.lower, self.upper)):
            raise ValueError("expected lower < upper with at most six decimal places")
        return self


class AssemblyRim(Strict):
    """A confirmed cylindrical rim that defines both transverse assembly extents."""
    component: str = Field(min_length=1, description="形成装配外圆的唯一顶层零件实例 ID")
    axis: Literal["x", "y", "z"] = Field(description="装配坐标系中的圆柱轴向")
    diameter_mm: float = Field(strict=True, gt=0, allow_inf_nan=False)


class AssemblyStep(Strict):
    parts: list[Annotated[str, Field(min_length=1)]] = Field(
        min_length=1, description="本步装上的零件：顶层实例 ID，或图号（该图号的全部件数）")
    do: str = Field(min_length=1, max_length=120, description="怎么装：装到哪、靠什么定位和固定、有什么要求")


class PlaceNote(Strict):
    part: str = Field(min_length=1, description="指向哪个件：顶层实例 ID，或只有一件的图号")
    text: str = Field(min_length=1, max_length=60, description="就地工艺或安装要求，如 此处焊接门吸、此面涂防锈油、2×M4 攻牙")

    @field_validator("text")
    @classmethod
    def one_line(cls, value: str) -> str:
        if not (value := " ".join(value.split())):
            raise ValueError("引线说明不能为空")
        return value


class LocationEnd(Strict):
    part: str = Field(min_length=1, description="顶层实例 ID，或 assembly 表示整个装配的外形")
    side: Literal["min", "max"] = Field(description="该件在 axis 方向的低侧或高侧边")


class LocationDim(Strict):
    """总图上的局部安装尺寸：两个件外侧边之间沿装配坐标轴的距离，数值取自模型。"""
    view: Literal["front", "top", "bottom", "left", "right", "back"]
    axis: Literal["x", "y", "z"]
    start: LocationEnd
    end: LocationEnd


class DrawingSpec(Strict):
    def implicit_layout_fields(self) -> set[str]:
        """Preserve the distinction between authored and planner-selected views and tolerances."""
        implicit = {"views"}
        # 没写这些字段的图纸，规格摘要与加字段之前相同
        implicit.update(name for name in ("assembly_steps", "acceptance", "place_notes", "bom_remarks", "location_dims")
                        if not getattr(self, name))
        if self.tolerance_reference:
            implicit.update(("general_tolerance", "general_geometric_tolerance"))
        return implicit - self.model_fields_set

    def planning_payload(self) -> dict:
        return self.model_dump(mode="json", exclude=self.implicit_layout_fields())

    def for_trial(self, model: str, note: str) -> DrawingSpec:
        """Use a separate file and rebuild model-dependent fields for an unsigned trial."""
        title = {key: val for key, val in self.title_block.items() if key in ("Project", "Quantity")}
        title.update(designer="AI", revision="TRIAL")
        return self.model_copy(deep=True, update=dict(model=model, name=None, title_block=title,
                                                     revisions=[], notes=[*self.notes, note]))

    def for_ai(self) -> DrawingSpec:
        """Stamp a new AI drawing without modifying its template or historical record."""
        title = {key: ("AI" if key.strip().casefold() in DESIGNER_KEYS else value)
                 for key, value in self.title_block.items()}
        title["designer"] = "AI"
        return self.model_copy(update={"title_block": title})

    kind: Literal["drawing"] = "drawing"
    model: str = Field(description="name of a part/assembly built or opened in this session")
    name: FileName | None = Field(None, description="drawing file base name; default = model name")
    sheet: Literal["auto", "A4", "A3", "A2", "A1", "A0"] = "auto"
    part_left_reserve_mm: float = Field(default=0, ge=0, allow_inf_nan=False,
                                       description="零件图排版从纸张左边起的最小预留，含装订边。不会缩小节点图框设置。")
    orientation: SheetOrientation = Field("auto", description="图纸方向。默认 A4 竖向，其余图幅横向。")
    scale: float | Literal["auto"] = Field("auto", description="工程图纸比例，1.5 表示 1.5:1")
    template: str = "company_default"
    datum_style: Literal["template", "square_filled"] = Field(
        "template", description="SolidWorks 新建基准标记使用模板样式或方框实心三角。")
    projection: Literal["first_angle", "third_angle"] = "first_angle"
    views: list[ViewSpec] = Field(default_factory=lambda: [ViewSpec(type="front"), ViewSpec(type="top"),
                                                           ViewSpec(type="left"), ViewSpec(type="iso")],
                                  description="默认 主视图+俯视图+左视图+轴测图（GB 第一角）")
    dimensions: Literal["auto", "model", "none"] = Field(
        "auto", description="auto = company dimensioning rules (overall + ordinate holes); model = import model dims")
    assembly_rim: AssemblyRim | None = Field(None, description="已确认的装配外圆。在侧投影标一次直径，另标轴向总长")
    hole_callouts: bool = True
    edge_distances: list[EdgeDistance] = Field(default_factory=list, description="两条平行直边的关联距离及对称公差，SolidWorks 直拉伸件")
    hole_midplane_offset: HoleMidplaneOffset | None = Field(None, description="孔轴到左右外边中分面的关联距离及对称公差，SolidWorks 矩形板顶视图")
    overall_plus_minus_mm: dict[Literal["x", "y", "z"], Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]] = Field(
        default_factory=dict, description="Symmetric tolerance magnitude for each rectangular part extent, in mm")
    overall_deviations_mm: dict[Literal["x", "y", "z"], OverallDeviation] = Field(
        default_factory=dict, description="矩形拉伸件按模型轴指定外形上下偏差，单段实心轴及无折弯无凸台矩形钣金可指定 z 向偏差，同轴不可再给对称公差")
    centered_slot_grid: str | None = Field(
        None, min_length=1, description="用两条中心距和对称中心线定位指定的 2×2 居中腰槽孔组。填写零件特征名。")
    hole_table: Literal["auto"] | bool = Field(
        "auto", description="孔表：auto = 一个视图孔数 ≥16 或坐标值过多时，用孔号 + 孔表代替逐孔坐标标注")
    hole_table_opposite_groups: list[str] = Field(
        default_factory=list, description="从相反视图列入孔表的等径通孔组名。仅限普通通孔或全深螺纹通孔，不改变模型起面")
    general_tolerance: str = "GB/T 1804-m"
    general_geometric_tolerance: str | None = Field("GB/T 1184-K", description="未注几何公差等级（H/K/L）；None 不写")
    tolerance_reference: DrawingToleranceReference | None = Field(
        None, description="原图未注公差证据，从 cad_find_similar 的 drawing_tolerance_references 中选用")
    fit_deviations: bool = Field(True, description="配合尺寸在公差带代号后附极限偏差（GB/T 1800.2 查表），如 Φ20k6(+0.015/+0.002)；false 只注代号")
    broken_view: bool = Field(True, description="细长轴（长 ≥ 8 倍直径、有长光轴段）自动断开画法缩短绘制（GB/T 4458.1），尺寸注实长；false 画全长")
    shaft_break: ShaftBreakSpec | None = Field(None, description="指定轴类断开区间和图上间隙，省略时自动排布")
    surface_finish: str | None = "Ra 3.2"
    notes: list[str] = Field([], description="额外技术要求。可用 [[=Length-Offset]] 引用本图模型数值参数，出图时求值。平台已自动生成：未注公差、锐边倒钝去毛刺、表面处理（来自零件）、钣金折弯半径——不要重复写")
    face_notes: list[FaceNoteSpec] = Field([], description="零件面的关联工艺引线，当前由 SolidWorks 原生出图")
    sections: Literal["auto", "none"] | list[SectionSpec] = Field(
        "auto", description="auto 自动选剖，none 不剖。零件可指定多种剖视；装配可用 kind=full、view=front 和一个 at 值指定装配 Y 剖切坐标")
    bom_table: bool = Field(True, description="assemblies only")
    balloons: bool = Field(True, description="assemblies only")
    assembly_steps: list[AssemblyStep] = Field([], max_length=30, description=(
        "装配图：按装配先后写步骤，印在技术要求下方，件号与明细表序号一致。每个顶层实例都要安排到某一步；需要明细表和序号"))
    acceptance: list[Annotated[str, Field(min_length=1, max_length=120)]] = Field([], max_length=12, description=(
        "装配图：装好后怎么算合格，印在装配步骤前面。写能检查的要求：活动件灵活无卡滞、间隙、承载值和依据、外观、试运行"))
    place_notes: list[PlaceNote] = Field([], max_length=20, description="装配图：带引线的就地说明，指向某个件（SolidWorks）")
    bom_remarks: dict[str, Annotated[str, Field(min_length=1, max_length=16)]] = Field(default_factory=dict, description=(
        "装配图明细表备注，键为图号或顶层实例 ID，如 或镀锌板、参考、外协（SolidWorks）"))
    location_dims: list[LocationDim] = Field([], max_length=8, description="装配图：局部安装尺寸（SolidWorks），斜装件不能用")
    balloon_targets_mm: dict[str, tuple[float, float, float]] = Field(default_factory=dict,
        description="装配序号引线的投影参考点，按顶层实例 ID 给装配坐标 mm。每个明细行最多指定一个实例，需明确视图。")
    balloon_children: dict[str, str | list[dict[str, tuple[str, str]]]] = Field(default_factory=dict, description=(
        "SW 装配图。规划顶层实例 ID 到必须关联的相对子件实例路径，如 station 到 cap-1。"
        "也可传多版有效叶件清单列表，每版以相对路径映射到 [SHA256, 配置]，要求唯一共用子件。"
        "使用原生实例名，多层用 / 分隔，找不到可见边时停止出图。"))
    balloon_view: str = Field("auto", description="assemblies only：序号标在哪个视图；auto = 各零件分得最开的视图"
                                                  "（大装配从主视图看前后遮挡时改标俯视图等），或指定 front/top/left…")
    title_block: dict[str, str] = Field({}, description="overrides: designer, checker, approver, date, ...")
    revisions: list[dict[str, str]] = Field([], description="版本记录（发布时由平台写入）：rev/date/description/by")

    @model_validator(mode="after")
    def steps_need_item_numbers(self):
        if self.assembly_steps and not (self.bom_table and self.balloons):
            raise ValueError("assembly_steps 用明细表序号指明零件，bom_table 和 balloons 不能关")
        if self.bom_remarks and not self.bom_table:
            raise ValueError("bom_remarks 写在明细表里，bom_table 不能关")
        return self

    @field_validator("balloon_children")
    @classmethod
    def child_paths(cls, value):
        for instance, choice in value.items():
            if not instance.strip() or (isinstance(choice, list) and len(choice) < 2):
                raise ValueError("expected an instance and at least two inventories for comparison")
            paths = [choice] if isinstance(choice, str) else [path for inventory in choice for path in inventory]
            for path in paths:
                if "\\" in path or any(not p or p != p.strip() or p in {".", ".."} for p in path.split("/")):
                    raise ValueError("expected a relative child occurrence path")
        return value

    @field_validator("scale")
    @classmethod
    def positive_scale(cls, value):
        if value != "auto" and (not math.isfinite(value) or value <= 0):
            raise ValueError("drawing scale must be positive and finite")
        return value
