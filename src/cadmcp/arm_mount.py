"""Two in-line, directly seated screws attaching a guided arm to a tapped seat."""
import math

from pydantic import Field, model_validator

from .counterbore_joint import ScrewOption
from .drawing_delivery import Label
from .ir import DrawingSpec, PartSpec
from .ir.common import Strict
from .joint_preload import JointLoad, PreloadLimits, preload_window
from .materials import MATERIALS
from .post_screws import screw_group
from .slot_layout import Allowance, Length, _d
from .standards import clearance, ext_thread, tap_drill


class ArmMount(Strict):
    basis: Label = Field(max_length=1024, description="双钉等刚度、接合面、偏载、几何极限及工具通道假设和来源")
    material: Label
    seat_height_mm: Length
    thread: Label
    thread_depth_mm: Length
    thread_depth_error_mm: Allowance
    pilot_depth_mm: Length
    pilot_depth_error_mm: Allowance
    pilot_diameter_error_mm: Allowance
    point_angle_deg: float = Field(strict=True, ge=60, le=160)
    point_angle_error_deg: float = Field(strict=True, ge=0, le=30)
    tap_entry_loss_mm: Allowance
    tap_end_loss_mm: Allowance
    min_tap_clearance_mm: Length = Field(description="直壁底孔最浅处超过最大攻牙深度的工艺余量，另核丝锥与排屑")
    screw: ScrewOption = Field(description="每个方案一种螺钉。全部螺钉和工艺费用计入方案总价")
    screw_mass_max_kg: Length
    head_diameter_mm: Length
    head_height_max_mm: Length
    grip_error_mm: Allowance
    radial_allowance_mm: Allowance = Field(description="通孔与螺纹轴相对偏差、根径和头部尺寸偏差的单边总损失")
    min_tip_reserve_mm: Length
    min_web_mm: Length
    min_overlap_mm: Length
    tool_radius_mm: Length = Field(description="轴向插入段的最大半径，含工具偏摆及必要操作间隙")
    removal_room_mm: Length = Field(description="压臂上表面起，拆除工具后供整钉直抽的保证净高")
    opening_factor: float = Field(strict=True, ge=1, le=100, description="拉开力放大，包含撬力及设计系数")
    extra_opening_n: Allowance = Field(description="未由沿排力矩覆盖的单钉附加拉开力上界，含横向偏心")
    transverse_n: Allowance = Field(description="单钉横向设计力上界，含扭矩及分配")
    residual_min_n: Length
    process: PreloadLimits

    @property
    def options(self):
        return [self.screw]

    @model_validator(mode="after")
    def check_mount(self):
        if self.material not in MATERIALS or self.screw.root_mm is None:
            raise ValueError("expected seat material and screw root diameter")
        if self.thread_depth_error_mm >= self.thread_depth_mm or self.pilot_depth_error_mm >= self.pilot_depth_mm:
            raise ValueError("nonpositive depth lower bound")
        if not 0 < self.point_angle_deg-self.point_angle_error_deg < 180:
            raise ValueError("invalid drill point range")
        if self.point_angle_deg+self.point_angle_error_deg >= 180:
            raise ValueError("invalid upper drill point angle")
        return self


def screen_mount(arm, arm_length):
    req = arm.mount
    if clearance(req.thread) != arm.hole_diameter_mm:
        raise ValueError("arm through holes must match the selected clearance size")
    if req.grip_error_mm < arm.loss_mm:
        raise ValueError("include arm thickness loss in the grip error")
    stack = screw_group(req, _d(arm.thickness_mm), None, req.thread_depth_mm, req.pilot_depth_mm)
    row, = stack["options"]
    problems = list(row["issues"])
    pilot = tap_drill(req.thread)
    major = ext_thread(req.thread)[0]
    if req.pilot_diameter_error_mm >= pilot:
        raise ValueError("nonpositive minimum pilot diameter")
    point = (pilot+req.pilot_diameter_error_mm)/(2*math.tan(math.radians(
        req.point_angle_deg-req.point_angle_error_deg)/2))
    floor = req.seat_height_mm-arm.loss_mm-req.pilot_depth_mm-req.pilot_depth_error_mm-point
    minimum = sum(map(_d, (req.thread_depth_mm, req.thread_depth_error_mm,
                           req.min_tap_clearance_mm, req.pilot_depth_error_mm)))
    maximum = req.seat_height_mm-arm.loss_mm-req.pilot_depth_error_mm-point-req.min_web_mm
    if _d(req.pilot_depth_mm) < minimum:
        problems.append("tap_clearance")
    if pilot+req.pilot_diameter_error_mm >= major:
        problems.append("pilot_diameter")
    if min((arm.width_mm-major)/2, (arm.mount_length_mm-arm.hole_pitch_mm-major)/2,
           arm.hole_pitch_mm-major)-arm.loss_mm < req.min_web_mm:
        problems.append("thread_edge")
    pitch = arm.hole_pitch_mm-arm.loss_mm
    head = req.head_diameter_mm/2+req.radial_allowance_mm
    edge = min(arm.width_mm, arm.mount_length_mm-arm.hole_pitch_mm)/2-arm.loss_mm-head
    spacing = pitch-head-max(head, req.tool_radius_mm)
    removal = req.removal_room_mm-req.head_height_max_mm-req.screw.length_mm-req.screw.length_error_mm
    # Solid blank is an upper allowance here. Do not subtract the threaded holes.
    blank_kg = ((arm.width_mm+arm.loss_mm)*(arm.mount_length_mm+arm.loss_mm)
                *(req.seat_height_mm+arm.loss_mm)*MATERIALS[req.material]["density"]/1e9)
    bar_kg = ((arm.width_mm+arm.loss_mm)*(arm_length+arm.loss_mm)
              *(arm.thickness_mm+req.grip_error_mm)*MATERIALS[arm.material]["density"]/1e9)
    weight = (blank_kg+bar_kg+2*req.screw_mass_max_kg)*9.80665
    if floor < req.min_web_mm:
        problems.append("pilot_floor")
    if edge <= 0:
        problems.append("head_edge")
    if spacing <= 0:
        problems.append("adjacent_head_or_tool")
    if removal <= 0:
        problems.append("straight_removal")
    if weight > arm.cylinder.moving_weight_n[1]:
        problems.append("moving_weight")
    return dict(basis=req.basis, screw=row, floor_min_mm=floor, point_max_mm=point,
                min_pilot_depth_mm=float(minimum), max_pilot_depth_mm=maximum,
                depth_window_exists=float(minimum) <= maximum,
                head_edge_min_mm=edge, tool_gap_min_mm=spacing, withdrawal_margin_mm=removal,
                pitch_min_mm=pitch, checked_weight_n=weight, issues=problems,
                retention_status=req.process.retention_status, production_release=False, purchase_authorized=False)


def mount_window(req, geometry, peak, moment):
    # Equal axial stiffness at +/- pitch/2. Use the adverse sign on either fastener.
    # The pair alone cannot resolve overturning about the line joining the holes.
    opening = req.opening_factor*(peak/2+moment/geometry["pitch_min_mm"])+req.extra_opening_n
    load = JointLoad(case="critical_screw", opening_N=opening, transverse_N=req.transverse_n)
    window = preload_window(req.process, [load], req.residual_min_n, geometry["screw"]["overlap_mm"])
    return dict(opening_n=opening, transverse_n=req.transverse_n, **window)


def seat_trial(arm, number, revision, quantity):
    req = arm.mount

    def tolerance(error):
        return dict(upper=error, lower=-error) if error else None

    part = PartSpec(name="FixtureSeat", part_no=number+"-Seat", title="压臂螺纹座试件",
                    material=req.material, surface_treatment="无",
                    base=dict(type="extrude", thickness=req.seat_height_mm,
                              profile=dict(shape="rect", width=arm.width_mm, height=arm.mount_length_mm)),
                    features=[dict(feature="hole", name="Taps", type="tapped", size=req.thread, face="top",
                                   depth=req.pilot_depth_mm, thread_depth=req.thread_depth_mm,
                                   thread_depth_tolerance=tolerance(req.thread_depth_error_mm),
                                   pilot_depth_tolerance=tolerance(req.pilot_depth_error_mm),
                                   drill_point_angle=req.point_angle_deg,
                                   positions=[[0, s*arm.hole_pitch_mm/2] for s in (-1, 1)])])
    drawing = DrawingSpec(model=part.name, name=part.name+"_Detail", sheet="A3", part_left_reserve_mm=25,
                          title_block=dict(Project="FixtureContact", designer="AI", revision=revision,
                                           Quantity=str(quantity), QuantityLayout="GBAboveDescription"),
                          notes=[f"底孔深度为直壁深，钻尖全角{req.point_angle_deg:g}°。",
                                 "材料与紧固另核，禁止采购和加工。"]).for_ai()
    return part, drawing
