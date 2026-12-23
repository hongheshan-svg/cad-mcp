"""通用计算方法：复用现有输入模型和函数，只加登记信息。run 的返回与对应旧工具一致。"""
from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field, WrapValidator, model_validator

from .. import calc, fixture_calc
from ..dovetail import DovetailFit, screen_dovetail
from ..ir.common import Strict
from ..joint_preload import JointPreload, screen_joint_preload
from ..linear_chain import LinearChain, plan_linear_chain
from ..mech.grip import Retention
from ..mount_play import MountPlay, screen_play
from ..pneumatic_screen import Active, Duty, screen_duties
from ..slot_layout import SlotLayout, plan_slot_layout
from ..spacer import SpacerRequest, plan_spacer
from ..station import StationBrief, StationProposal, plan_station
from ..thread_fit import ThreadFit, screen_thread_fit
from .model import Entry, Method


def _keep(value: Any, check: Any) -> Any:
    """校验通过后保留原值：计算书的 inputs 原样回显，整数不变成浮点。"""
    check(value)
    return value


def _num(**bounds: Any) -> Any:
    return Annotated[float, Field(strict=True, allow_inf_nan=False, **bounds), WrapValidator(_keep)]


Pos = _num(gt=0)
NonNeg = _num(ge=0)
Ratio = _num(gt=0, le=1)
Orientation = Literal["horizontal", "vertical"]


class CylinderInput(Strict):
    load_kg: Pos | None = Field(None, description="运动质量 kg，与 force_N 二选一")
    force_N: Pos | None = None
    orientation: Orientation = "horizontal"
    friction: NonNeg | None = Field(None, description="水平推动的摩擦系数，默认 0.1")
    pressure_MPa: Pos | None = Field(None, description="默认 0.5")
    load_rate: Ratio | None = Field(None, description="默认水平 0.7、垂直 0.5")
    direction: Literal["push", "pull"] = "push"
    stroke_mm: Pos | None = None
    speed_mm_s: Pos | None = None

    @model_validator(mode="after")
    def one_load(self):
        if (self.load_kg is None) == (self.force_N is None):
            raise ValueError("load_kg 与 force_N 必须且只能给一个")
        return self


class BoltInput(Strict):
    size: Literal["M3", "M4", "M5", "M6", "M8", "M10", "M12", "M16", "M20"]
    count: int = Field(strict=True, ge=1)
    grade: Literal["8.8", "10.9", "12.9"] = "8.8"
    tension_N: NonNeg | None = None
    shear_N: NonNeg | None = None
    friction: Pos | None = Field(None, description="默认 0.15")
    preload_ratio: _num(gt=0, lt=1) | None = Field(None, description="预紧力与屈服之比，默认 0.7")
    safety_factor: _num(ge=1) | None = Field(None, description="默认 1.5")


class _DriveInput(Strict):
    load_kg: Pos
    stroke_mm: Pos
    speed_mm_s: Pos
    orientation: Orientation = "horizontal"
    friction: NonNeg | None = Field(None, description="默认 0.01")
    accel_time_s: Pos | None = Field(None, description="默认 0.2")
    dwell_s: NonNeg | None = Field(None, description="默认 0.5")
    safety_factor: Pos | None = Field(None, description="默认 1.5")
    max_inertia_ratio: Pos | None = Field(None, description="默认 10")
    efficiency: Ratio | None = None


class ScrewDriveInput(_DriveInput):
    lead_mm: Pos | None = Field(None, description="不填按转速不超过 3000 rpm 选")
    screw_diameter_mm: Pos | None = Field(None, description="默认 16")
    screw_length_mm: Pos | None = Field(None, description="默认行程加 100")


class BeltDriveInput(_DriveInput):
    pulley_pd_mm: Pos | None = Field(None, description="带轮节径，默认 30")
    pulley_kg: NonNeg | None = Field(None, description="每只带轮质量，默认 0.15")
    belt_kg: NonNeg | None = Field(None, description="默认 0.2")


class PneumaticDutiesInput(Strict):
    active: Active = Field(description="启用实例名到型号")
    duties: list[Duty]


class StationPlanInput(Strict):
    brief: StationBrief
    proposal: StationProposal
    baseline: StationBrief | None = None


class TwoPinInput(Strict):
    """一面两销：工件两孔直径偏差与中心距公差 → 销的极限偏差和装入校核。"""
    hole1_mm: Pos
    hole1_upper: _num()
    hole1_lower: _num()
    hole2_mm: Pos
    hole2_upper: _num()
    hole2_lower: _num()
    pitch_mm: Pos
    pitch_pm_mm: Pos
    fixture_pm_mm: NonNeg | None = Field(None, description="夹具中心距偏差 ±，默认工件的 1/3（经验值）")
    land_mm: NonNeg | None = Field(None, description="削边销刃带弦宽 b，默认按孔径查削边销尺寸表")
    round_fit: Literal["g6", "f7"] | None = None


class ClampForceInput(Strict):
    """切向工艺力靠摩擦抵抗时的单个压板夹紧力。摩擦系数和安全系数都是假设值，须确认。"""
    process_force_N: Pos = Field(description="作用在工件上、平行于定位面的最大工艺力")
    clamps: int = Field(strict=True, ge=1)
    friction_support: NonNeg = Field(description="工件与支承面摩擦系数（假设值，须确认）")
    friction_pad: NonNeg = Field(description="工件与压块摩擦系数（假设值，须确认）")
    safety_factor: _num(ge=1.5, le=4) | None = Field(None, description="默认 2.5")


class GuidedUnitInput(Strict):
    """双导杆铜套导向单元全伸出位置的载荷校核。摩擦系数、加速时间是假设值，须确认。"""
    orientation: Literal["horizontal", "vertical_up"]
    payload_kg: NonNeg
    carried_kg: NonNeg = Field(description="推板质量")
    rod_kg: NonNeg = Field(description="两根导杆质量")
    cg_ahead_mm: NonNeg = Field(description="负载重心在推板前面以外的距离")
    cg_offset_mm: NonNeg = Field(description="负载重心偏离两杆中心线的距离")
    pitch_mm: Pos = Field(description="两导杆中心距")
    gap_mm: NonNeg = Field(description="缩回时推板后面到导套前端面的距离")
    stroke_mm: Pos
    plate_mm: Pos = Field(description="推板厚")
    rod_d_mm: Pos
    bush_mm: Pos = Field(description="导套长")
    bush_clearance_mm: NonNeg = Field(description="导杆与导套的最大直径间隙（孔上偏差 − 轴下偏差）")
    friction: Pos = Field(description="导套摩擦系数（假设值）")
    process_force_N: NonNeg
    speed_mm_s: Pos
    accel_time_s: Pos = Field(description="加速时间（假设值）")


class GripperGripInput(Strict):
    """平行气爪外夹的夹持力与手指校核。夹持力取样本值，摩擦系数和安全系数是假设值，须确认。"""
    part_mass_kg: Pos
    accel_m_s2: NonNeg
    friction: Pos = Field(le=1, description="手指与工件摩擦系数（假设值）")
    safety_factor: Pos
    cg_offset_mm: NonNeg = Field(description="工件重心偏离夹持轴线")
    grip_length_mm: Pos = Field(description="接触面中心高出爪顶面")
    pad_height_mm: Pos
    pad_width_mm: Pos
    jaw_force_N: Pos = Field(description="样本单指力（本气压、本夹持点长度）")
    finger_thickness_mm: Pos
    finger_width_mm: Pos
    jaw_force_max_N: Pos | None = Field(None, description="最高气压下单指力，给出则手指强度和爪根力矩按它算")
    retention: Retention | None = Field(None, description="失压/断电后的保持校核")


def _gripper(r: GripperGripInput) -> dict[str, Any]:
    base = r.model_dump(exclude={"jaw_force_max_N", "retention"})
    out: dict[str, Any] = fixture_calc.gripper_grip(**base)
    if r.jaw_force_max_N is None and r.retention is None:
        return out
    if r.jaw_force_max_N is not None:
        if r.jaw_force_max_N < r.jaw_force_N:
            raise ValueError("jaw_force_max_N 不得小于 jaw_force_N")
        strong = fixture_calc.gripper_grip(**dict(base, jaw_force_N=r.jaw_force_max_N))
        for key in ("jaw_moment_Nm", "finger_stress_MPa", "finger_deflection_mm"):
            out[key] = strong[key]
    if (held := r.retention) is not None:
        use = None
        if held.residual_jaw_force_N:
            use = fixture_calc.gripper_grip(**dict(base, jaw_force_N=held.residual_jaw_force_N,
                                                   accel_m_s2=held.stop_accel_m_s2))["combined_utilization"]
        time_ok = held.guaranteed_hold_s >= held.required_hold_s
        out["retention"] = dict(combined_utilization=use, time_ok=time_ok,
                                holds=use is not None and use <= 1 and time_ok)
    out["assumptions"] = ["残余力和保持时间取调用方给的下界"] if r.retention else ["手指按最大单指力"]
    out["not_covered"] = ["泄漏随时间衰减的曲线", "沿夹持方向的惯性力"]
    return out


def _calc(kind: str):
    # 只传调用方给过的键：计算书区分“未给”和默认值。
    return lambda r: calc.run(kind, r.model_dump(exclude_unset=True, exclude_none=True))


def _ok(fn):
    return lambda r: {"ok": True, **fn(r)}


def _method(name: str, title: str, summary: str, model: type, run, example: dict[str, Any], *,
            source: str, functions: tuple[str, ...], tags: tuple[str, ...], stages: tuple[str, ...]) -> Method:
    entry = Entry(id=f"method/{name}", title=title, summary=summary, source=f"src/cadmcp/{source}",
                  functions=list(functions), tags=list(tags), stages=list(stages))
    return Method(entry=entry, input_model=model, run=run, example=example)


def _dim(nominal: float, lower: float = 0, upper: float = 0) -> dict[str, Any]:
    return dict(nominal=nominal, upper=upper, lower=lower)


def _spacer_example() -> dict[str, Any]:
    basis = "合成测量支架，单价仅供相对比较"
    option = dict(source=basis, outer_pm_mm=0.1, bore_pm_mm=0.1, length_pm_mm=0.05, max_length_mm=55,
                  edge_loss_mm=0.3, manufacturing_rank=1, installation_rank=1)
    return dict(project="Demo", revision="R1", model="Sleeve", part_no="TRY-01", title="支架隔套", quantity=2,
                material="45#", density_kg_m3=7850, surface_treatment="无", basis=basis, target_mm=60,
                target_pm_mm=0.15, stack_mm=14, stack_pm_mm=0.08, shaft_max_mm=8, offset_max_mm=0.1,
                min_clearance_mm=0.25, envelope_diameter_mm=26, seat_opening_max_mm=9.8, seat_outer_min_mm=26,
                min_support_mm2=250, min_wall_mm=3,
                options=[dict(option, code="Light", outer_mm=22, bore_mm=9, unit_cost=6),
                         dict(option, code="Wide", outer_mm=24, bore_mm=9, unit_cost=8)])


def _slot_example() -> dict[str, Any]:
    return dict(basis="四根平行圆销固定，板沿 Y 平移，仅供试算", plate_mm=[96, 100],
                rods=[dict(at_mm=[x, y], diameter_max_mm=6) for x in (-27, 27) for y in (-17, 23)],
                axis="y", moving="plate", travel_mm=[-6, 12],
                tools=[dict(width_mm=6.6, setup_cost=5, cost_per_mm=1),
                       dict(width_mm=7, setup_cost=14, cost_per_mm=1)],
                pitch_step_mm=0.5, pitch_error_mm=0.1, width_error_mm=0.1, rod_location_mm=0.05,
                slot_location_mm=0.05, gap_mm=0.1, web_mm=5)


def _station_example() -> dict[str, Any]:
    component = dict(configuration="Default", basis="示例清单")
    return dict(
        brief=dict(project="Demo", station="S1", revision="1", configuration="Run", scope_source="示例要求",
                   input_state="已上料", output_state="已检测", safe_stop="停止", safe_stop_source="示例评审",
                   cycle_limit_s=1.0, cycle_source="示例节拍",
                   components=[dict(component, occurrence="Gauge", model="Meter", role="buy")],
                   actions=[dict(id="measure", objective="测量", source="示例时序", resources=["Gauge"])]),
        proposal=dict(plans=[dict(action="measure", duration_s=0.2, timing_source="示例时间",
                                  verification="示例检查")]))


def _thread_example() -> dict[str, Any]:
    shared = dict(diameter_mm=16, pitch_mm=1.5, starts=1, hand="right")
    return dict(external=dict(shared, part_no="P1", basis="外螺纹图", full_form_mm=[0.8, 8]),
                internal=dict(shared, part_no="R1", basis="内螺纹图", full_form_mm=[1.5, 6], specified_mate="P1"),
                placement_basis="装配图", insertion_mm=[6.3, 6.8], stop_depth_mm=7.4, required_overlap_mm=4,
                stop_reserve_mm=0.6, flats_mm=[9, 17], jaw_width_mm=8, jaw_clearance_mm=0.8)


def _joint_example() -> dict[str, Any]:
    site = dict(plate="Jaw", tap="Bed", inward=[0, 0, -1], drill_diameter_mm=5, drill_depth_mm=15,
                clearance_diameter_mm=6.6, web_mm=9.4, seat_diameter_mm=11, seat_depth_mm=8.6)
    joint = dict(basis="示例", prefix="Demo", gauge_material="S45C", gauge_density_kg_m3=7850,
                 sites=[dict(site, entry_mm=[x, 0, 0]) for x in (0, 50)], tap_type="through", thread_depth_mm=15,
                 thread_depth_error_mm=0.1, pilot_depth_error_mm=0.1, grip_error_mm=0.1, tap_entry_loss_mm=1,
                 tap_end_loss_mm=1, major_mm=6, pitch_mm=1, head_diameter_mm=10, head_height_mm=6,
                 radial_allowance_mm=0.1, recess_allowance_mm=0.1, min_tip_reserve_mm=0.5, min_overlap_mm=6,
                 options=[dict(code="M6x20", length_mm=20, length_error_mm=0.2, full_start_mm=1,
                               tip_loss_mm=1, unit_cost=2)])
    return dict(joint=joint, evidence="trial", basis="单钉载荷，已含系数", residual_min_N=200,
                loads=[dict(case="pull", opening_N=800, transverse_N=20)],
                processes=[dict(name="baseline", screw_code="M6x20", basis="示例数据", retention_status="supported",
                                retention_basis="示例", installed_min_N=2400, installed_max_N=3000,
                                loss_max_N=400, gain_max_N=100, friction_min=0.2, screw_allowable_N=5000,
                                thread_allowable_N=4200, required_overlap_mm=6, seat_allowable_N=4000,
                                process_cost=3)])


METHODS: list[Method] = [
    _method("calc-cylinder", "气缸缸径计算", "按负载、气压和负载率选气缸缸径，给出公式过程与推拉出力。",
            CylinderInput, _calc("cylinder"),
            dict(load_kg=12, orientation="vertical", stroke_mm=100),
            source="calc.py", functions=("push", "lift"), tags=("气缸", "缸径", "气动", "cylinder"),
            stages=("concept", "detail")),
    _method("calc-bolt", "螺栓组校核", "粗牙螺栓组按均载单摩擦面初筛预紧、拉力余量与摩擦抗滑。",
            BoltInput, _calc("bolt"),
            dict(size="M6", count=4, grade="8.8", tension_N=2000, shear_N=500),
            source="calc.py", functions=("fasten",), tags=("螺栓", "紧固", "校核", "bolt"),
            stages=("detail", "review")),
    _method("calc-screw-drive", "伺服丝杠选型", "伺服电机加滚珠丝杠：转速、转矩、惯量比和危险转速初算。",
            ScrewDriveInput, _calc("screw_drive"),
            dict(load_kg=10, stroke_mm=300, speed_mm_s=200),
            source="calc.py", functions=("position", "feed"), tags=("伺服", "丝杠", "电机", "servo"),
            stages=("concept", "detail")),
    _method("calc-belt-drive", "伺服同步带选型", "伺服电机加同步带直线模组：转速、转矩和惯量比初算。",
            BeltDriveInput, _calc("belt_drive"),
            dict(load_kg=5, stroke_mm=600, speed_mm_s=500),
            source="calc.py", functions=("position", "feed"), tags=("伺服", "同步带", "电机", "belt"),
            stages=("concept", "detail")),
    _method("spacer-select", "直通隔套筛选", "按轴向尺寸链和同轴圆形支承条件筛选直通隔套并生成试画任务。",
            SpacerRequest, _ok(plan_spacer), _spacer_example(),
            source="spacer.py", functions=("support", "space"), tags=("隔套", "尺寸链", "支承", "spacer"),
            stages=("detail",)),
    _method("slot-layout", "平行通槽试排", "由杆位和目标行程试排矩形板上一组平行通槽，核净隙与余壁。",
            SlotLayout, plan_slot_layout, _slot_example(),
            source="slot_layout.py", functions=("adjust", "guide"), tags=("长槽", "调节", "行程", "slot"),
            stages=("concept", "detail")),
    _method("dovetail-clearance", "燕尾副间隙预筛", "对称燕尾副共肩贴合截面按极限偏差核槽底、颈宽与斜面间隙。",
            DovetailFit, screen_dovetail,
            dict(tongue=dict(basis="燕尾榫图", neck_width_mm=_dim(40, -0.05, -0.03), depth_mm=_dim(10, -0.05, -0.02),
                             straight_mm=_dim(5, 0.02, 0.05), included_deg=_dim(90)),
                 groove=dict(basis="燕尾槽图", neck_width_mm=_dim(40, 0.03, 0.05), depth_mm=_dim(10, 0.03, 0.05),
                             straight_mm=_dim(5), included_deg=_dim(90)),
                 offset_max_mm=0.01, required_side_mm=0.02, required_bottom_mm=0.05),
            source="dovetail.py", functions=("guide", "locate"), tags=("燕尾", "导向", "公差", "dovetail"),
            stages=("detail", "review")),
    _method("pneumatic-duties", "气缸工况逐实例核对", "按启用清单逐实例核双作用气缸推力、拉力和行程，不选型。",
            PneumaticDutiesInput, _ok(lambda r: screen_duties(r.active, r.duties)),
            dict(active={"Station/Drive": "Test"},
                 duties=[dict(model="Test", occurrence="Station/Drive", geometry_source="样本几何",
                              duty_source="样本工况", push_area_mm2=310, pull_area_mm2=260, supply_min_MPa=0.5,
                              exhaust_max_MPa=0.06, push_loss_N=8, pull_loss_N=6, required_push_N=110,
                              required_pull_N=90, usable_stroke_mm=160, required_stroke_mm=148)]),
            source="pneumatic_screen.py", functions=("push", "clamp"), tags=("气缸", "工况", "推力", "pneumatic"),
            stages=("detail", "review")),
    _method("station-plan", "工位动作与出图任务拆分", "把工位要求和设计建议拆为动作顺序、工况比选与去重出图任务。",
            StationPlanInput, _ok(lambda r: plan_station(r.brief, r.proposal, r.baseline)), _station_example(),
            source="station.py", functions=("plan",), tags=("工位", "节拍", "动作", "station"),
            stages=("stations", "concept", "review")),
    _method("linear-chain", "直线尺寸链核对", "核对共线总尺寸与各分段的极限尺寸，含 GB/T 1804 未注公差。",
            LinearChain, plan_linear_chain,
            dict(basis="零件图", grade_1804_2000="m", total=dict(name="plate", nominal_mm=14, mode="general"),
                 segments=[dict(name="depth", nominal_mm=8.5, mode="general"),
                           dict(name="web", nominal_mm=5.5, mode="general")]),
            source="linear_chain.py", functions=("dimension",), tags=("尺寸链", "公差", "封闭环", "tolerance"),
            stages=("detail", "review")),
    _method("joint-preload", "沉孔螺钉连接预紧筛选", "结合沉孔几何、单钉载荷和预紧上下界筛选同一连接的紧固工艺。",
            JointPreload, screen_joint_preload, _joint_example(),
            source="joint_preload.py", functions=("fasten",), tags=("螺钉", "预紧", "防松", "沉孔"),
            stages=("detail", "review")),
    _method("thread-fit", "内外螺纹配作核对", "核对内外螺纹规格一致性、啮合长度、止挡余量与扳手轴向空间。",
            ThreadFit, screen_thread_fit, _thread_example(),
            source="thread_fit.py", functions=("fasten", "connect"), tags=("螺纹", "啮合", "接头", "thread"),
            stages=("detail", "review")),
    _method("mount-play", "多孔安装间隙偏移", "按孔杆极限与轴心误差估算两处以上圆孔定位的装入余量和偏移。",
            MountPlay, screen_play,
            dict(fit=dict(basis="合成光杆", hole_mm=[3.4, 3.44], body_mm=[2.96, 3], hole_center_mm=0.01,
                          body_center_mm=0.01, point_error_mm=0.02, assembly_margin_mm=0.08, max_offset_mm=0.96,
                          max_refit_mm=1.92),
                 sites_xy_mm=[[-10, 0], [10, 0]], points_xy_mm=[[0, 33]]),
            source="mount_play.py", functions=("locate", "fasten"), tags=("定位", "间隙", "重复定位", "安装孔"),
            stages=("detail", "review")),
    _method("two-pin-locating", "一面两销装入校核", "按两孔直径偏差与中心距公差反算圆柱销、削边销极限偏差，核能否装入与转角误差。推导：需补偿量 e=δ工件+δ夹具−X1min/2；削边销刃带端点 (b/2,y) 沿连心线偏移 e 后仍在最小孔内，即 (b/2+e)²+y²≤(D2min/2)²、y²=(d2/2)²−(b/2)²，得 d2max=2√((D2min/2)²−e²−e·b)；转角 θ=atan((X1max+X2max)/(2L))。",
            TwoPinInput, _ok(lambda r: fixture_calc.two_pin(**r.model_dump(exclude_none=True))),
            dict(hole1_mm=10, hole1_upper=0.015, hole1_lower=0, hole2_mm=10, hole2_upper=0.015, hole2_lower=0,
                 pitch_mm=120, pitch_pm_mm=0.1),
            source="fixture_calc.py", functions=("locate",), tags=("定位", "一面两销", "削边销", "夹具"),
            stages=("concept", "detail")),
    _method("clamp-force", "摩擦夹紧力估算", "切向工艺力只靠摩擦抵抗时，按安全系数和两面摩擦系数估算每个压板的夹紧力。",
            ClampForceInput, _ok(lambda r: fixture_calc.clamp_force(**r.model_dump(exclude_none=True))),
            dict(process_force_N=400, clamps=2, friction_support=0.15, friction_pad=0.15),
            source="fixture_calc.py", functions=("clamp",), tags=("夹紧力", "摩擦", "压板", "夹具"),
            stages=("concept", "detail")),
    _method("guided-unit", "双导杆导向单元载荷校核",
            "全伸出位置的导套反力、末端下垂（间隙+变形）与应力、比压与 pv、气缸推拉力、到位动能；梁与静力学基本式："
            "水平时等效外伸 a=M/F，反力 F(a+L)/L，弹性下垂 F·a²(a+L)/(3EI) 外推到推板前面，加间隙项 c(1/2+p/L)；竖直时偏心力矩两杆分担。",
            GuidedUnitInput, _ok(lambda r: fixture_calc.guided_unit_loads(**r.model_dump())),
            dict(orientation="horizontal", payload_kg=3, carried_kg=0.3, rod_kg=0.15, cg_ahead_mm=30,
                 cg_offset_mm=20, pitch_mm=80, gap_mm=11, stroke_mm=50, plate_mm=20, rod_d_mm=12, bush_mm=24,
                 bush_clearance_mm=0.035, friction=0.2, process_force_N=50, speed_mm_s=200, accel_time_s=0.1),
            source="fixture_calc.py", functions=("guide",), tags=("导向", "导柱", "导套", "气缸", "搬运"),
            stages=("concept", "detail")),
    _method("gripper-grip", "气爪夹持力与手指校核",
            "需要单指力 S·m(g+a)/(2μ)，偏载扭矩由两接触面扭转摩擦 (2/3)μNR 承受；两者按利用率线性叠加 ≤1（偏保守）；手指按悬臂梁 σ=6FL/(bt²)、"
            "δ=FL³/(3EI)，爪根力矩 F·L。可另核失压保持。",
            GripperGripInput, _ok(_gripper),
            dict(part_mass_kg=0.2, accel_m_s2=5, friction=0.2, safety_factor=4, cg_offset_mm=5, grip_length_mm=35,
                 pad_height_mm=10, pad_width_mm=24, jaw_force_N=40, finger_thickness_mm=4, finger_width_mm=24),
            source="fixture_calc.py", functions=("grip",), tags=("气爪", "夹持力", "手指", "抓取", "断气保持", "掉件"),
            stages=("concept", "detail")),
]

_BY_ID = {m.entry.id: m for m in METHODS}


def entries() -> list[Entry]:
    return [m.entry for m in METHODS]


def methods() -> list[Method]:
    return list(METHODS)


def read(entry_id: str) -> dict[str, Any]:
    m = _BY_ID[entry_id]
    return {"input_schema": m.schema(), "example": m.example, "effect": m.effect}
