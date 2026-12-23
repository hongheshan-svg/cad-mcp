"""从个案工具里提炼出的通用方法：输入只用产品几何、工艺量和选型参数。"""
from __future__ import annotations

from typing import Any

from pydantic import model_validator

from ..assembly_order import Fastening, Join, plan_order
from ..guided_axis import GuidedAxis, plan_guided_axis
from ..ir.common import Strict
from ..linear_clearance import LinearSweep, plan_linear_clearance
from ..mech.choice import OptionCompare, option_compare
from ..mech.common import Text, noted
from ..mech.fasten import BoltGroup, ScrewLength, bolt_group, screw_length
from ..mech.grip import JawContactInput, jaw_contact
from ..mech.motion import RotaryDriveInput, SlideDriveInput, TaktBuffer, rotary_drive, slide_drive, takt_buffer
from ..mech.space import (DrillLimits, FittingSpacing, VariantSupports, WrenchSwing, drill_limits, fitting_spacing,
                          variant_supports, wrench_swing)
from ..mount_search import MountSearch, search_mounting_poses
from ..rotary_clearance import RotarySweep, plan_rotary_clearance
from ..service_route import ServiceRoute, plan_service_route
from ..damper_duty import DamperDuty, screen_damper_duty
from ..slot_pattern_motion import SlotPatternMotion, plan_slot_pattern_motion
from ..socket_access import SocketAccess, plan_socket_access
from ..support_envelope import SupportCheck, support_envelope
from .methods import _method
from .model import Entry, Method

Box = list[float]


class AssemblyOrder(Strict):
    basis: Text
    components: dict[Text, Box]
    joins: list[Join]
    fastenings: list[Fastening]


class DamperInput(DamperDuty):
    """缓冲器核算：工况量全部必填；assisting_force_N 填执行元件最大出力。"""

    @model_validator(mode="after")
    def complete(self):
        need = ["duty_source", "direction", "moving_mass_kg", "impact_speed_m_s", "assisting_force_N",
                "compression_mm", "impacts_per_hour"]
        if self.direction == "down":
            need.append("gravity_m_s2")
        missing = [k for k in need if getattr(self, k) is None]
        if not self.candidates:
            missing.append("candidates")
        if missing:
            raise ValueError("缺少关键输入：" + "、".join(missing))
        return self


def _wrap(fn, assumptions: list[str], not_covered: list[str]):
    return lambda r: noted(fn(r), assumptions, not_covered)


def _build(name, title, summary, model, run, example, source, functions, tags, stages=("concept", "detail")) -> Method:
    return _method(name, title, summary, model, run, example, source=source, functions=functions, tags=tags,
                   stages=stages)


_STEEL = dict(jaw_E_GPa=206, jaw_poisson=0.3, part_E_GPa=69, part_poisson=0.33, allowable_MPa=150,
              allowable_basis="合成许用值")

METHODS: list[Method] = [
    _build("takt-buffer", "节拍缓存与补料装载量", "按最快节拍、补料间隔和可用率算断料前须装入的件数与料仓容积。",
           TaktBuffer, takt_buffer,
           dict(basis="合成节拍", cycle_s=6, pieces_per_cycle=2, autonomy_s=3600, usable_fraction=0.9,
                residual_pieces=20, piece_volume_mm3=800, fill_fraction=0.5),
           "mech/motion.py", ("feed", "buffer"), ("缓存", "节拍", "料仓", "补料", "上料"), ("stations", "concept")),
    _build("jaw-contact", "钳口接触与夹持力",
           "V 形或平口钳口：接触点位置、按最小夹持力核摩擦保持、按最大夹持力核接触压力（赫兹），可核失压保持。",
           JawContactInput, jaw_contact,
           dict(basis="合成光轴", shape="cylinder", jaws="v_v", diameter_min_mm=19.9, diameter_max_mm=20.1,
                v_angle_deg=90, v_face_half_width_mm=12, jaw_tip_gap_mm=1, load_clearance_mm=1,
                gripper_stroke_per_jaw_mm=4, edge_margin_mm=1, contact_length_mm=20,
                jaw_force_min_N=80, jaw_force_max_N=120, part_mass_kg=0.5, accel_m_s2=5, torque_Nmm=50,
                friction=0.15, friction_basis="合成", safety_factor=2, safety_basis="合成", contact=_STEEL),
           "mech/grip.py", ("grip", "clamp", "locate"), ("钳口", "夹爪", "V形块", "接触", "夹持")),
    _build("linear-sweep", "直线行程干涉扫掠", "长方体包络沿单轴平移全行程的连续间隙检查，可试移一个挡件。",
           LinearSweep, _wrap(lambda r: plan_linear_clearance(r.model_dump()),
                              ["零件用轴向长方体包络", "纯平移、无变形"], ["包络内部的真实形状", "线缆与软管"]),
           dict(basis="合成行程", axis="X", limits_mm=[0, 50], zero_boxes_mm={"slide": [0, 10, 0, 10, 0, 10],
                                                                        "stop": [80, 90, 0, 10, 0, 10]},
                moving=["slide"], stationary=["stop"]),
           "linear_clearance.py", ("guide", "space"), ("干涉", "直线", "行程", "扫掠", "间隙"), ("detail", "review")),
    _build("rotary-sweep", "回转扫掠干涉", "长方体包络绕轴回转全角度范围的连续间隙检查，给出相碰角度区间。",
           RotarySweep, _wrap(plan_rotary_clearance, ["零件用轴向长方体包络", "刚体纯回转"],
                              ["包络内部的真实形状", "线缆缠绕", "多组绕平行轴各自独立摆动的组合"]),
           dict(basis="合成摆臂", axis="Z", origin_mm=[0, 0, 0], start_deg=0, end_deg=90,
                moving={"Link": [0, 100, -4, 4, 0, 5]}, stationary={"Stop": [200, 210, 0, 10, 0, 5]},
                clearance_mm=0.5),
           "rotary_clearance.py", ("rotate", "space"), ("干涉", "回转", "旋转", "摆动", "扫掠"), ("detail", "review")),
    _build("service-path", "维护抽出路径核对", "子装配按给定分段平移路线能否抽出，并核静止时外部作业圆柱空间。",
           ServiceRoute, _wrap(plan_service_route, ["零件用长方体包络", "逐段沿单一坐标轴平移"],
                               ["转动抽出", "人员姿态与重量搬运", "自动搜索路线（本方法只核对给定路线）"]),
           dict(basis="合成盖板", components={"cover": [0, 10, 0, 10, 1, 6], "base": [0, 10, 0, 10, -5, 0]},
                moving=["cover"], unconfirmed=[],
                spaces=[dict(owner="cover", origin_mm=[5, 5, 6], outward="+Z", radius_mm=5, reach_mm=50,
                             extra_mm=0)],
                paths=[dict(name="up", steps_mm=[[0, 0, 30]], cost=1)]),
           "service_route.py", ("maintain", "space"), ("维护", "拆卸", "抽出", "检修", "路径"), ("detail", "review")),
    _build("tool-access", "内六角工具通道核对", "沉孔螺钉的内六角扳手能否沿轴向穿过各层插入并退出，可试多款工具。",
           SocketAccess, _wrap(plan_socket_access, ["工具沿螺钉轴线直进直出", "各层用保证通径与偏心上界"],
                               ["手柄摆动空间（用 method/wrench-swing）", "倾斜插入", "套筒台阶外形对邻件的全长扫掠"]),
           dict(basis="合成沉孔", socket_flats_min_mm=5.03, straight_start_mm=0, straight_end_mm=4, insertion_mm=3.5,
                depth_error_mm=0.1, engagement_min_mm=2.5, bottom_gap_mm=0.2, centering_mm=0.02, phase_error_deg=0,
                passage_gap_mm=0.2, withdrawal_mm=20, preassembly_excludes=[],
                layers=[dict(owner="plate", span_mm=[0, 8], bore_min_mm=11, offset_max_mm=0.1)],
                drivers=[dict(code="L5", flats_max_mm=4.9, straight_mm=30, cost=1,
                              tail=[dict(length_mm=50, diameter_max_mm=6)])]),
           "socket_access.py", ("fasten", "space"), ("扳手", "工具", "内六角", "通道", "沉孔"), ("detail", "review")),
    _build("wrench-swing", "扳手摆角空间", "扳手平面内按圆形障碍算手柄可摆的自由角，判断能否分步拧动。",
           WrenchSwing, wrench_swing,
           dict(basis="合成布局", handle_length_mm=100, handle_width_mm=10, head_radius_mm=8, clearance_mm=1,
                step_deg=30, step_basis="12 角梅花扳手", obstacles=[dict(name="boss", center_mm=[50, 0],
                                                                    radius_mm=5)]),
           "mech/space.py", ("fasten", "space"), ("扳手", "摆角", "拧紧", "操作空间")),
    _build("screw-length", "盲孔螺钉长度选择", "按座面厚度、螺纹深度和底孔深度的极限偏差，从候选长度里选旋入量够且不顶底的。",
           ScrewLength, screw_length,
           dict(basis="合成接头", grip=dict(nominal_mm=10, lower_mm=-0.1, upper_mm=0.1),
                thread_depth=dict(nominal_mm=12, lower_mm=0, upper_mm=1),
                pilot_depth=dict(nominal_mm=15, lower_mm=0, upper_mm=1), min_engagement_mm=6,
                engagement_basis="合成", min_thread_margin_mm=0.5,
                candidates=[dict(length=dict(nominal_mm=v, lower_mm=-0.3, upper_mm=0.3)) for v in (16, 20, 25)]),
           "mech/fasten.py", ("fasten",), ("螺钉", "长度", "旋合", "旋入深度", "盲孔")),
    _build("bolt-group", "螺栓组偏载与惯性载荷分配", "刚性法兰多钉按外力、力偶、重力、加速度和转动分配每钉拉力与剪力包络。",
           BoltGroup, bolt_group,
           dict(basis="合成法兰", points_mm=[[x, y, 0] for x in (-40, 40) for y in (-30, 30)], outward=[0, 0, 1],
                parts=[dict(name="arm", center_mm=[60, 0, 40], mass_kg=3, inertia_bound_kg_m2=0.01)],
                states=[dict(case="move", design_factor=1.5, gravity_m_s2=[0, 0, -9.81],
                             base_acceleration_m_s2=[5, 0, 0])],
                design_factor_basis="合成"),
           "mech/fasten.py", ("fasten",), ("螺栓组", "偏载", "倾覆", "受力分配", "螺钉受力"), ("detail", "review")),
    _build("slot-adjust", "多长槽联动调节行程", "多根杆穿多条长槽时，按位置误差和边界求沿给定方向的共同可调行程。",
           SlotPatternMotion, _wrap(plan_slot_pattern_motion, ["板只平移不转动", "各槽误差独立取最不利"],
                                    ["板的转动与卡滞", "锁紧力与防滑", "由目标行程反算长槽尺寸和板外形"]),
           dict(basis="合成调节板", directions=[[1, 0]],
                slots=[dict(name="A", angle_deg=0, width_min_mm=6.6, pitch_min_mm=10, rod_max_mm=6,
                            rod_minus_slot_mm=[0, 0], position_error_mm=0.05, clearance_mm=0.05)]),
           "slot_pattern_motion.py", ("adjust",), ("长槽", "调节", "腰形孔", "行程")),
    _build("hole-pattern-pose", "孔位匹配安装姿态", "用两个基准孔求安装件在底板上的可行平面姿态，并核全部座孔能否对上轴。",
           MountSearch, _wrap(search_mounting_poses, ["只在安装平面内平移和转动", "孔、槽与轴取名义尺寸"],
                              ["翻面安装", "制造公差下的装入（用 method/mount-play）", "防装反销键的设计"]),
           dict(basis="合成接口", datums=["a", "b"],
                seats=[dict(id="a", group="pin", xy_mm=[0, 0], width_mm=6),
                       dict(id="b", group="pin", xy_mm=[40, 0], width_mm=6)],
                axes=[dict(id="p", group="pin", xy_mm=[100, 0], diameter_mm=5.9),
                      dict(id="q", group="pin", xy_mm=[100, 40], diameter_mm=5.9)]),
           "mount_search.py", ("locate",), ("孔位", "安装姿态", "匹配", "互换", "安装孔"), ("detail", "review")),
    _build("rotary-drive", "回转驱动力矩", "由部件质量与质心算转动惯量、最不利偏载重力矩和峰值力矩。",
           RotaryDriveInput, rotary_drive,
           dict(basis="合成转台", parts=[dict(name="table", mass_kg=4, center_mm=[0, 0], own_inertia_kg_m2=0.02,
                                        optional=False),
                                   dict(name="work", mass_kg=1, center_mm=[120, 0], own_inertia_kg_m2=0.001,
                                        optional=True)],
                drive_inertia_kg_m2=0.001, axis_tilt_deg=0, angle_deg=90, move_time_s=0.6, law="cycloidal",
                external_torque_Nm=0, friction_torque_Nm=0.5, safety_factor=1.5, safety_basis="合成"),
           "mech/motion.py", ("rotate", "index"), ("转台", "回转", "分度", "力矩", "摆缸", "电机")),
    _build("slide-drive", "直线驱动推力与气缸核对", "质量、加速度、倾角、摩擦和偏载求伸缩与制动推力，按最低气压核气缸。",
           SlideDriveInput, slide_drive,
           dict(basis="合成滑台", moving_mass_kg=10, incline_deg=0, stroke_mm=200, move_time_s=0.8,
                law="trapezoidal_thirds", friction=0.02, friction_basis="合成", drag_N=5, offset_load_normal_N=0,
                process_force_N=20, safety_factor=1.5, safety_basis="合成",
                cylinder=dict(bore_mm=32, rod_mm=12, pressure_min_MPa=0.4, pressure_max_MPa=0.6, efficiency=0.7,
                              efficiency_basis="合成")),
           "mech/motion.py", ("push", "guide"), ("直线", "推力", "气缸", "滑台", "驱动")),
    _build("damper-duty", "缓冲器工况核算", "动能加推进功、等效质量和每小时吸能，逐型号与调用方给的额定值比较。",
           DamperInput, _wrap(screen_damper_duty, ["推进力取执行元件最大出力", "单个缓冲器独自吸能"],
                              ["性能曲线与复位时间", "安装刚度和偏心撞击角"]),
           dict(occurrence="stop", duty_source="合成工况", direction="horizontal", moving_mass_kg=5.0,
                impact_speed_m_s=0.5, assisting_force_N=100.0, compression_mm=10.0, impacts_per_hour=600.0,
                candidates=[dict(model="X1", max_energy_J=5.0, stroke_mm=12.0, reserve_mm=1.0)]),
           "damper_duty.py", ("stop",), ("缓冲器", "冲击", "吸能", "到位", "减速")),
    _build("support-reactions", "多点支承反力范围", "水平面上 3 个以上单向支承点在各工况合力下的反力上下界与倾覆余量。",
           SupportCheck, _wrap(support_envelope, ["支承只能受压", "合力竖直向下，作用点由调用方按偏载与加速度折算"],
                               ["水平力与摩擦", "支承和工件变形", "滑动件沿行程接触面变化时的倾覆（须按各位置分别给支承点）"]),
           dict(contact_basis="合成支承", contacts_xy_mm={"a": [0, 0], "b": [100, 0], "c": [50, 80]},
                cases=[dict(name="load", basis="合成", resultant_xy_mm=[50, 30], downward_n=120.0)]),
           "support_envelope.py", ("support",), ("支承", "反力", "重心", "倾覆", "三点"), ("detail", "review")),
    _build("drill-limits", "钻孔工艺限值核对", "按给定能力限值核深径比、侧壁和底部余壁、入口斜面角。",
           DrillLimits, drill_limits,
           dict(basis="合成规范", diameter_mm=5, diameter_upper_mm=0.1, depth_mm=20, through=False,
                point_angle_deg=118, material_mm=25, depth_upper_mm=0.5, material_lower_mm=-0.2, edge_distance_mm=6, position_error_mm=0.1,
                entry_incline_deg=0, max_depth_ratio=5, min_side_wall_mm=2, min_bottom_wall_mm=2,
                max_entry_incline_deg=5),
           "mech/space.py", ("drill",), ("钻孔", "深径比", "壁厚", "深孔", "工艺性"), ("detail", "review")),
    _build("fitting-spacing", "气液接头装配间距", "按六角对角和套筒外径核相邻接头及到挡壁的最小中心距。",
           FittingSpacing, fitting_spacing,
           dict(basis="合成气口", min_gap_mm=1, walls=[],
                fittings=[dict(name=n, at_mm=[x, 0], across_flats_mm=14, tool_outer_diameter_mm=20,
                               position_error_mm=0.1) for n, x in (("in", 0), ("out", 30))]),
           "mech/space.py", ("connect", "space"), ("接头", "气口", "间距", "套筒", "管接头")),
    _build("assembly-order", "装配顺序核对", "自下而上的装配树里找出紧固件最早可操作步骤、被挡工具和未解决的装入路径。",
           AssemblyOrder, _wrap(lambda r: plan_order(r.components, r.joins, r.fastenings),
                                ["合装不可逆、位姿固定", "零件用长方体包络"], ["柔性件", "工人操作姿态"]),
           dict(basis="合成两板", components={"base": [0, 10, 0, 10, 0, 5], "top": [0, 10, 0, 10, 5, 10]},
                joins=[dict(id="j1", children=["base", "top"], moving="top", offset_mm=[0, 0, 20],
                       final_contacts=[dict(moving="top", stationary="base", plane_mm=5, basis="合成贴合面")])],
                fastenings=[dict(id="f1", required=["base", "top"], blockers=[], basis="合成")]),
           "assembly_order.py", ("assemble",), ("装配", "顺序", "紧固", "装配树"), ("detail", "review")),
    _build("option-compare", "方案比较排序", "可行方案按遗留风险、总成本、制造难度、安装难度依次比较。",
           OptionCompare, option_compare,
           dict(cost_scope="合成单套价", options=[
               dict(code=c, basis="合成", feasible=True, residual_risk=1, total_cost=cost,
                    manufacturing_difficulty=1, installation_difficulty=1) for c, cost in (("A", 10), ("B", 12))]),
           "mech/choice.py", ("select",), ("方案", "比较", "选型", "成本", "决策"), ("concept", "review")),
    _build("transfer-stroke", "导向轴行程与限位核对", "滑块在导轨上的可动区间、驱动行程和硬限位能否覆盖所需偏移。",
           GuidedAxis, _wrap(plan_guided_axis, ["单轴刚体平移", "各误差独立取最不利"],
                             ["驱动力（用 method/slide-drive）", "导轨力矩额定", "由取放位姿推各轴行程与动作顺序、工件转向"]),
           dict(basis="合成滑台", axis="X", extends_toward="+", rail_mm=[0, 200], carriage_mm=[20, 60],
                retracted_tip_mm=10, mating_face_mm=10, projection_mm=0, stroke_mm=100,
                required_offsets_mm=[0, 80]),
           "guided_axis.py", ("transfer", "guide"), ("移载", "行程", "导轨", "限位", "滑块")),
    _build("variant-supports", "多品种支承位置", "按各品种允许接触区求支承点能否固定不换型，否则给最小调节行程。",
           VariantSupports, variant_supports,
           dict(basis="合成两品种", pad_size_mm=[10, 10], location_error_mm=0.5, variants=[
               dict(code="A", zones_mm={"left": [0, 30, 0, 30]}), dict(code="B", zones_mm={"left": [10, 40, 0, 30]})]),
           "mech/space.py", ("support", "locate"), ("多品种", "支承", "换型", "兼容", "柔性夹具")),
]

_BY_ID = {m.entry.id: m for m in METHODS}


def entries() -> list[Entry]:
    return [m.entry for m in METHODS]


def methods() -> list[Method]:
    return list(METHODS)


def read(entry_id: str) -> dict[str, Any]:
    m = _BY_ID[entry_id]
    return {"input_schema": m.schema(), "example": m.example, "effect": m.effect}
