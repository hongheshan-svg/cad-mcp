"""Size an axially retained register across a guide bore and a recessed mating face."""
from fractions import Fraction
from typing import Literal

from pydantic import Field, model_validator

from .drawing_delivery import Label
from .ir.common import Strict
from .jaw_pickup import Coordinate, Length
from .port_order import FixedPart
from .ring_plate import RingFile
from .selection_order import screening_only
from .standards import tapped_size

Limits = tuple[Length, Length]
Thread = Literal["M4", "M5", "M6", "M8", "M10", "M12", "M16"]


class PivotSocket(Strict):
    thread: Thread = Field(description="配板独立标注的粗牙规格，不从底孔反推")
    pilot_mm: Length = Field(description="另行核对的切削攻丝底孔模型直径")
    diameter_mm: Length = Field(description="配板朝下止口的模型基本直径")
    limits_mm: Limits = Field(description="加工和处理后孔径下限、上限")
    depth_mm: Length
    depth_pm_mm: Length
    chamfer_mm: Length = Field(description="孔口45度倒角的轴向长度")
    edge_loss_mm: Length = Field(description="孔口与孔底不计定位的总长上界，含倒角和退刀")
    thickness_mm: Length
    thickness_pm_mm: Length
    coupon_diameter_mm: Length = Field(description="仅代表中心接口的圆形试装量规直径，另核实际外廓")


class PivotRecord(Strict):
    basis: Label
    thread: Thread
    length_mm: Length


class PivotScrew(Strict):
    thread: Thread
    head_diameter_mm: Limits
    head_height_mm: Length = Field(description="头高上界")
    length_pm_mm: Length
    bore_mm: Length
    counterbore_mm: Length
    holes_pm_mm: Length = Field(description="通孔和沉孔的直径双向偏差绝对值")
    hole_error_mm: Length = Field(description="紧固轴与通孔、沉孔综合偏心上界，不含另计止口径向游隙")
    min_head_land_mm: Length = Field(description="螺钉头下最小径向承托宽度")
    min_head_recess_mm: Length
    thread_loss_mm: Length = Field(description="入口、末端不完整牙等不计承载的总长")
    min_engagement_mm: Length
    min_tip_gap_mm: Length


class PivotOption(Strict):
    length_mm: Length
    head_depth_mm: Length | None = Field(default=None, description="沉孔深度中值，省略时按网格反算最浅可行值")
    screw_length_mm: Length = Field(description="头下长度，按全螺纹及平端试算")
    diameter_mm: Length | None = Field(default=None, description="指定对照件外径中值，省略时反算")


class PivotReference(Strict):
    source: RingFile
    basis: Label
    axis: Literal["X", "Y", "Z"]
    counterbore_at: Literal["min", "max"] = Field(description="沉孔开口在轴向负端或正端")
    diameter_mm: Length
    head_depth_mm: Length


class PivotDriver(Strict):
    tip_mm: Length = Field(description="进入沉孔的工具端旋转包络直径上界")
    extension_mm: Length = Field(description="螺钉头外端面至工具粗部前缘的最短净伸长")
    barrel_mm: Length = Field(description="后部旋转包络直径上界，含接头")
    barrel_length_mm: Length


class PivotExtension(Strict):
    step_mm: Length = Field(description="同一工具端和粗部截面下，可选净伸长的网格步距")
    steps: int = Field(strict=True, ge=1, le=1024, description="从一格开始，最多搜索到第几格")


class PivotBaseTool(Strict):
    center_mm: tuple[Coordinate, Coordinate]
    diameter_mm: Length = Field(description="从主板上方沿轴线进入沉孔的工具回转包络直径")
    access: Literal["before_seating", "in_place"] = Field(description="只要求落座前可达，或要求落座后仍可达")


class PivotInstallation(Strict):
    basis: Label = Field(description="配板构型、周边、装入条件、工具包络和外部净距的依据")
    plate: FixedPart = Field(description="实际配板的 STEP 与落座姿态，相对主板坐标")
    neighbors: dict[Label, FixedPart] = Field(max_length=8, description="装拆期间保持不动的周边实体")
    sides: list[Literal["+X", "-X", "+Y", "-Y"]] = Field(min_length=1, max_length=4)
    clearance_mm: Length = Field(description="避开外部障碍的最小净距，不代替受控配合尺寸")
    head_min_mm: Length = Field(description="头高下界，用来核对工具可达深度")
    min_support_mm2: float = Field(strict=True, gt=0, le=1e9, allow_inf_nan=False)
    drivers: dict[Label, PivotDriver] = Field(min_length=1, max_length=8)
    search: PivotExtension | None = None
    base_tools: dict[Label, PivotBaseTool] = Field(default_factory=dict, max_length=16)
    include_step: bool = Field(default=False, description="另附落座态及登记邻件的多实体 STEP")

    @model_validator(mode="after")
    def distinct(self):
        if len(set(self.sides)) != len(self.sides) or "Base" in self.neighbors:
            raise ValueError("duplicate approach or reserved obstacle name")
        if len({v.center_mm for v in self.base_tools.values()}) != len(self.base_tools):
            raise ValueError("duplicate base tool position")
        if any(v.barrel_mm < v.tip_mm for v in self.drivers.values()):
            raise ValueError("driver envelope must include the tip")
        return self


class PivotJoint(Strict):
    source: RingFile
    pivot_mm: tuple[Coordinate, Coordinate]
    guide_basic_mm: Length = Field(description="与尺寸记录对应的主板模型孔径")
    installation: PivotInstallation | None = None
    reference: PivotReference | None = Field(default=None, description="可选同长同孔对照销，仅比较外圆和沉孔深度变化")
    recorded_screw: PivotRecord | None = Field(default=None, description="独立历史证据，不作为试装件")
    span_mm: tuple[Coordinate, Coordinate] = Field(description="主板通孔下口和上口的 Z 坐标，上面为安装面")
    guide_limits_mm: Limits = Field(description="实测对应主板孔的最终允许直径范围，不以 STEP 名义值代替")
    guide_axial_loss_mm: Length = Field(description="主板两孔口、板厚等相对 STEP 的额外轴向损失总上界")
    basis: Label = Field(description="说明主板、配板、紧固件、误差预算和各下限的依据及假设")
    socket: PivotSocket
    screw: PivotScrew
    diameter_pm_mm: Length
    diameter_grid_mm: Length
    length_pm_mm: Length
    head_depth_pm_mm: Length
    head_depth_grid_mm: Length
    chamfer_mm: Length = Field(description="两端外圆等大45度倒角")
    chamfer_max_mm: Length
    radial_error_mm: Length = Field(description="两孔与定位外圆的形位、温差及安装径向误差合计上界")
    min_radial_clearance_mm: Length
    max_center_motion_mm: Length = Field(description="两副间隙同向累加及误差引起的相对径向偏移上限")
    min_guide_land_mm: Length
    min_socket_land_mm: Length
    min_floor_mm: Length = Field(description="头部沉孔底余厚下限")
    min_wall_mm: Length = Field(description="定位件和配板量规的最小径向余壁")
    min_bottom_gap_mm: Length = Field(description="轴端缩进主板下表面的最小距离")
    side_lift_mm: Length = Field(description="定心件预装在配板后，水平送入时两安装面的可用垂直距离下限")
    lift_clearance_mm: Length
    options: dict[Label, PivotOption] = Field(min_length=1, max_length=32)
    trial_key: Label | None = None
    part_no: Label
    material: Label
    revision: Label

    @model_validator(mode="after")
    def validate_joint(self):
        s, b = self.socket, self.screw
        if any(lo > hi for lo, hi in (self.guide_limits_mm, s.limits_mm, b.head_diameter_mm)):
            raise ValueError("reversed pivot limits")
        if self.span_mm[0] >= self.span_mm[1] or self.chamfer_max_mm < self.chamfer_mm:
            raise ValueError("invalid guide span or edge loss")
        if (s.edge_loss_mm < s.chamfer_mm or s.depth_mm-s.depth_pm_mm <= s.edge_loss_mm
                or s.thickness_mm-s.thickness_pm_mm <= s.depth_mm+s.depth_pm_mm
                or min(s.limits_mm[0], s.diameter_mm) <= tapped_size(b.thread)[0]
                or s.coupon_diameter_mm <= max(s.diameter_mm, s.limits_mm[1])+2*s.chamfer_mm):
            raise ValueError("invalid socket or remaining thickness")
        if (s.thread != b.thread or abs(tapped_size(s.thread)[1]-s.pilot_mm) > 1e-5):
            raise ValueError("thread or coarse tap pilot mismatch")
        if self.installation and self.installation.head_min_mm > b.head_height_mm:
            raise ValueError("inconsistent driver head heights")
        if self.trial_key is not None and self.trial_key not in self.options:
            raise ValueError("unknown pivot trial")
        return self


def _n(v):
    return Fraction(str(v))


def _window(q):
    """Maximize the smaller reserve of running clearance and relative centre motion."""
    guide, socket = q.guide_limits_mm, q.socket.limits_mm
    error, pm, grid = map(_n, (q.radial_error_mm, q.diameter_pm_mm, q.diameter_grid_mm))
    lo = (_n(guide[1])+_n(socket[1]))/2+pm+error-_n(q.max_center_motion_mm)
    hi = _n(min(guide[0], socket[0]))-pm-2*(error+_n(q.min_radial_clearance_mm))
    first, last = max(1, -(-lo//grid)), hi//grid
    chosen = None
    if first <= last:
        # The play reserve grows by d, the limiting radial clearance falls by d/2.
        k = ((hi+2*lo)/3)//grid
        choices = [max(first, min(last, i))*grid for i in (k, k+1)]
        chosen = float(max(choices, key=lambda d: (min(d-lo, (hi-d)/2), -d)))
    return dict(center_interval_mm=[float(lo), float(hi)], grid_count=max(0, last-first+1),
                diameter_mm=chosen, basis="max_min_radial_reserve")


def _depth(q, opt):
    """Head recess and full engagement bound depth from below, floor and tip gap from above."""
    s, b = q.socket, q.screw
    tol = _n(q.head_depth_pm_mm)
    stack = tol + _n(q.length_pm_mm) + _n(b.length_pm_mm)
    delta = _n(opt.length_mm) - _n(opt.screw_length_mm)
    tap = _n(s.thickness_mm) - _n(s.thickness_pm_mm) - _n(s.depth_mm) - _n(s.depth_pm_mm)
    lo = max(_n(b.head_height_mm) + _n(b.min_head_recess_mm) + tol,
             delta + stack + _n(b.min_engagement_mm) + _n(b.thread_loss_mm))
    hi = min(_n(opt.length_mm) - _n(q.length_pm_mm) - tol - _n(q.min_floor_mm),
             tap + delta - stack - _n(b.min_tip_gap_mm))
    grid = _n(q.head_depth_grid_mm)
    first = -(-lo//grid)*grid
    depth = opt.head_depth_mm or (float(first) if first <= hi else None)
    return depth, [float(lo), float(hi)]


def _size(q, bore, opt, diameter):
    s, b = q.socket, q.screw
    a, z = q.guide_limits_mm
    c, d = s.limits_mm
    small, large = diameter-q.diameter_pm_mm, diameter+q.diameter_pm_mm
    socket_play = (d-small)/2
    movement = (z-small)/2+socket_play+q.radial_error_mm
    radial = [(low-large)/2-q.radial_error_mm for low in (a, c)]
    short, long = opt.length_mm-q.length_pm_mm, opt.length_mm+q.length_pm_mm
    shallow, deep = s.depth_mm-s.depth_pm_mm, s.depth_mm+s.depth_pm_mm
    projection = [short-deep, long-shallow]
    guide = min(bore["usable_length_mm"], projection[0]-q.chamfer_max_mm-bore["top_chamfer_mm"])
    guide -= q.guide_axial_loss_mm
    socket = shallow-s.edge_loss_mm-q.chamfer_max_mm
    bottom = q.span_mm[1]-q.span_mm[0]-q.guide_axial_loss_mm-projection[1]
    floor = [short-opt.head_depth_mm-q.head_depth_pm_mm, long-opt.head_depth_mm+q.head_depth_pm_mm]
    penetration = [opt.screw_length_mm-b.length_pm_mm-floor[1], opt.screw_length_mm+b.length_pm_mm-floor[0]]
    nominal = tapped_size(b.thread)[0]
    offset = b.hole_error_mm+max(0., socket_play)
    head = b.head_diameter_mm
    checks = {
        "guide_gap": (radial[0], q.min_radial_clearance_mm),
        "socket_gap": (radial[1], q.min_radial_clearance_mm),
        "guide_land": (guide, q.min_guide_land_mm),
        "socket_land": (socket, q.min_socket_land_mm),
        "bottom_gap": (bottom, q.min_bottom_gap_mm),
        "side_feed": (q.side_lift_mm-projection[1], q.lift_clearance_mm),
        "floor": (floor[0], q.min_floor_mm),
        "sleeve_wall": ((small-b.counterbore_mm-b.holes_pm_mm)/2-q.chamfer_max_mm-offset, q.min_wall_mm),
        "socket_wall": ((s.coupon_diameter_mm-d)/2-s.chamfer_mm-q.radial_error_mm, q.min_wall_mm),
        "screw_gap": ((b.bore_mm-b.holes_pm_mm-nominal)/2-offset, q.min_radial_clearance_mm),
        "head_gap": ((b.counterbore_mm-b.holes_pm_mm-head[1])/2-offset, q.min_radial_clearance_mm),
        "head_land": ((head[0]-b.bore_mm-b.holes_pm_mm)/2-offset, b.min_head_land_mm),
        "head_recess": (opt.head_depth_mm-q.head_depth_pm_mm-b.head_height_mm, b.min_head_recess_mm),
        "engagement": (penetration[0]-b.thread_loss_mm, b.min_engagement_mm),
        "tip_gap": (s.thickness_mm-s.thickness_pm_mm-deep-penetration[1], b.min_tip_gap_mm),
    }
    margins = {k: v-limit for k, (v, limit) in checks.items()}
    margins["center_motion"] = q.max_center_motion_mm-movement
    issues = [k for k, margin in margins.items() if margin < -1e-9]
    if diameter >= min(bore["diameter_mm"], s.diameter_mm):
        issues.append("nominal_model_clearance")
    return dict(diameter_mm=diameter, diameter_limits_mm=[small, large], projection_mm=projection,
                center_motion_upper_mm=movement, floor_mm=floor, penetration_mm=penetration,
                lower_mm={k: v for k, (v, _) in checks.items()}, margins_mm=margins, issues=issues)


@screening_only
def size_pivot(q, bore):
    if abs(q.guide_basic_mm - bore["diameter_mm"]) > 1e-5:
        raise ValueError("guide nominal diameter mismatch")
    history = None
    if record := q.recorded_screw:
        gap = q.socket.pilot_mm - tapped_size(record.thread)[0]
        history = dict(**record.model_dump(), thread_mismatch=record.thread != q.socket.thread,
                       pilot_minus_major_mm=round(gap, 8), smaller_than_pilot=gap > 1e-5,
                       configuration_verified=False, adopted=False)
    window = _window(q)
    candidates, eligible = {}, []
    for key, option in q.options.items():
        diameter = option.diameter_mm or window["diameter_mm"]
        depth, interval = _depth(q, option)
        issues = []
        if not diameter:
            issues.append("empty_diameter_window")
        if not depth:
            issues.append("empty_head_depth_window")
        if option.length_mm-q.length_pm_mm <= 2*q.chamfer_max_mm:
            issues.append("overlapping_chamfers")
        row = dict(issues=issues) if issues else _size(
            q, bore, option.model_copy(update={"head_depth_mm": depth}), diameter)
        if q.installation and "side_feed" in row["issues"]:
            # Only the preassembled lateral route requires this much lift.
            row["issues"].remove("side_feed")
            row["excluded_route"] = "preassembled_side"
        row.update(head_depth_mm=depth, head_depth_interval_mm=interval)
        candidates[key] = row
        if not row["issues"]:
            eligible.append(key)
    trial = q.trial_key or (eligible[0] if len(eligible) == 1 else None)
    return dict(status="hold", guide=bore, window=window, candidates=candidates, geometric_candidates=eligible,
                recorded_screw=history, basis=q.basis, source_sha256=q.source.sha256,
                trial_key=trial if trial in eligible else None, motion_authorized=False, grip_verified=False,
                pending=["drawing_revisions_and_tolerances", "finish_and_thermal_limits", "retention_and_strength",
                         "assembly_sequence", "installed_fastener", "lifting_and_interference", "native_readback"])
