"""Size an upper tapped plate for a rigid pattern following measured Z arc slots."""
import math
from itertools import combinations
from typing import Literal

from pydantic import Field, model_validator

from .arc_adjustment import Angle, ArcAdjustment, screen_adjustment
from .arc_reference import ArcReference
from .detailing import check_drawing, plan_part_drawing
from .drawing_delivery import Label
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .ir.resolve import resolve_part
from .jaw_pickup import Coordinate, Length
from .port_order import FixedPart
from .ring_plate import RingFile
from .rules import check_part, summarize
from .standards import tapped_size


class ArcHardware(Strict):
    basis: Label
    thread: Literal["M4", "M5", "M6", "M8", "M10", "M12", "M16", "M20"]
    shank_min_mm: Length
    length_mm: Length = Field(description="头下长度，按全螺纹试算")
    head_diameter_mm: Length
    head_height_mm: Length
    washer_inner_mm: Length
    washer_outer_mm: Length
    washer_thickness_mm: Length
    tool_diameter_mm: Length = Field(description="沿轴进退所需最大直径，含摆动")
    radial_shift_mm: Coordinate = Field(description="相对各槽中心弧的孔心径向试移，向外为正")

    @model_validator(mode="after")
    def stack(self):
        diameter = tapped_size(self.thread)[0]
        if not (self.shank_min_mm <= diameter < self.washer_inner_mm
                < self.head_diameter_mm <= self.washer_outer_mm):
            raise ValueError("require a fitting shank and washer covering the head")
        return self

    @property
    def float_mm(self):
        return (self.washer_inner_mm-self.shank_min_mm)/2


class TopHandling(Strict):
    """Rigid transport group relative to the bottom centre of a horizontal part."""

    basis: Label = Field(description="工具来源、刚性连接与取放假设。另核保持力、支承及失效防护。")
    tools: dict[Label, FixedPart] = Field(min_length=1, max_length=8, description=(
        "夹具各实体 STEP 与相对接板底面中心的位姿。只支持工具从顶面垂直脱开。"))
    feet_mm2: dict[Label, Length] = Field(min_length=1, max_length=8, description=(
        "接触工具名与各自要求的最小平面面积。所有底面必须完整落在扣除开孔和误差后的实体上。"))
    clearance_mm: Length = Field(description="工具与固定实体的最小净距，计入夹具、安装与运动误差")
    sides: list[Literal["-X", "+X", "-Y", "+Y"]] = Field(min_length=1, max_length=4,
                                                        description="实际工艺允许的侧送起点方向")

    @model_validator(mode="after")
    def known_tools(self):
        if (len({name.casefold() for name in (*self.tools, "plate")}) != len(self.tools)+1
                or not self.feet_mm2.keys() <= self.tools.keys()):
            raise ValueError("expected named top feet, plate is reserved")
        if len(set(self.sides)) != len(self.sides):
            raise ValueError("repeated side entry")
        return self


class ArcMate(Strict):
    source: RingFile
    reference_pattern: ArcReference | None = Field(default=None, description=(
        "按槽板坐标登记已有接板候选孔列。仅核对差异，不授权替换或在原件上加工。"))
    built: RingFile | None = Field(default=None, description="新接板本地坐标系的试制导出 STEP，按螺纹底孔核对")
    neighbors: dict[Label, FixedPart] = Field(max_length=8, description="相对槽板固定的已定位邻件，均使用槽板坐标")
    basis: Label
    pivot_mm: tuple[Coordinate, Coordinate]
    required_deg: tuple[Angle, Angle]
    allowance_mm: Length = Field(description="每侧误差与净距总预留，含定位、倾斜、径向尺寸和槽形，不含另算的垫圈浮动")
    axial_loss_mm: Length = Field(description="轴向总偏差，含杆长、板厚、槽板、垫圈及退刀不完整牙")
    min_engagement_mm: Length
    min_tip_gap_mm: Length
    min_area_mm2: Length = Field(description="每个垫圈要求的最小接触面积，非承压限值")
    thickness_mm: Length
    bore_mm: Length
    min_web_mm: Length
    stock_step_mm: Length
    hole_step_mm: Length
    max_size_mm: tuple[Length, Length]
    tools_clear_mm: Length = Field(description="槽底面以下需保留的进退深度，含装入螺钉及工具")
    side_entry_lift_mm: Length | None = Field(default=None, description=(
        "允许先水平送入再落座时，指定送入高度相对安装面的提升量。默认仅检查从上方装入。"
        "单独核实起始空间、夹持工具、实际误差及支承。"))
    handling: TopHandling | None = Field(default=None, description="指定后必须连同工具检查侧送及原路退出")
    kits: dict[Label, ArcHardware] = Field(min_length=1, max_length=8)
    project: Label
    revision: Label
    part_no: Label
    material: Label
    surface_treatment: Label
    trial_key: Label | None = Field(default=None, description="要求试出的组合，省略时仅在唯一几何可行时出图")

    @model_validator(mode="after")
    def consistent(self):
        a, b = self.required_deg
        if not a <= 0 <= b or not .01 <= b-a <= 180:
            raise ValueError("require 0.01 to 180 degrees of travel including zero")
        if self.trial_key is not None and self.trial_key not in self.kits:
            raise ValueError("unknown trial key")
        if self.side_entry_lift_mm is not None and self.side_entry_lift_mm <= self.axial_loss_mm:
            raise ValueError("side entry must clear the axial allowance")
        if self.handling and (self.side_entry_lift_mm is None or
                              self.side_entry_lift_mm <= self.handling.clearance_mm):
            raise ValueError("top handling needs a side lift exceeding tool clearance")
        return self


def derive_pattern(q, slots, kit):
    a, b = q.required_deg
    pins, xy = [], []
    diameter = tapped_size(kit.thread)[0]
    for index, slot in enumerate(slots, 1):
        # Center the *requested* interval, which may be asymmetric.
        theta = math.radians((slot["start_deg"]+slot["end_deg"]-a-b)/2)
        radius = slot["radius_mm"]+kit.radial_shift_mm
        if radius <= 0:
            raise ValueError("nonpositive pitch radius")
        position = [round(round(radius*v/q.hole_step_mm)*q.hole_step_mm, 9)
                    for v in (math.cos(theta), math.sin(theta))]
        xy.append(position)
        pins.append(dict(name=f"P{index}", max_diameter_mm=diameter,
                         center_mm=[u+v for u, v in zip(q.pivot_mm, position)]))
    pattern = ArcAdjustment(basis=q.basis, pivot_mm=q.pivot_mm, pins=pins, required_deg=q.required_deg,
                            allowance_mm=q.allowance_mm)
    return pattern, xy


def size_plate(q, kit, slots):
    pattern, xy = derive_pattern(q, slots, kit)
    travel = screen_adjustment(pattern, slots)
    d = tapped_size(kit.thread)[0]
    errors = q.allowance_mm
    cuts = [([0., 0.], q.bore_mm/2), *((p, d/2) for p in xy)]
    size = [math.ceil(2*max(abs(p[i])+r+q.min_web_mm+errors for p, r in cuts)
                      /q.stock_step_mm)*q.stock_step_mm for i in (0, 1)]
    edges = [min(size[0]/2-abs(p[0]), size[1]/2-abs(p[1]))-r-errors for p, r in cuts]
    webs = [math.dist(p, t)-r-s-2*errors for (p, r), (t, s) in combinations(cuts, 2)]
    wall = min(*edges, *webs)
    grip = slots[0]["depth_mm"]+kit.washer_thickness_mm
    engaged = kit.length_mm-grip-q.axial_loss_mm
    gap = q.thickness_mm-(kit.length_mm-grip)-q.axial_loss_mm
    # A washer can drift on the smallest actual shank. Do not spend its
    # play twice against the slot travel of the rigid tapped pattern.
    radius = max(kit.head_diameter_mm/2, kit.tool_diameter_mm/2,
                 kit.washer_outer_mm/2+kit.float_mm)+errors
    issues = []
    if not travel["required_interval_covered"]:
        issues.append("travel")
    if any(s > m for s, m in zip(size, q.max_size_mm)):
        issues.append("stock_limit")
    if wall < q.min_web_mm-1e-7:
        issues.append("web")
    if engaged < q.min_engagement_mm:
        issues.append("engagement")
    if gap < q.min_tip_gap_mm:
        issues.append("tip_gap")
    if q.tools_clear_mm < kit.length_mm+kit.head_height_mm+kit.washer_thickness_mm+q.axial_loss_mm:
        issues.append("insertion_depth")
    if kit.head_diameter_mm/2 <= kit.washer_inner_mm/2+kit.float_mm+errors:
        issues.append("head_land")
    if any(math.dist(p, t) <= 2*radius for p, t in combinations(xy, 2)):
        issues.append("access_spacing")
    return pattern, dict(issues=issues, travel=travel, centers_mm=xy, size_mm=size, web_lower_mm=wall,
                         nominal_grip_mm=grip, engagement_lower_mm=engaged, tip_gap_lower_mm=gap,
                         washer_float_mm=kit.float_mm, access_radius_mm=radius)


def plate_job(q, kit, row):
    from .render_svg import render

    width, height = row["size_mm"]
    params = dict(Width=width, Height=height, Thick=q.thickness_mm, Passage=q.bore_mm)
    centers = []
    for i, (x, y) in enumerate(row["centers_mm"], 1):
        keys = [f"X{i}", f"Y{i}"]
        params.update(zip(keys, (x, y)))
        centers.append(keys)
    spec = PartSpec(name="ArcMate", title="弧槽调节接板", part_no=q.part_no, material=q.material,
                    surface_treatment=q.surface_treatment, parameters=params,
                    base=dict(type="extrude", profile=dict(shape="rect", width="Width", height="Height"),
                              thickness="Thick"),
                    features=[dict(feature="hole", name="Pass", type="simple", size="Passage", positions=[[0, 0]]),
                              dict(feature="hole", name="Fasten", type="tapped", size=kit.thread, positions=centers)],
                    references=[dict(name="CS_Pivot", origin=[0., 0., 0.])])
    notes = ["调节接板试算，禁止投产。", "螺钉自底面旋入。定位、夹紧与承载待核。"]
    if row.get("entry", {}).get("clear_sides"):
        notes.append("侧送落座，工具退出与保持能力待核。" if q.handling else "上方装入未通过，侧送落座方案待核。")
    if q.reference_pattern:
        notes.append("仅作孔列对照，禁止直接替换原件。")
    sheet = DrawingSpec(model=spec.name, sheet="A3", sections="auto", hole_table=True, scale="auto",
                        part_left_reserve_mm=25, title_block=dict(Project=q.project, revision=q.revision,
                        designer="AI", Quantity="1", QuantityLayout="GBAboveDescription"),
                        notes=notes).for_ai()
    part = resolve_part(spec)
    plan = plan_part_drawing(sheet, part, frame_left_mm=25)
    checks = summarize(check_part(part)+check_drawing(plan, render(plan, part)[1]))
    job = dict(part=spec.model_dump(mode="json"), drawing=sheet.planning_payload())
    return part, checks, job
