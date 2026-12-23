"""MCP 服务：把 CadService 暴露为统一工具。Claude Code / Codex / Antigravity 通过 stdio 或 HTTP 连接，
ChatGPT 经远程 HTTPS（带令牌，见 http_auth / docs/CHATGPT.md）连接。"""
from __future__ import annotations

import functools
import gc
import logging
import sys
import traceback
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field, StrictFloat

from .. import __version__
from ..assembly_order import Fastening, Join, plan_order
from .checked_build import CheckedBuild, build_checked
from ..snapshot_project import SnapshotProject
from ..step_change import StepChange
from ..return_panel import ReturnPanel
from ..native_resize import NativeResize, SpanFamily
from ..paired_span import PairedSpan
from ..pin_relief import PinRelief
from ..pivot_sweep import PivotSweep
from ..pivot_context import PivotContext, SavedPartBounds
from ..pivot_withdrawal import PivotWithdrawal
from ..slide_support import SlideSupport, check_slide_support
from ..landing_stand import LandingStand, plan_landing_stand
from ..beam_hook import BeamHook, plan_beam_hook
from ..socket_group import SocketGroup, plan_socket_group
from ..end_clearance import EndClearance
from ..panel_insert import PanelInsert
from ..assembly_change import AssemblyChange
from ..axial_restraint import AxialRestraint
from ..tube_member import TubeMember
from ..tube_shift import TubeShift
from ..pair_regions import PairSnapshot, compare_pair_regions
from ..axial_overlap import AxialJoint, LocalAxialStudy, compare_axial_overlaps, compare_local_axial_overlaps
from ..port_joint import PortSite
from ..calc import CalculationParameterBinding
from ..design_workflow import Activity, parse_specs, plan_workflow
from ..slot_layout import Allowance, SlotLayout, plan_slot_layout
from ..arc_adjustment import ArcAdjustment, screen_adjustment
from ..arc_mate import ArcMate
from ..pivot_joint import PivotJoint
from ..access_revision import AccessRevision
from ..pivot_removal import PivotRemoval
from ..slide_register import SlideRegister
from ..register_drive import RegisterDrive
from ..face_drive import FaceDrive
from ..switch_plate import SwitchPlate, plan_switch_plate
from ..tab_gauge import TabGauge, plan_tab_gauge
from ..panel_fit import fit_panel_ends
from ..mount_search import MountSearch, search_mounting_poses
from ..mount_key import MountKeyPlan, plan_mount_key
from ..mount_shift import MountShift, plan_mount_shift
from ..port_body import PortBody
from ..port_sheet import PortSheet, port_sheet
from ..turned_evidence import ThreadCompanion, TurnedEvidence
from ..turned_revision import PreviousRevision, compare_revision
from ..port_depth import PortDepthWindow
from ..port_flat import PortFlatSearch
from ..port_shaft import FittingShaft, ShaftStep
from ..drill_limits import DrillLimits, screen_drill_limits
from ..drill_route import DrillRoute, plan_drill_route
from ..drill_backing import BackingStudy
from .native_step import NativeStepCheck
from ..learn.step_taps import TapLocations
from ..learn.assembly_learning import AssemblyLearning
from ..learn.pair_learning import PairLearning, plan_pair_learning
from ..learn.placed_pair import PlacedPair
from ..learn.axial_trial import AxialTrial
from ..learn.delta import StudyUnit, plan_delta
from ..learn.file_learning import FileLearning
from ..learn.saved_learning import SavedLearning, plan_saved
from .thread_review import MemberThreadRequest
from ..slot_revision import SlotRevision, plan_slot_revision
from ..locator_pair import LocatorLimits, SlotWitness, screen_locator_pair
from ..pin_span import PinSpan, plan_pin_span
from ..mount_play import MountPlay, screen_play
from ..pin_reset import PinReset, plan_pin_reset
from ..slot_joint import SlotJoint, plan_slot_joint
from ..slot_fixture import SlotFixture
from ..slot_bridge import SlotBridge
from ..trial_project import TrialUse, plan_trials
from ..step_group_manifest import StepGroupManifest
from ..adjuster_travel import AdjusterTravel, plan_adjuster_travel
from ..adjuster_relief import AdjusterRelief
from ..adjuster_plate import AdjusterPlate
from ..slot_inset_trial import SlotInsetTrial
from ..recessed_trial import RecessedTrial
from ..backed_fastening import BackedJoint
from ..backed_loads import BackedLoads
from ..backed_patterns import BackedPatterns
from ..captive_bracing import CaptiveBracing
from ..pin_bracing import PinBracing
from ..pin_service import PinService
from ..recessed_mount import RecessMount
from ..slot_pattern_motion import SlotPatternMotion, plan_slot_pattern_motion
from ..plate_duty import PlateDuty
from ..plate_fasteners import PlateFasteners
from ..plate_access import PlateAccess
from ..plate_installation import PlateInstallation
from ..adjustable_plate import AdjustablePlate
from ..clearance_search import ClearanceSearch, search_clearance
from ..counterbore_joint import BoreAdjustment, CounterboreJoint, ScrewScreen, SeatAdjustment, TapPlacement, common_screws, plan_counterbore_joint
from ..slot_readback import SlotReadback, check_slot_readback
from ..slot_mount import SlotMount, SlotShiftRequest
from ..learn.seated_rotation import SeatedRotation
from ..part_comparison import MaterialBatch, review_material_batch
from ..screw_geometry import ScrewGeometry
from ..gauge_readback import GaugeReadback, check_gauges
from ..screw_readback import ScrewReadback, check_screw_readback
from ..guide_screw_check import GuideRoutes, GuideScrewCheck, check_guide_screws
from ..learn.screw_routes import ScrewRouteStudy
from ..learn.screw_substitution import ScrewSubstitution
from ..learn.seat_rework import SeatRework
from ..learn.tap_overlap import TapAudit
from ..learn.screw_mixups import MixupReplay
from ..learn.rest_slide import SlideTrial
from ..selection import SelectionReview, compare_selection
from ..socket_access import SocketAccess, plan_socket_access
from ..thread_fit import ThreadFit, ThreadWall, screen_thread_fit, screen_thread_wall
from ..dovetail import DovetailFit, screen_dovetail
from ..learn.mate_notes import MateReview, review_mate_notes
from ..socket_measurement import SocketProbe
from ..side_locator import InstalledLocatorPair, InstalledSideLocator, LocatorPair, SideLocator
from ..socket_trial import CounterboreTooling, SocketTrial, plan_socket_trial
from ..groove_joint import GrooveJoint, plan_groove_joint
from ..groove_options import GrooveOptions, plan_groove_options
from ..axial_neighbors import AxialNeighbors
from ..socket_sweep import SocketSweep, plan_socket_sweep
from ..joint_preload import JointPreload, screen_joint_preload
from ..joint_loads import JointLoadPlan, plan_joint_loads
from ..moving_mass import MovingMass, prepare_moving_mass
from ..slide_drive import DriveContact, SlideDrive, plan_slide_drive
from .mass_queue import MassQueue, collect as collect_moving_mass
from ..rotary_drive import RotaryDrive, plan_rotary_drive
from ..index_cycle import IndexCycle, plan_index_cycle
from ..cam_index import CamIndex, plan_cam_index
from ..rotary_layout import RotaryLayout, plan_rotary_layout
from ..assembly_revision import AssemblyRevision, plan_assembly_revision
from ..rotary_options import InertiaStudy, compare_rotary_options
from ..rotary_comparison import RotaryComparison, compare_rotary_groups
from ..rotary_payloads import PayloadStudy, compare_rotary_payloads
from ..radial_pockets import RadialPocketStudy, plan_radial_pockets
from ..linear_chain import LinearChain, plan_linear_chain
from ..counterbore_pads import CounterborePads, plan_counterbore_pads
from ..edge_stock import EdgeStock, plan_edge_stock
from ..stock_conflict import StockCheck, check_stock
from ..learn.round_section import RoundSection
from ..channel_plate import ChannelPlate, design_channel_plate
from ..actuator_seat import SeatDrive, design_actuator_seat
from ..port_bank import PortBank
from ..bank_stroke import BankStroke
from ..bank_reversal import BankReversal
from ..pickup_surface import PickupSurface
from ..fork_joint import ForkJoint
from ..service_route import ServiceRoute, plan_service_route
from ..service_search import ServiceSearch, search_service_route
from ..errors import NATIVE_ERROR, SPEC_INVALID, TARGET_BUSY, TARGET_UNAVAILABLE, CadError
from ..projects import mounted, register_tools
from ..register_budget import RegisterBudget
from ..axis_setting import AxisSetting, plan_axis_setting
from ..coupled_axis import CoupledAxis
from ..port_transfer import PortTransfer
from ..metering import MeteringStudy, plan_metering
from ..inline_mount import InlineMount, plan_inline_mount
from ..indexed_mount import IndexedMount, plan_indexed_mount
from ..indexed_samples import IndexedSamples
from ..learn.seat_access import SeatAccess
from ..seat_extension import SeatExtension, trial_seat_extension
from ..guided_axis import AxisBudget, GuidedAxis, GuidedHandoff, plan_guided_axis, plan_guided_handoff
from ..rod_coupling import RodCoupling
from ..fork_drive import ForkDrive
from ..installed_stop import InstalledStop
from ..blind_fastening import BlindFastening
from ..hex_key import HexKeyFastening
from ..runner_shift import RunnerShift, plan_runner_shift
from ..side_fastening import SideFastening, plan_side_fastening
from ..seat_tail import TailRequest, plan_seat_tail
from ..pneumatic_screen import Active, Duty, screen_duties
from ..station import StationBrief, StationProposal, plan_station
from ..station_input import StationInput
from ..station_support import SupportBatch
from ..learn.tripod import TripodStudy, review_tripod
from ..learn.product_guides import GuideStudy, review_guides
from ..learn.orientation_ports import OrientationStudy, review_orientation
from ..drawing_scope import StationStudies, compile_drawing_studies
from ..project_brief import AssemblyTemplate, ProjectBrief, compile_brief
from ..change_notice import ChangeModel, ChangeNotice, plan_changes
from ..ecn_configurations import ConfigurationStudy
from ..configuration_fit import NativeFit, RecordedFit
from ..spacer import SpacerRequest, plan_spacer
from ..insert_design import InsertDesign, select_insert
from ..support import SupportRequest, check_support, plan_support
from ..process_order import ProcessRoute, check_process_order
from ..damper_fit import DamperFit, plan_damper_fit
from ..damper_setting import DamperSetting, plan_damper_setting
from ..damper_duty import DamperDuty, screen_damper_duty
from ..stop_window import StopWindow, plan_stop_window
from ..stop_relief import StopRelief, plan_stop_relief
from ..pass_guide import PassGuide, plan_pass_guide
from ..line_plan import ProcessLine
from ..feed_buffer import BufferStudy
from ..buffer_rack import BufferRack
from ..grip_drive import GripStudy, screen_grip
from ..jaw_fit import JawFit
from ..jaw_family import JawFamily
from ..feed_seat import FeedSeat
from ..feed_joint import FeedJoint
from ..bend_guide import BendGuide
from ..feed_line import FeedLine
from ..jaw_changeover import Changeover
from ..learn.guide_travel import GuideTravel
from ..guide_substitution import GuideSubstitution
from ..round_centering import RoundCentering, plan_centering
from ..handoff_trial import HandoffTrial, Pose as HandoffPose
from ..drawing_delivery import Digest as HandoffDigest
from ..mate_plate import MateRequest
from ..through_fastening import FastenCapture, FastenRequest
from ..catalogs.fastener import CatalogRequest
from ..catalogs.socket import SocketDemand
from ..ring_plate import FlangeRequest, RingFile, RingRequest
from ..stepped_flange import FlangeDesign, SteppedFlange
from ..flange_fastening import FlangeFastening
from ..flange_assembly import FlangeAssembly
from ..assembly_step import AssemblyStep
from ..socket_drive import SocketStudy
from ..spanner_sleeve import SpannerSleeve
from ..product_family import ProductFamily
from ..face_probe import FaceProbe, ProbeReadback, Radius, probe_delta
from ..opposed_ports import PortCoupon, plan_coupon
from ..transfer import TransferItem, TransferRequest, plan_transfer
from ..traverse_layout import TraverseLayout, plan_traverse_layout
from ..traverse_options import TraverseOptions, compare_layouts
from ..traverse_trial import TraverseMount
from ..traverse_guide import TraverseGuide
from ..cylinder_trial import CylinderTrial
from ..cylinder_tools import CylinderToolFamily
from ..installed_tools import InstalledTools
from ..traverse_motion import TraverseMotion
from ..traverse_bridge import TraverseBridge
from ..linear_clearance import LinearSweep, plan_linear_clearance
from ..translation_cycle import TranslationCycle
from ..finger_imprint import FingerImprint
from ..rotary_clearance import RotarySweep, plan_rotary_clearance
from ..pad_ring import PadRing, plan_pad_ring
from ..learn.pad_stack import PadStack
from ..learn.step_scene import Occurrence as TableOccurrence
from ..bom_scope import SheetScope, check_bom_scope
from ..drawing_set import DrawingSet, ReviewFile, ReviewedSheet
from ..drawing_reuse import DrawingReuse
from ..drawing_tree import DrawingTree
from ..revision_readback import RevisionReadback
from ..assembly_compare import StructureCheck, compare_structures
from ..assembly_breakdown import DefinitionTree, plan_breakdown, plan_definition_review
from ..assembly_supply import SupplyCheck, check_supply
from ..support_envelope import SupportCheck, support_envelope
from ..assembly_support import AssemblySupport, check_assembly_support
from ..assembly_split import LocatedTree, SplitCheck, check_split
from ..assembly_identities import NamedTree, SavedInventory, audit_assembly_identities
from ..occurrence_poses import PoseCheck, check_occurrence_poses
from ..indexed_transfer import IndexRoute, plan_indexed_transfer
from ..indexed_landing import IndexedLanding
from ..pusher_changeover import PusherChangeover
from ..screw_motion import ScrewMotion
from ..radial_seat import RadialSeat
from ..port_seat import PortSeat
from ..port_spacing import PortSpacing
from ..port_order import PortOrder
from ..saddle_joint import SaddleJoint
from ..indexed_pickup import IndexedPickup
from ..annular_support import LipContact, check_annular_support
from ..cylinder_poses import CylinderDatum, CylinderPoses, CylinderSample, check_cylinder_poses, plan_cylinder_poses
from ..hole_check import HoleCheck
from ..tap_layout import TapReference
from .drawing_pool import DrawingJob, StationDrawingJob
from ..view_dimensions import ViewDimensionCheck
from ..ir import AssemblySpec, DrawingSpec, PartSpec
from ..ir.assembly import MountingSite
from ..ir.plate_revision import HoleMove
from .jobs import JobManager
from .port_review import check_ports
from .service import CadService

INSTRUCTIONS = """\
CAD-MCP 根据设计规格 (spec) 驱动目标 CAD 生成原生文件。可配置 SolidWorks、Creo、Inventor、Siemens NX、Solid Edge、FreeCAD 和 SolveSpace，各目标支持的模型和出图范围由能力接口返回。

cad_change_begin 必须传 output_dir，图纸保存到那里：填 AI 软件当前项目文件夹的绝对路径，没有就问用户。
先拆解再建模：不止一个零件时，动手前先给用户看拆解表（总装→子装配→零件，各件作用、关键尺寸、材料、数量、外购或重复使用、定位装配、假定尺寸）和分步计划（编号、每步做什么、完成标准；一般一个子装配一步，最后总装）。拆解完成后分步实现，列完接着做，不必等确认（用户要求先看方案的除外）。
分步实现一次只做一步：建本步零件 → 本步装配 → cad_validate 和 cad_check_interference → cad_checkpoint → 向用户报告（完成了什么、检查结果、遗留问题、下一步），接着做下一步（用户要求逐步确认时才停）。本步有 error 先修好；中断后先用 cad_change_status 查已完成的模型。单个零件不用分步。细则见 cad_get_workflow(topics=["main-flow#分步实现"])。

通用机械设计技能随 MCP 提供，无需客户端另装。只有产品与流程时用 cad_plan_workflow(specs=[], activities=["new-design"])；从历史样本提炼方法用 learn-method。将 topics 交给 cad_get_workflow。有规格后按实际特征重新规划。逐项复核 pending，专题选择不改变工程校验。

公司习惯：设计前调用一次 cad_get_conventions，按已确认的公司习惯选材料、热处理、编号格式、技术要求原文和配合；
需要历史依据时用 cad_find_similar 查同类件，确认适用性和版次。

标准流程：
1. 用 cad_list_targets 确认 CAD 与版本，用 cad_get_capabilities 查询目标能力。用 cad_change_begin(project, output_dir) 开启隔离变更会话，续改已发布项目时传入 base_revision。
2. 零件：cad_build_part(spec)。用 parameters 定义驱动参数，尺寸写表达式（如 "L-2*e"）。
   一批新零件、装配和工程图可用 cad_build_checked，先预检再按依赖创建，逐步核实 expect，失败检查 rolled_back。
   孔用 type=tapped/counterbore/clearance/simple + 公制规格（M6），不要自己算底孔/沉孔尺寸。
   为装配定位建 CS_ 坐标系基准（references），装配只认命名坐标系，不选面不选边。
   与外购件对接的孔用 mount 特征（item=库编码），自动按接口开孔并生成 CS_<name>。
3. 装配：先 cad_calc 初算（生成计算书），双作用气缸用 cad_screen_pneumatic_duties 逐实例核对工况。工程师确认选型后用 cad_search_library 查标准件/外购件 → cad_build_assembly(spec)，组件 source 用 part:/lib:/asm:。
4. 对应交零件和装配用 cad_build_drawing(spec)。AI 出图的设计人统一填 AI，复核原生图和 PDF 设计栏。看返回的 rules/findings，有 error 必须修。
5. 修改：cad_set_parameters 改单个模型参数，cad_set_project_parameters 按同一批规格预检和更新多个模型；当 revise_plate_holes 可用时，cad_move_plate_holes 按孔组和序号修改矩形通孔板的绝对坐标并重新出图。
6. 运行 cad_validate。涉及装配时核对 cad_check_interference 和 cad_export_bom。SolidWorks 和 Creo 的总尺寸及轴段长度可在发布前用 cad_verify_drawing 复核。确认发布后用 cad_change_commit(revision)。
   工程师集中审图时，在发布前用 cad_prepare_review 生成带 PDF 与检查证据的工作区审图清单。
   SolidWorks 或 Creo 项目发布后可用 cad_pack_release(project, revision) 制作交付包。接收时用 cad_receive_delivery(path) 校验、重绑并生成当地工作副本。
   不满意可 cad_checkpoint / cad_change_rollback。

改现有文件（任何 CAD 同一套调用）：cad_change_begin(project, sources=[文件或目录], output_dir=项目文件夹) → cad_doc_read(file) 看统一参数表 →
cad_doc_set(file, {参数名: 新值}) 改参（自动更新引用它的装配和工程图）→ cad_doc_export(file, format)；装配用 cad_doc_structure 看组成。

大装配（数百上千件）：先按子装配分别建模出图（总装图里子装配只占一行、一个序号）；结构用 cad_get_structure 分页读，
不要一次要全量；建装配、出图、干涉、导出等耗时调用传 background=true，再用 cad_job_status 取结果。

规则：单位 mm/deg/kg；不要覆盖原始文件（平台会拒绝）；遇到错误先读 error.hint。
SolidWorks 是用户正在用的软件：不要关闭、重启或结束它的进程，也不要另写脚本操作它（没保存的图会丢）；连不上时把 error.hint 告诉用户，由用户处理。
"""

mcp = MCPServer("cadmcp", instructions=INSTRUCTIONS, version=__version__)
_svc: CadService | None = None
_service_thread: ThreadPoolExecutor | None = None
_jobs = JobManager()
_JOB_FREE = {"cad_job_status", "cad_job_cancel", "cad_get_workflow", "cad_plan_workflow", "cad_plan_slot_layout",
             "cad_plan_drill_backing", "cad_plan_drill_route",
             "cad_plan_pair_learning", "cad_plan_face_delta", "cad_plan_learning_delta",
             "cad_review_plate_installation", "cad_plan_plate_access", "cad_plan_plate_fasteners",
             "cad_review_plate_duty",
             "cad_design_slot_bridge", "cad_review_step_groups", "cad_plan_trial_project",
             "cad_plan_adjuster_travel", "cad_trial_adjuster_relief", "cad_design_adjuster_plate",
             "cad_trial_slot_inset", "cad_check_recessed_slot_travel", "cad_rebuild_recessed_plate",
             "cad_screen_backed_joint", "cad_review_backed_joint_loads", "cad_trial_backed_patterns",
             "cad_trial_pin_bracing", "cad_trial_captive_pins", "cad_compare_pin_service",
             "cad_plan_snapshot_assembly", "cad_build_snapshot_assembly", "cad_compare_configuration_fit",
             "cad_design_adjustable_plate", "cad_plan_slot_pattern_motion", "cad_plan_slot_joint", "cad_check_slot_readback", "cad_plan_socket_access",
             "cad_plan_socket_trial", "cad_plan_socket_sweep", "cad_screen_thread_fit", "cad_screen_thread_wall", "cad_review_mate_notes", "cad_screen_dovetail", "cad_screen_joint_preload",
             "cad_prepare_moving_mass", "cad_plan_slide_drive", "cad_plan_joint_loads", "cad_plan_groove_options", "cad_plan_groove_joint",
             "cad_plan_assembly_revision", "cad_plan_rotary_layout", "cad_plan_rotary_drive", "cad_plan_index_cycle", "cad_plan_cam_index",
             "cad_compare_rotary_options",
             "cad_compare_rotary_groups",
             "cad_compare_rotary_payloads",
             "cad_plan_radial_pockets",
             "cad_plan_linear_chain",
             "cad_plan_panel_ends", "cad_plan_edge_stock", "cad_check_round_stock", "cad_plan_counterbore_pads",
             "cad_design_channel_plate", "cad_check_port_bank", "cad_check_bank_stroke", "cad_check_bank_reversal",
             "cad_inspect_saved_coupler",
             "cad_plan_service_route", "cad_search_service_route",
             "cad_get_interface", "cad_drawing_capacity", "cad_preflight_sw_queue", "cad_search_mounting_poses",
             "cad_check_mount_reversal", "cad_plan_mount_key", "cad_check_bore_growth", "cad_plan_mount_shift",
             "cad_design_hollow_insert", "cad_plan_port_body", "cad_review_port_body", "cad_review_shaft_envelope", "cad_extract_shaft_envelope", "cad_screen_drill_limits", "cad_screen_locator_pair", "cad_screen_mount_play", "cad_plan_pin_span", "cad_plan_pin_reset",
             "cad_plan_counterbore_joint", "cad_plan_common_screws", "cad_check_screw_readback",
             "cad_screen_pneumatic_duties", "cad_plan_station", "cad_plan_axial_access", "cad_plan_guided_axis",
             "cad_plan_guided_handoff", "cad_plan_axis_setting", "cad_plan_coupled_axis", "cad_plan_port_transfer",
             "cad_plan_metering", "cad_design_inline_mount", "cad_design_indexed_mount", "cad_check_indexed_hardware",
             "cad_measure_mounting_seats",
             "cad_trial_seat_extension", "cad_check_seated_rotation",
             "cad_check_rod_coupling",
             "cad_check_fork_drive", "cad_plan_blind_fastening",
             "cad_plan_hex_key",
             "cad_plan_assembly_order", "cad_compare_pair_regions", "cad_compare_axial_overlaps", "cad_compare_local_axial_overlaps", "cad_plan_transfer",
             "cad_plan_traverse_layout", "cad_plan_cylinder_poses", "cad_check_cylinder_poses",
             "cad_plan_linear_clearance", "cad_plan_translation_cycle", "cad_plan_finger_imprint", "cad_compare_transfer_rests",
             "cad_check_bom_scope", "cad_plan_indexed_transfer", "cad_plan_pusher_changeover", "cad_check_screw_motion",
             "cad_inspect_joint_bores", "cad_plan_radial_seat", "cad_check_port_seat", "cad_plan_port_spacing",
             "cad_plan_port_order", "cad_plan_saddle_joint",
             "cad_plan_rotary_clearance", "cad_plan_pad_ring", "cad_review_pad_support",
             "cad_compare_structures", "cad_check_occurrence_poses",
             "cad_check_annular_support", "cad_compile_project_brief", "cad_check_process_order", "cad_plan_spacer", "cad_plan_ring_plate",
             "cad_plan_flange_plate", "cad_rebuild_stepped_flange", "cad_design_captive_flange", "cad_screen_flange_fasteners",
             "cad_plan_mate_plate", "cad_plan_through_fastening", "cad_plan_catalog_fastening",
             "cad_inspect_fastener_step", "cad_inspect_socket_step", "cad_plan_socket_group",
             "cad_verify_catalog_assembly", "cad_check_socket_drive", "cad_plan_flange_assembly",
             "cad_verify_assembly_step",
             "cad_inspect_spanner_flats", "cad_plan_spanner_sleeve",
             "cad_plan_support", "cad_check_support",
             "cad_plan_insert_cover", "cad_plan_runner_shift", "cad_plan_side_fastening", "cad_plan_seat_tail", "cad_plan_stop_window", "cad_screen_damper_duty",
             "cad_plan_stop_relief", "cad_plan_pass_guide", "cad_plan_product_family", "cad_plan_process_line",
             "cad_screen_socket_catalog", "cad_plan_feed_buffer", "cad_plan_buffer_rack", "cad_check_guide_travel", "cad_plan_round_centering", "cad_screen_grip_drive",
             "cad_plan_handoff_assembly",
             # 能力库只读工具；cad_run 只执行 effect=read 的方法
             "cad_find", "cad_describe", "cad_run", "cad_read",
             # 设计项目工具不占用 CAD
             "cad_project_begin", "cad_project_get", "cad_project_put", "cad_project_check", "cad_project_expand"}

RO = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
WR = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)
DW = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False)
COMMIT = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False)


def init(service: CadService) -> MCPServer:
    global _svc
    _svc = service
    return mcp


class _ServiceWorker(ThreadPoolExecutor):
    stopping = False  # 正在停止服务：这条线程上还没开始的 CAD 调用不再执行


def request_stop() -> None:
    """停止服务的第一步。正在执行的调用不打断，排在后面的一律返回“服务已停止”。"""
    if (worker := _service_thread) is not None:
        worker.stopping = True


def _stopped() -> dict[str, Any]:
    return CadError(TARGET_UNAVAILABLE, "服务已停止，本次调用没有执行", hint="重新启动服务后再调用").to_dict()


_RELEASE_WAIT_S = 30.0  # 超过这么久还没交还 COM 引用就记日志


def _release_cad(service: CadService) -> None:
    """在创建 COM 对象的线程上交还引用。界面等别处仍拿着 service，所以不能指望丢掉它就会释放。"""
    targets, service.targets = getattr(service, "targets", {}), {}
    for tid, target in targets.items():
        if release := getattr(target.adapter, "release", None):
            try:
                release()
            except Exception:  # noqa: BLE001  一个目标释放失败不能挡住其余目标和 CoUninitialize
                logging.getLogger("cadmcp").exception("释放 CAD 目标 %s 失败", tid)


@contextmanager
def serve_on_worker(make_service: Callable[[], CadService]) -> Iterator[MCPServer]:
    """Create and use native adapters on the same thread, including COM's apartment."""
    global _service_thread

    with _ServiceWorker(max_workers=1, thread_name_prefix="cadmcp-service") as worker:
        cleanup = ExitStack()

        def start():
            try:
                import pythoncom
            except ImportError:
                pass  # pywin32 is optional for adapters without COM.
            else:
                pythoncom.CoInitialize()
                cleanup.callback(pythoncom.CoUninitialize)
            return init(make_service())

        def stop():
            global _svc
            service, _svc = _svc, None
            if service is not None:
                _release_cad(service)
                service = None
                gc.collect()  # 环引用里的 COM 代理也要在本线程、CoUninitialize 之前回收
            cleanup.close()

        _service_thread = worker
        try:
            yield worker.submit(start).result()
        finally:
            request_stop()  # 命令行退出等：队列里还没开始的调用同样不再执行
            done = worker.submit(stop)
            if not wait([done], _RELEASE_WAIT_S).done:
                # 不放弃等待：调用方要等本函数返回才交还 CAD 占用，提前返回会让下一个进程过早接手。
                logging.getLogger("cadmcp").warning(
                    "停止服务：%.0f 秒后 CAD 引用仍未释放完（CAD 调用或对话框可能卡住），继续等待，CAD 占用暂不交还",
                    _RELEASE_WAIT_S)
            try:
                done.result()
            finally:
                _service_thread = None  # 释放期间才到的调用仍排到本线程（随即被拒），不换线程去驱动 CAD


def _unless_stopping(worker, fn):
    return lambda: _stopped() if getattr(worker, "stopping", False) else fn()


def _run_on_service_thread(fn):
    worker = _service_thread
    return worker.submit(_unless_stopping(worker, fn)).result() if worker is not None else fn()


def _submit_job(tool, args, fn):
    worker = _service_thread
    if worker is None:
        return _jobs.submit(tool, args, fn)

    def run():  # 排队中的后台任务：停止后不提交；已提交还没开始的，到工作线程上再查一次
        if getattr(worker, "stopping", False):
            return _stopped()
        return worker.submit(_unless_stopping(worker, fn)).result()

    return _jobs.submit(tool, args, run)


def svc() -> CadService:
    assert _svc is not None, "service not initialised"
    return _svc


def safe(fn):
    @functools.wraps(fn)
    def wrapper(*a, **kw) -> dict[str, Any]:
        def busy(job):
            return CadError(TARGET_BUSY, f"后台任务 {job.id}（{job.tool}）正在运行",
                            hint=f"用 cad_job_status('{job.id}') 等它结束后再调用").to_dict()

        def execute():
            if fn.__name__ not in _JOB_FREE and (job := _jobs.running()) is not None:
                return busy(job)
            try:
                return fn(*a, **kw)
            except CadError as e:
                return e.to_dict()
            except Exception as e:  # noqa: BLE001 — CAD 异常不能让服务崩溃
                logging.getLogger("cadmcp").exception("工具 %s 内部错误", fn.__name__)
                return CadError(NATIVE_ERROR, f"{type(e).__name__}: {e}",
                                hint="内部错误，已记录；可重试或回滚").to_dict() | {"trace": traceback.format_exc(limit=3)}

        if fn.__name__ in _JOB_FREE:
            return execute()
        if (job := _jobs.running()) is not None:
            return busy(job)
        return _run_on_service_thread(execute)
    return wrapper


# ---------- 工作流 ----------
_SKILL_CANDIDATES = (Path(__file__).resolve().parents[1] / "data" / "skills" / "mechanical-drawing" / "SKILL.md",  # 桌面
                     Path(__file__).resolve().parents[2] / "mechanical-drawing" / "SKILL.md",  # wheel
                     Path(__file__).resolve().parents[3] / "skills" / "mechanical-drawing" / "SKILL.md")  # 源码
SKILL_PATH = next((p for p in _SKILL_CANDIDATES if p.is_file()), _SKILL_CANDIDATES[0])


def _pack_docs() -> list[Path]:
    return [pack.docs for pack in mounted() if pack.docs is not None]


@mcp.tool(annotations=RO)
@safe
def cad_get_workflow(topics: list[str] | None = None, include_all: bool = False) -> dict[str, Any]:
    """获取通用设计要求与 available_topics。默认不加载专题正文。
    按任务传 topics=["shaft","revision"] 等。长文用 "专题#" 查目录，"专题#标题" 取一节。
    仅导出全套资料时单独传 include_all=true。此工具不改变校验规则。"""
    from .workflow import load_workflow

    return load_workflow(SKILL_PATH, topics, include_all, _pack_docs())


@mcp.tool(annotations=RO)
@safe
def cad_plan_workflow(specs: list[dict[str, Any]], activities: list[Activity] | None = None,
                      targets: list[str] | None = None) -> dict[str, Any]:
    """按任务与零件、装配及工程图的建模规格原文选择内置技能。specs 为 PartSpec、AssemblySpec、DrawingSpec 的混合列表。
    暂无规格时传 specs=[]，新需求拆解用 new-design，历史设计提炼和迁移验证用 learn-method。形成规格后重新规划。
    targets 可指定模型名或图名，只向下展开引用。用 activities 明确选型（selection）、运动、气口、改版或发布等任务。
    将 topics 交 cad_get_workflow 取正文，核实 objects 的理由及 pending。仅读规格与库登记，不执行校验、不打开文件。"""
    from .workflow import topic_names

    out = plan_workflow(parse_specs(specs), svc().library, activities=activities, targets=targets)
    # 项目包专题只在挂载时提供，计划里不引用取不到的专题。
    known = topic_names(SKILL_PATH, _pack_docs())
    out["topics"] = [t for t in out["topics"] if t.partition("#")[0] in known]
    reasons = out["activities"]["reasons"]
    out["activities"]["reasons"] = {t: why for t, why in reasons.items() if t.partition("#")[0] in known}
    return out


@mcp.tool(annotations=RO)
@safe
def cad_plan_tab_gauge(request: TabGauge) -> dict[str, Any]:
    """从两件原生零件的 STEP 读取端部矩形凸台，反算分档槽和对照槽，试配两件并生成试验板图。
    凸台位于局部 X 负端，与端面齐平，沿 Y 居中、向 Z 正向凸起。只查导向正插的名义落座位。
    readback 可核试验板实体。分档槽碰撞是虚拟反例，禁止强压。不能靠卡滞认定零件身份或质量。
    """
    from ..errors import DOC_NOT_FOUND
    from .station_input import _part_export
    try:
        return plan_tab_gauge(request, lambda ref: _part_export(svc().policy, ref))
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read tab export") from exc
    except (ValueError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_switch_plate(request: SwitchPlate) -> dict[str, Any]:
    """按平面靶轴向位移区间反算多个开关的保证接通、释放和避撞设定，输出单排通孔台架试验板与图纸规格。
    靶面向开关靠近为正。逐个开关用双面螺母独立调节，先核目标覆盖、互扰节距、孔边和工具空间。
    readback 可提供原生文件和同构型 STEP 的路径及摘要，比较局部坐标下的名义实体。
    仅对应给定静态区间，位移信号不能确认产品身份、夹持力或安全状态，不授权采购、运动或投产。
    """
    from ..errors import DOC_NOT_FOUND
    from .station_input import _part_export
    try:
        data = _part_export(svc().policy, request.readback) if request.readback else None
        return plan_switch_plate(request, data)
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read switch plate export") from exc
    except (ValueError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_jaw_changeover(request: Changeover) -> dict[str, Any]:
    """复核同一气爪的两至四套夹指，枚举整副错装和单侧混装。每副给一个产品及三件试装回读。
    以实际安装位逐侧计算名义首次接触、平面面积及若推至原夹持位置时的实体重叠。
    检查单侧停位读数区间能否区分。reading 可按两只夹指各自沿 X 的总长筛查。
    仅用于识别错装风险。不能据此试夹、确认身份或放行动作。"""
    from .station_input import jaw_changeover
    return dict(ok=True, **jaw_changeover(svc().policy, request))


@mcp.tool(annotations=RO)
@safe
def cad_trial_bend_guide(request: BendGuide, solidworks_plan: bool = False) -> dict[str, Any]:
    """比较弯直相切导轨的内外肩，保留整个工件平移误差的相关性。
    核对全过渡段保守支承和净空，试出直线出口规格、弧段接口及切点 STEP。
    solidworks_plan 可离线回放弧段旋转并规划 SW 评审图，不验证动态和实机。"""
    from .station_input import feed_seat
    report = feed_seat(svc().policy, request)
    if solidworks_plan:
        from ..adapters.solidworks.bend_review import prepare_bend_review
        report["solidworks"] = prepare_bend_review(request, report)
    return dict(ok=True, **report)


@mcp.tool(annotations=RO)
@safe
def cad_trial_feed_line(request: FeedLine) -> dict[str, Any]:
    """按登记产品等距复制整列，核算改装直轨、跨缝支承、原周边干涉和中途回销。
    可试分段出口、压条、横撑及弯直交接的件间距。输出 AI 试算规格与复开 STEP，不授权改装或运行。"""
    from .station_input import feed_seat
    return dict(ok=True, **feed_seat(svc().policy, request))


@mcp.tool(annotations=RO)
@safe
def cad_trial_feed_joint(request: FeedJoint) -> dict[str, Any]:
    """将外侧四孔试板改为槽底双沉孔。核对阶梯立板、盲牙、实测螺钉、工具包络及可选双销驱动。
    返回两套 AI 试算规格及逐体复开的局部装配。原件只读，材料、载荷和制造许可须另核。"""
    from .station_input import feed_seat
    return dict(ok=True, **feed_seat(svc().policy, request))


@mcp.tool(annotations=RO)
@safe
def cad_trial_feed_seat(request: FeedSeat) -> dict[str, Any]:
    """复核沿 +Z 直线供料、+X 取件的平面承托。比较旧槽、多个双肩通槽宽度、局部排队与单件退让干涉。
    可另试双挡销插入、首件前移及抬升。输出 AI 试板图规格、复开 STEP 和支承余量。无载荷及整机放行。"""
    from .station_input import feed_seat
    return dict(ok=True, **feed_seat(svc().policy, request))


@mcp.tool(annotations=RO)
@safe
def cad_compare_jaw_sets(request: JawFamily) -> dict[str, Any]:
    """用同一气爪比较共用平指和分组夹指。各组分配独立图号，窄凸台限单产品。
    按定位和加工误差核对两侧接触面积下界。partitions 列出各产品恰好分配一次的试装组合。
    alternatives[].widths 试排窄凸台宽度。campaign 按工位批次和整套报价比较四原则，唯一试选时复开夹指 STEP 并给出独立零件队列。
    campaign.grip 反求单指抗扭和承压试验目标。campaign.routes 用复开的带件 STEP 核对各段净距及同工位共用路径。
    campaign.release 试切共用载具并核对落座、张开与撤指。campaign.top_pickup 对照双吸盘转角、孔距与真空要求。
    可选 feed_turn 从登记供料端带件抬升转正、横移至预停位。station 另试供料工装、直送改向及轴限位，
    turn_duty 按质点试算回转载荷。独立核对接收件刚性首触，未覆盖最终压合。
    试板按几何余量选取，另核密封、压合和实际头部。任一试算模式均不输出作业、推荐或实机验证结论。
    未覆盖或待核的组合不能作为推荐。原试装件同名，按图号隔离工作区并逐项复验。"""
    from .station_input import jaw_family
    return dict(ok=True, **jaw_family(svc().policy, request))


@mcp.tool(annotations=RO)
@safe
def cad_design_parallel_jaws(request: JawFit) -> dict[str, Any]:
    """从三实体气爪的镜像双孔座反算台阶夹指、工程图和试装规格。可用 observation 比较指定安装面、整件最小间隙与穿透体积。readback 复核新指实体、三件试装和同版精确干涉。pickup 可由产品 STEP 反算开口与伸出量，分开核对空行程及带件首次接触面积。单件 pickup.land 可按凸筋间通道反算窄凸台及轴向进退余量。contact 规划指定产品的双滑块等量移位试装及工程图，复核复开实体与两侧实际接触。contact.loads 可用最终质量重心核算固定姿态双指夹持、防滑抗扭、失压和搬运载荷，按四原则比选。contact.route 按取料坐标系复核气爪、两指和工件沿折线整体平移，逐档检查抬升、横移和落位，输出净距下界或受阻位置。可用 contact.route.mechanism 登记随动级及导向轴，分组核对相对扫掠、剩余行程、止挡与停位能力。只检查已登记的固定姿态平移，不授权运动。"""
    from .station_input import parallel_jaws
    return {"ok": True, **parallel_jaws(svc().policy, request)}


@mcp.tool(annotations=WR)
@safe
def cad_prepare_gripper_pose(request: TranslationCycle) -> dict[str, Any]:
    """按 cad_plan_translation_cycle 的 gripper_trial 复算一个气爪张开姿态。
    须先在 SW 空闲变更工作区备齐来源副本。校验摘要、构型和几何后新建 ContactDrive.SLDPRT，
    仅移动两个滑块，复开重导核对三体。返回局部装配及工程图规格。禁止投产或控制设备。"""
    from .jaw_trial import prepare_pose

    return prepare_pose(svc(), request)


@mcp.tool(annotations=WR)
@safe
def cad_prepare_jaw_contact(request: JawFit) -> dict[str, Any]:
    """在空闲 SW 变更中复算 contact。预先放入原气爪、指定产品和 StepJaw.SLDPRT，逐件检查，生成独立双滑块移位副本。
    返回带件试装与工程图规格。完成装配后用 cad_design_parallel_jaws 提交 contact.readback 复验。"""
    from .jaw_trial import prepare

    return prepare(svc(), request)


@mcp.tool(annotations=RO)
@safe
def cad_screen_grip_drive(request: GripStudy) -> dict[str, Any]:
    """直立圆件的两对正交共面外夹指。复核偏载、摩擦、薄壁上限、压力、指长及行程，按四原则初筛。duty.loss_cases 与候选 retention 分段核对故障制停及静止待承托的单指力。contact 与候选 stop 按单指力位移上下界反算停止区间。可传 bridge 反算接板和试制图规格，relief 按外角余量缩短指端。禁止据此直接起吊。"""
    return {"ok": True, **screen_grip(request)}


@mcp.tool(annotations=RO)
@safe
def cad_plan_round_centering(request: RoundCentering) -> dict[str, Any]:
    """圆件在圆腔内分两轴平移定心。比较 X、Y 先后顺序，核初始、折点、终点和允许偏心，反算预定位净距。"""
    try:
        return {"ok": True, **plan_centering(request)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_guide_travel(request: GuideTravel, substitution: GuideSubstitution | None = None) -> dict[str, Any]:
    """共基准滑块沿导轨 Z 平移。核两端留量、实体重叠、内部点轨迹及整轨包络。
    内部点全程在轨内时即使求交体积为零也报告矛盾。correction 检查横向 X 和高度 Y 对称调整范围内
    是否始终存在重叠。probe_xy_mm 指定范围内偏移试装起点，否则试装首个正体积采样位或起点。
    profile_check 复核单排轨孔与名义重叠体积。profile 的行程值加 origin_z_mm 得滑块相对轨条的 Z 平移量。
    readback 复核该试装的原生干涉。名义行程与试装分列。substitution 在同一行程下按安装高度对齐单排轨候选，
    比较轨长、型号差异和上下孔位。refit 保留原杆端接口试画平底推板，补 saved 和 start、stop 复核原长轨试装。
    只查几何，不给运动、采购或投产许可。"""
    from .station_input import guide_travel

    return {"ok": True, **guide_travel(svc().policy, request, substitution)}


@mcp.tool(annotations=RO)
@safe
def cad_plan_buffer_rack(request: ProcessLine, study: BufferStudy, rack: BufferRack) -> dict[str, Any]:
    """从工艺与试验筒 STEP 推算静置底座。withdrawal 核对直提横移。jaws 反算平行夹指和安装空间。centering 做双轴定心。grip 按已核接触和质量初筛驱动，guide 实测四孔并核导轨，readback 分开验带筒接触与无筒行程，stop 反算定心后停止位置。duty.loss_cases 与候选 retention 核对故障保持力及滑座预算。bridge_capture.root 在接板贴合后核算滑座载荷。"""
    from .station_input import buffer_rack

    return {"ok": True, **buffer_rack(svc().policy, request, study, rack)}


@mcp.tool(annotations=RO)
@safe
def cad_plan_feed_buffer(request: ProcessLine, study: BufferStudy) -> dict[str, Any]:
    """按工艺流程的储料和节拍要求、产品 STEP 及互斥配方，反算每道上料所需备料数与同规格试验筒。
    existing 复核旧筒，series 在有依据的档位内搜索替换尺寸。按空间、质量和四项优先级输出试画任务。
    tolerance 复核尺寸极限、最薄壁底与满载质量，stock 允许按档加厚。built 核对新筒 SW 导出。不能证明振动盘供料性能。"""
    from .station_input import feed_buffer

    return {"ok": True, **feed_buffer(svc().policy, request, study)}


@mcp.tool(annotations=RO)
@safe
def cad_plan_process_line(request: ProcessLine) -> dict[str, Any]:
    """从 PPTX 工艺页提取节拍上限和候选路径，按原文锚点拆出共用动作和分支交接。无需 CAD。
    指定 flow_diagram 或 scenarios 后，可用 service 试算一台共用机构逐拍轮访同类模块。
    每拍卸件、装件、返回，返回可与自主加工重叠。各阶段按所有工况独立取最大毫秒数。
    count_anchor 只接受数量加组、台或套再加模块名，不能证明可并行。
    service.observation 绑定原生装配和快照，按父级与配置统计启用实例，单列工艺数量与实装数量的节拍试算。
    observation.registration 按实例 transform_mm 分别核查工艺与支撑间距，匹配底板沉孔出口和立板盲孔。可选 gauge 仅生成独立孔位核对试片。
    填 saved_parent_sha256 时从单构型整机及指定父装配的 SW 存档交叉读取位姿，现有快照矩阵必须一致。仅供静态复核。
    work_seat 按工作站距核查另一块安装座的重复通孔和盲孔，对照工艺组数试排及统计可复用孔组，不判定装配可行。
    work_contact 指定各工位内直接安装的配合件。核查四个沉孔出口与安装座的同轴通孔，contact_panel 可生成独立接口试装板。
    contact_hardware 核对各工位内指定紧固件的实体包围盒与全部实测安装孔，空间分离时排除误配。返回安装座局部坐标中的 mounting_sites，不推定攻丝或已安装。
    contact_thread 仅按明确依据给独立试装板的安装孔试配 6H 通螺纹，核底孔、杆部间隙及大径余壁。STEP 仅验证底孔实体。
    contact_passages 仅为试装板复现每站两条已核实的直孔与钻尖穿出路径，需提供直径、偏差、直段深度、钻尖角和依据。未核实销件和密封。
    service.shared_stage 试排每件一次共用通道，按固定分组或可切换分配核对跨轮复位时间。
    board.channel_network 按物理工位给出可达通道、连接对数上限及重复轮数上限，按横移访问顺序搜索闭合周期表。
    可选 channel_network.rewire 在总连接数不变时试算最少改接，保留锁定连接。仅供评审，不修改原方案或放行出图。
    允许独立跨站时可选 order=min_round_travel 枚举至多八站的最短往返路线。handler_reserve_ms 为每拍额外保留的操作时间。
    service.changeover 按空机投件、整拍排空和分组换型试算批次。多排时参数仅适用一排独立单元。
    可传 board 试画多工位孔位核对板。interfaces 逐个指定毫米单实体 STEP、摘要和双盲孔端面外法向。
    用相同孔距、孔径及工作包络布置一排，active 必须命中节拍可行的组数。built 可核对导出 STEP。
    board.product_row 用同一基准的多款产品和随行件 STEP、平移路径及允许摆向推算包络，可省略两项 envelope 和 active。
    可选 board.traverse 从实际站距试算单轴往返和整拍。启用时 return_ms 仅计横移及稳定之外的串行返回动作。
    或用 board.drive 比较水平整轴，return_ms 同上。按额定工况、接板毛坯质量及双孔 STEP 接口筛选。接板单独预检 drive.job。
    board.drive.payload_from_steps 可按单件随行估算各款产品、共用件、工具和接板的质量上界，检查 drive.payload 与各型号余量。
    board.drive.moments 与全套 ratings[型号].moments 可按各款重心、工具位姿和行程方向初筛静动态组合力矩。
    board.drive.transfer 可用固定障碍和可选对中夹爪 STEP 复核等高横移、闭合接触及取件备选位置。
    transfer.jaws.holding 与各候选 gripper 联合初筛单指夹持、防滑、平均压强与失压保持能力。
    transfer.lift 和每个候选的 lift 在夹持复核基础上，按先后分轴运动复核各站升降路径、失能制停、保持和整拍。
    同时提供 transfer.lift 和 product_row.rest 时，联查下位交接、架体禁入区、相邻工位占用与空爪越站，按站序反算行程范围。
    transfer.jaws.extensions 可按指定候选复核双孔指垫加长系列，试验图纸在 drive.pad_search.job。
    board.drive.trial 对单端或两端镜像双盲孔矩形块比对完整实体后生成试装图组。整组预检 drive.trial.jobs，已含接板。
    capture 回验三件与装配。双端块另查 tip_gap_mm、远端孔位和 capture.far_errors_mm，不推定螺纹或紧固能力。
    双板试排可选 board.product_row.rest，从共用件或各款主体底面求三个承托点，生成带避让孔的试件和图纸。
    仅在沿基准垂直放入时可加 rest.guides，试排四个一体导向柱。连同其余产品实体检查落座间隙和指定平移转角边界。
    board.product_row.probe 从各款主体上表面试排可移走的判向板。单独预检 probe.job，检查 probe.issues，
    按小孔 A、大孔 B 的顺序读数。判向板不计入常驻装配，候选判定不能用于设备放行。
    probe.registration 可同时改承托件配孔和试验板定位柱，按成对版本复核浮动及原位反转，不能防止产品反装。
    probe.seating 分别试算判向板自重与外载下三脚反力。仅在需要且满足孔口、载荷和成本条件时返回独立的 seating.job。
    board.product_row.closure 从分离位置沿轴靠近固定共用件，试算首次接触区间。检查各路径工序、分区重叠及判向高度变化。
    回读需在 board.stack.capture.rest 提供承托件的原生摘要、构型和 STEP 证据。静态接触不证明定位或承载。
    优先核对工艺模块数，缺失时用节拍试算下限。按可行板料面积试排，未确认实际夹具、Z 向位置或共用件配合。
    board.stack 用单一两端对称双盲孔长方体 STEP 试排双板与立板。按总高反算立板，校核公差和相向钻尖余壁。
    stack.fastening 显式给出试验螺纹和候选螺钉，按外侧沉孔及双向盲孔的极限尺寸筛选并插入量规。
    alternative_thicknesses_mm 比较其他成品板厚，保持总高和指定出图厚度。stack.capture.gauge 绑定量规模型。
    fastening.clearance_search 联合初筛允许扩孔、头下间隙和支承宽度。sample 以摘要绑定单实体简化内六角 STEP，
    复核选中长度与头杆尺寸。sample.tools 可传上下净空或 scene 中带装配位姿的外部邻件 STEP。
    同时提供时两者均须通过。逐孔检查工具与螺钉连续退出包络，列出阻挡实例和共用工具。不能由简化模型推断根部或真实螺纹。
    可同时传 board.built、stack.capture 绑定导出实体、原生文件摘要及装配位置。仅供试排，不证明紧固或投产。"""
    from .station_input import process_line

    return {"ok": True, **process_line(svc().policy, request)}


@mcp.tool(annotations=RO)
@safe
def cad_plan_opposed_ports(request: PortCoupon) -> dict[str, Any]:
    """两路独立公制通螺纹试片。正反面各旋入一个外螺纹接头，校核极限端隙、有效牙及平面工具空间。
    按给定备料顺序取首个满足几何与出图规则的板厚，仅供数字接口试装，不批准吸取、密封、采购或投产。"""
    return {"ok": True, **plan_coupon(request)}


@mcp.tool(annotations=RO)
@safe
def cad_plan_product_family(request: ProductFamily) -> dict[str, Any]:
    """读取 PPTX 工艺原文和 1 至 8 款备选产品的毫米单实体 STEP，按给定姿态分别测量。需 OCP。
    transform 用 SW Transform2.ArrayData，平移 m。统一 +X 进料、+Z 向上。先传 pages 读文字，不必指定 guide。
    learning_cuts_x_mm 按工艺 X 坐标分段对照各款实体，只学变化段。end_plate 可单独试算两端直进避让板，
    用 built_end_plate 回传导出件。仅限给定轴线和误差，不含密封、紧固、周边机构及承载。
    learning_refinement 可只细分矛盾区段。pickup_plate 单独试排双吸盘顶面落点和安装板，
    用 built_pickup_plate 核对导出试件。只验几何，不证明吸力、承载或取放安全。
    pickup_plate.duty 另按逐款重心、质量及纯平移工况求两杯载荷。无联合能力证据时只报需求，不出试板。
    pickup_plate.search 按给定孔距和偏移范围搜索。可选 stocks 逐板厚及型号给出整套四项依据。
    保留 patterns 作为额外孔组。偏心布置要求防反销。唯一候选须逐孔核对去料和复开实体，export_step 可带回试件。
    试算 payloads 可用 cad_measure_mass_frame 的单实体读数核对原生构型与已定位 STEP，
    或显式传 density_upper_kg_m3 反算密度临界值。两种均需上浮量和重心误差，不能作为实测。
    duty.common_parts 计入共用随行件。contact_part 可指定其中一件为吸取面，重叠或其他件到达吸取平面时停图。
    duty.closure 单独诊断上件沿 Z 轴合件时的逐区重叠、刚体首次接触和吸盘压缩范围，保留原姿态并暂停试画。
    search.travel 用工艺坐标中的板顶高度和每款吸取面，按允许压缩、静态接触力及调节步距筛选板厚与型号。
    duty.half_turn 复核工件整体绕指定竖轴掉头，要求工装不动、两个来向均通过。
    duty.motion_study 指定不可下调的逐轴急停及工艺包络，另查联合能力倍率和加速度临界区间，不改变实际选型输入。
    options 可用 ports 登记一侧外螺纹吸盘及另一侧接头，按最大唇径筛查并列出逐孔组单杯需求。
    目录理论吸力不能代替联合额定值。cad_plan_opposed_ports 仅生成独立接口试片。
    有能力输入时按最坏联合利用率试排，同型号跨孔位优化，再按四原则比较型号。不得据此起吊或采购。
    再用 页号/形状ID/段号 绑定 operation_anchor 和 count_anchor（兼容N款规格），可从 gap_anchor、play_anchor
    提取单侧间隙下限和横向总游隙上限。guide 可按包围盒中心偏移、水平偏转和轮廓误差试算全高直通导向。
    分组只按槽宽区间，未核实换型代价。built_guide 可传导向件导出 STEP 和摘要，核对实体差异及各产品居中试放。
    mount 可给居中矩形四孔接口、允许的底板厚度、余壁、盲螺纹和对应的螺钉候选。生成安装板、导向件、阶梯量规及试装。
    mount.clearance_search 可按许可孔径、圆角余隙和支承宽度对比各螺钉及试画。
    复算时可同时提供 built_guide、built_base 和 built_gauge，按设计位姿对比导出件，实装位姿需另回读。
    缺证、覆盖不足、无共同区间或实体不符不给 jobs。仅供试画，不代表螺纹啮合、承载或选型放行。"""
    from .station_input import product_family

    return {"ok": True, **product_family(svc().policy, request)}


@mcp.tool(annotations=RO)
@safe
def cad_plan_pass_guide(request: PassGuide) -> dict[str, Any]:
    """按产品外宽极限、单侧间隙、成品槽全宽对称偏差和总游隙上限生成居中平行进料的直通导向试件。
    尺寸用 mm，按可行下界试画。未确认姿态或无可行解时不给 jobs。每次变型须重算并重新预检，禁止直接放行。"""
    return {"ok": True, **plan_pass_guide(request)}


@mcp.tool(annotations=RO)
@safe
def cad_plan_pin_reset(request: PinReset) -> dict[str, Any]:
    """核对试验棒两端及背面孔口实测位置，按工装步距生成新装配规格。须另在 CAD 复装审图。"""
    try:
        return plan_pin_reset(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def _shaft_report(shaft, source, box=None):
    from ..errors import DOC_NOT_FOUND
    from ..learn.port_envelope import review_shaft_envelope
    from .thread_review import _source

    try:
        data = _source(svc().policy, source.file, (".step", ".stp"), source.expected_sha256)
        return review_shaft_envelope(shaft, source, data, box)
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read shaft STEP") from exc


def _tip_review(part, approach, profiles, insert):
    from ..approach_sheet import approach_sheet, fit_sheet
    from ..tip_approach import review_tip

    contact = review_tip(approach, profiles, insert)
    contact["preview_svg"] = approach_sheet(part, approach, profiles, contact)
    if contact["fit_study"]:
        contact["fit_study"]["preview_svg"] = fit_sheet(part, contact)
    return contact


@mcp.tool(annotations=RO)
@safe
def cad_inspect_spanner_flats(source: RingFile) -> dict[str, Any]:
    """量测圆料轴套 STEP 的一对扳手平面、对边与连续弦宽区间。仅作几何筛查。"""
    from .station_input import spanner_sleeve

    return {"ok": True, **spanner_sleeve(svc().policy, source)}


@mcp.tool(annotations=RO)
@safe
def cad_plan_spanner_sleeve(request: SpannerSleeve) -> dict[str, Any]:
    """按工具、公差和可用轴向空间反算直通光孔轴套的双扁位，按四原则比选并生成试画任务。可传 built 回读实体。"""
    from .station_input import spanner_sleeve

    return {"ok": True, **spanner_sleeve(svc().policy, request)}


@mcp.tool(annotations=RO)
@safe
def cad_inspect_joint_bores(sources: list[RingFile]) -> dict[str, Any]:
    """按文件摘要去重复核 STEP 接头整圆孔壁及附加曲面。四条偏轴测线只供分流，不能证明螺纹、盲底或密封。"""
    from .station_input import _bytes, _source_path
    from ..learn.joint_bores import inspect_joint

    if not 1 <= len(sources) <= 32:
        raise CadError(SPEC_INVALID, "require 1 to 32 STEP sources")
    reports = {}
    for i, source in enumerate(sources):
        path = _source_path(svc().policy, source.file, (".step", ".stp"))
        data = _bytes(path, 8 << 20, source.sha256)
        if source.sha256 not in reports:
            try:
                reports[source.sha256] = dict(inspect_joint(data), source_indices=[])
            except ImportError as exc:
                from ..errors import CAPABILITY_UNSUPPORTED
                raise CadError(CAPABILITY_UNSUPPORTED, "requires offline geometry support") from exc
            except (ValueError, RuntimeError, ArithmeticError) as exc:
                raise CadError(SPEC_INVALID, f"source {i}: {exc}") from exc
        reports[source.sha256]["source_indices"].append(i)
    return dict(ok=True, status="hold", production_release=False, unique=list(reports.values()))


@mcp.tool(annotations=RO)
@safe
def cad_inspect_fastener_step(source: RingFile, reopened: RingFile | None = None) -> dict[str, Any]:
    """量测简化外六角 STEP 的支承环、杆或孔及六面连续平面带。可传复开反导 STEP 比对实体并定位修剪偏差。不能确认螺纹、工具或承载。"""
    from .station_input import ring_plate

    return {"ok": True, **ring_plate(svc().policy, source, reopened=reopened)}


@mcp.tool(annotations=RO)
@safe
def cad_plan_catalog_fastening(request: CatalogRequest) -> dict[str, Any]:
    """从本地供应商规格表核对全牙内六角圆柱头螺钉、六角螺母，按整包成本和双侧空间选型。
    可选 redesign 在原配副承压或有效牙不足且无合格组合时，保留工况试算单端与双端法兰替换。
    step_models 可按目录键绑定外六角件 STEP，复核外形，按完整环面收紧支承范围后重新计算。
    每份 UTF-8 文本绑定 SHA-256 与产品代号，格式见 through-fastening 工作流。仅公称试装，
    不确认牙型配合、真实供货、承载或采购资格。"""
    from .station_input import ring_plate

    return {"ok": True, **ring_plate(svc().policy, request)}


@mcp.tool(annotations=RO)
@safe
def cad_inspect_socket_step(source: RingFile, code: str | None = None, export_step: bool = False) -> dict[str, Any]:
    """量测内六角圆柱头 STEP，识别对边、两端倒角、槽口、槽底和附加几何。以头下为原点独立复建并对比试装库。
    可指定库件编码。export_step 只返回无附加几何且回读与样件匹配的局部坐标实体。不能证明螺纹或承载。"""
    from .socket_trials import review

    return dict(ok=True, **review(svc(), source, code, export_step=export_step))


@mcp.tool(annotations=RO)
@safe
def cad_screen_socket_catalog(request: SocketDemand) -> dict[str, Any]:
    """从本地目录摘录筛查同头型粗牙内六角螺钉，检查扳手、全牙、质量和扭矩上界，返回试装输入。未证明预紧、材料等效或采购资格。"""
    from .handoff_trial import read_socket_catalog

    return {"ok": True, **read_socket_catalog(svc().policy, request)}


@mcp.tool(annotations=RO)
@safe
def cad_plan_handoff_assembly(request: ProcessLine, trial: HandoffTrial) -> dict[str, Any]:
    """从已回读的承托架和接板规划四个取放试装姿态。逐站指定产品，按选定站序计算空爪横移中点。trace_index 另算当前段最小间隙范围和复验姿态。pick 试算下探、夹紧、带件提升、承接、松爪及退出。pick.cycle 另按重心和支点筛查滑移、倾覆、制停与节拍并返回退出终点试装。有 rest.pressure 时按各支点实际接触面积复核平均压强。trial.parallel 另按原工艺投件间隔、七段运动与越站包络试排多套独立单元。bridge.tray_mount.catalog 核对内六角件目录与候选。bridge.tray_mount.plane_clearance 反求沉孔和头高限制，有实装回读时按各站核查 installed_path。bridge_array 按已核单站试排整排接料子装配并校验两层实例。无需 CAD。"""
    from .handoff_trial import plan

    return plan(svc().policy, request, trial)


@mcp.tool(annotations=WR)
@safe
def cad_prepare_handoff_assembly(request: ProcessLine, trial: HandoffTrial) -> dict[str, Any]:
    """在空闲 SW 变更中复算取放试装，逐件复开比对已有零件及新增 STEP 试件。返回四个基础装配规格和下位图纸。trace_index 通过后加 nearest 姿态及 index_drawing。pick 通过后加 released 和 pick_drawing。
    parallel 模式只准备各单元同站退出的占地试装，禁止将其当成同步动作。试验材料不替代选型依据。各姿态用 cad_build_assembly 建模，再用 cad_verify_handoff_assembly 复核。"""
    from .handoff_trial import prepare

    return prepare(svc(), request, trial)


@mcp.tool(annotations=RO)
@safe
def cad_verify_handoff_assembly(phase: HandoffPose, manifest_sha256: HandoffDigest) -> dict[str, Any]:
    """在同一变更中按准备结果摘要回读指定姿态，核对所有组件摘要、构型、位姿和精确干涉。nearest 另用回读位置与已核实 STEP 复算至下一站的空爪直线横移间隙。released 从上位松爪姿态复算取放和承接路径。withdrawn 从带件退出终点回算路径、支承和节拍。parallel 逐套按同一个指定站的退出终点复算，不能证明实际错峰产能。"""
    from .handoff_trial import verify

    return verify(svc(), phase, manifest_sha256)


@mcp.tool(annotations=WR)
@safe
def cad_prepare_catalog_assembly(request: CatalogRequest) -> dict[str, Any]:
    """当前 SW 变更内，复算优选、导入两件外六角 STEP 并复开比对。要求空闲且无打开文档。
    临时使用独立导入和节点模板后恢复设置。返回两件 SLDPRT 的摘要、板件任务、装配和图纸规格。
    仅作试装，须继续建模、核查装配与螺纹区重叠。未授权采购或投产。"""
    from .hex_trial import prepare

    return prepare(svc(), request)


@mcp.tool(annotations=RO)
@safe
def cad_verify_catalog_assembly(request: CatalogRequest, capture: FastenCapture, interference: RingFile) -> dict[str, Any]:
    """离线复核外六角试装。capture 提供原生装配结构及四件复开导出的 STEP，interference 绑定同一装配精确干涉 JSON。
    核对实体、模型摘要、构型、逐孔位姿、干涉对象及体积。matched 只表示与预测相符，螺纹重叠仍待审。"""
    from .hex_trial import verify

    return verify(svc(), request, capture, interference)


@mcp.tool(annotations=RO)
@safe
def cad_plan_through_fastening(request: FastenRequest) -> dict[str, Any]:
    """按环板和配套板的实测通孔筛选无垫圈穿板螺栓与螺母，校核伸出、支承、双侧工具和退出空间。
    head_side 选 either 可比较两个方向。bolt_sample 可录入实测螺钉轮廓，capture 可核对原生试装回读。
    loading 给出配套板侧工况时按孔群分配载荷，结合各选项的 preload 筛选抗滑、预紧及双侧承压。
    仅试算与无牙包络试装，不证明紧固、载荷、供货或投产资格。"""
    from .station_input import ring_plate

    return {"ok": True, **ring_plate(svc().policy, request)}


@mcp.tool(annotations=RO)
@safe
def cad_plan_mate_plate(request: MateRequest) -> dict[str, Any]:
    """按产品毫米 STEP 端面及通行要求反算配套板孔径和板幅，验贯通、支承、叠高并按四原则选板厚。
    source 提供绝对路径、sha256 与外法向。built 可核对导出的本地实体。另给独立 ring 和
    assembly_no 可生成双件试装。仅供复核，不证明强度或批准生产。"""
    from .station_input import ring_plate

    return {"ok": True, **ring_plate(svc().policy, request)}


@mcp.tool(annotations=RO)
@safe
def cad_rebuild_stepped_flange(request: SteppedFlange) -> dict[str, Any]:
    """从法兰 STEP 反算参数并校核余壁。joint.fit 按最坏偏差试改两孔及台阶深度，built 核对本版坐标系。仅供试装。"""
    return _flange_trial(request)


@mcp.tool(annotations=RO)
@safe
def cad_design_captive_flange(request: FlangeDesign) -> dict[str, Any]:
    """由底板和带头接头 STEP、装配中心及偏差要求设计圆法兰。不接收旧法兰，built 仅复核输出。"""
    return _flange_trial(request)


@mcp.tool(annotations=RO)
@safe
def cad_plan_flange_assembly(request: FlangeAssembly) -> dict[str, Any]:
    """复算法兰四孔紧固，回读七实体并核对装配、图纸、明细和引线。只读试装，保留干涉。"""
    from .flange_assembly import plan
    return plan(svc(), request)


@mcp.tool(annotations=WR)
@safe
def cad_prepare_flange_assembly(request: FlangeAssembly) -> dict[str, Any]:
    """在空闲 SW 变更内复算并导入底板、接头及共用螺钉，复开三件后写入工作区。法兰、装配和图纸仍须分别构建。"""
    from .flange_assembly import prepare
    return prepare(svc(), request)


@mcp.tool(annotations=RO)
@safe
def cad_screen_flange_fasteners(request: FlangeFastening) -> dict[str, Any]:
    """检查四孔紧固和内六角，测算接头浮动时的工具空间，可反算夹头直径与外露长度并逐孔复验。仅供诊断。"""
    return _flange_trial(request)


@mcp.tool(annotations=RO)
@safe
def cad_check_socket_drive(request: SocketStudy) -> dict[str, Any]:
    """对比内六角螺钉 STEP，检查对边误差、绕轴转角、偏心和直段，反算共用量规宽度范围。"""
    return _flange_trial(request)


def _flange_trial(request):
    from .station_input import _bytes, _source_path
    from ..stepped_flange import plan_flange

    def load(item):
        return _bytes(_source_path(svc().policy, item.file, (".step", ".stp")), 8 << 20, item.sha256)

    try:
        if isinstance(request, SocketStudy):
            from ..socket_drive import study_socket_drive

            return dict(ok=True, **study_socket_drive(request, load))
        if isinstance(request, FlangeFastening):
            from ..flange_fastening import screen_fastening

            q = request.design
            return dict(ok=True, **screen_fastening(request, load(q.joint.plate), load(q.joint.insert), load,
                                                    load(q.built) if q.built else None))
        if isinstance(request, FlangeDesign):
            from ..design_flange import design_flange

            return dict(ok=True, **design_flange(request, load(request.joint.plate), load(request.joint.insert),
                                                 load(request.built) if request.built else None))
        return dict(ok=True, **plan_flange(
            request, load(request.source), load(request.built) if request.built else None,
            plate=load(request.joint.plate) if request.joint else None,
            insert=load(request.joint.insert) if request.joint else None))
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline geometry support") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_flange_plate(request: FlangeRequest) -> dict[str, Any]:
    """按新接口或毫米 STEP 设计四角等距切边的矩形等分通孔板，筛查斜边余肉、安装空间并按四原则选型。
    输入 interface 或 reference 二选一。可传 built 核对导出实体。文件用绝对路径和 sha256。
    返回可预检的试画任务，不证明材料、承载或投产资格。"""
    from .station_input import ring_plate

    return {"ok": True, **ring_plate(svc().policy, request)}


@mcp.tool(annotations=RO)
@safe
def cad_plan_ring_plate(request: RingRequest) -> dict[str, Any]:
    """设计单圈等分通孔环板。直接给 interface 或由 reference 的毫米单实体 STEP 提取接口，二选一。
    固定中心孔、板厚、分布圆、孔径、孔数和相位。按半径误差、单孔中心偏移上界、最薄余壁和安装外径筛选 options。
    同一基准下，依次比较残余风险、同口径总成本、制造和安装难度。只给唯一待审方案的 job。可用 built 核对本地原点 STEP。
    文件均需绝对路径 file 和 sha256。几何试验不证明承载、材料、螺纹或投产资格。"""
    from .station_input import ring_plate

    return {"ok": True, **ring_plate(svc().policy, request)}


@mcp.tool(annotations=RO)
@safe
def cad_design_hollow_insert(request: InsertDesign) -> dict[str, Any]:
    """按一至三段外径及直孔或轴通过要求设计中空套件，可选单端扩口。无需参考模型。
    尺寸单位 mm。bore_mm 和 passage 二选一。按固定轴向站位核算偏心与最薄径向壁厚。seat 可复核装入方向和承托环。
    单段直套可用 end_chamfer 指定两端内外四处 45° 倒角尺寸及最大退让量，最薄壁要求也适用于剩余平环。
    pilot_search 在两段五倒角定位套上按游隙、余壁、支承与安装间隙反算颈径，和 outer_choices 互斥。
    seat.shoulder 可核算肩根圆角与座孔入口 45° 倒角的避让，pilot 追加径向游隙及有效配合长度限制。
    两段带法兰定位套用 locator_chamfer 和 seat 核算五处 45° 倒角、剩余直段及支承环。
    axial_stack 在固定外径及低 X 端的单段直套中按装配总高极限及最短直段筛选给定长度。
    axial_stack.offers 可改用逐项总长公差和报价，先筛两侧总高余量及最短直段，再比较单价、制造及安装排序。
    outer_choices 可给出含原方案的外径组合及同口径单价，满足约束后按单价和改动段数择优。
    不可行时仅返回约束诊断。可行时离线回放 SW 零件指令并规划复核工程图。未验证强度及变形。"""
    from ..adapters.solidworks.hollow_insert import compile_insert
    from ..errors import CAPABILITY_UNSUPPORTED
    from ..hollow_insert import hollow_solid

    try:
        request, result, profiles = select_insert(request)
        if request.seat:
            from ..insert_seat import verify_seat

            verify_seat(request, result["seat_review"])
        if profiles:
            insert = hollow_solid(profiles)
            if request.seat:
                from ..insert_seat_sheet import seat_sheet

                result["seat_review"]["preview_svg"] = seat_sheet(request, result, profiles)
            if request.approach:
                result["tip_approach"] = _tip_review(request.part, request.approach, profiles, insert)
            result["solidworks"] = compile_insert(request, profiles, insert, stack_review=result.get("stack_review"),
                                                  pilot_selection=result.get("pilot_selection"))
        return dict(ok=True, **result)
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline STEP geometry support") from exc
    except (ValueError, ArithmeticError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_extract_shaft_envelope(obstacle: str, source: ShaftStep, solidworks_plan: bool = False,
                               drawing: PortSheet | None = None,
                               drawing_evidence: TurnedEvidence | None = None,
                               insertion_neighbor: ShaftStep | None = None,
                               thread_companion: ThreadCompanion | None = None,
                               previous_revision: PreviousRevision | None = None) -> dict[str, Any]:
    """从装配零位沿 X 的单实体 STEP 提取同轴外圆柱和锥段。整件差集无残余才返回试算轴包络。solidworks_plan 可离线回放车削、铣平、钻孔及同轴圆边倒圆，双向差集通过后返回指令。drawing 可按回放实体生成 A3 双剖面复核图。drawing_evidence 可按 A4 采购图核对材料、版次和指定标注。insertion_neighbor 在回放件局部坐标内检查固定邻件 STEP 与移动件外径扫掠体。thread_companion 复核配作图及简化螺纹区。previous_revision 比较同端对齐的旧版 STEP 和采购图，禁止自动替换。"""
    from ..errors import CAPABILITY_UNSUPPORTED, DOC_NOT_FOUND
    from ..learn.port_envelope import extract_shaft_envelope
    from .thread_review import _source

    try:
        data = _source(svc().policy, source.file, (".step", ".stp"), source.expected_sha256)
        if drawing_evidence and not drawing:
            raise ValueError("drawing_evidence requires drawing")
        if insertion_neighbor and not (drawing_evidence and drawing_evidence.mating_land
                                       and drawing_evidence.mating_land.insertion_profile):
            raise ValueError("insertion_neighbor requires mating_land.insertion_profile")
        if thread_companion and not (insertion_neighbor and drawing_evidence.external_thread):
            raise ValueError("thread_companion requires insertion_neighbor and external_thread")
        if previous_revision and not (drawing_evidence and drawing_evidence.external_thread):
            raise ValueError("previous_revision requires drawing_evidence.external_thread")
        report = extract_shaft_envelope(obstacle, source, data)
        if solidworks_plan or drawing:
            from ..adapters.solidworks.turned_step import replay_turned_step

            plan = replay_turned_step(report["shaft"], source, data)
            if solidworks_plan:
                report["solidworks"] = plan
            if drawing:
                from ..turned_sheet import turned_sheet

                pdf = (_source(svc().policy, drawing_evidence.file, (".pdf",), drawing_evidence.expected_sha256)
                       if drawing_evidence else None)
                neighbor = None
                if insertion_neighbor:
                    neighbor = (insertion_neighbor, _source(svc().policy, insertion_neighbor.file,
                                                          (".step", ".stp"), insertion_neighbor.expected_sha256))
                companion = None
                if thread_companion:
                    companion = (thread_companion, _source(svc().policy, thread_companion.file,
                                                          (".pdf",), thread_companion.expected_sha256))
                report["drawing"] = turned_sheet(drawing, source, plan, drawing_evidence, pdf, neighbor, companion,
                                                 native_layout=solidworks_plan)
                land = drawing_evidence.mating_land if drawing_evidence else None
                if land and land.hollow_insert and report["drawing"]["status"] == "review_only":
                    from ..hollow_insert import hollow_solid, insert_profiles

                    profiles = insert_profiles(land)
                    insert = hollow_solid(profiles)
                    report["drawing"]["mating_fit"]["hollow_insert"] = profiles
                    if approach := land.hollow_insert.approach:
                        report["drawing"]["mating_fit"]["tip_approach"] = _tip_review(
                            land.part, approach, profiles, insert)
                    if solidworks_plan:
                        from ..adapters.solidworks.hollow_insert import compile_insert

                        plan["insert_part"] = compile_insert(land, profiles, insert)
                if previous_revision:
                    prev = previous_revision
                    old_data = _source(svc().policy, prev.source.file, (".step", ".stp"), prev.source.expected_sha256)
                    old_pdf = _source(svc().policy, prev.purchase.file, (".pdf",), prev.purchase.expected_sha256)
                    old_report = extract_shaft_envelope(obstacle, prev.source, old_data)
                    old_plan = replay_turned_step(old_report["shaft"], prev.source, old_data)
                    report["drawing"]["revision_review"] = compare_revision(
                        prev, old_data, old_pdf, old_report, old_plan, source, data, report, drawing, drawing_evidence, pdf,
                        neighbor=neighbor, plan=plan)
                if solidworks_plan:
                    from ..adapters.solidworks.turned_drawing import compile_turned_review

                    plan["drawing"] = compile_turned_review(plan, report["drawing"], drawing, drawing_evidence)
        return dict(ok=True, **report)
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline STEP geometry support") from exc
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read shaft STEP") from exc
    except (ValueError, OverflowError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_review_shaft_envelope(shaft: FittingShaft, source: ShaftStep) -> dict[str, Any]:
    """只读核对随动轴 STEP 在装配零位是否完全落入分段外包络。返回突出实体体积与范围，不推断来源真实性。"""
    from ..errors import CAPABILITY_UNSUPPORTED

    try:
        return dict(ok=True, **_shaft_report(shaft, source))
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline STEP geometry support") from exc
    except (ValueError, OverflowError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_port_body(request: PortBody, depth: PortDepthWindow | None = None,
                       solidworks_plan: bool = False, drawing: PortSheet | None = None,
                       flat: PortFlatSearch | None = None, shaft_step: ShaftStep | None = None) -> dict[str, Any]:
    """按参数生成车削交叉孔复核件，无需参考文件。depth 可搜索指定孔末段直壁长度。
    flat 可单独试选径向孔铣平面距，检查座面外径、名义及正负偏差样点。仅提供 flat.stock_diameters_mm 时可改车削外径。
    flat.installation 可按零位零件坐标复核轴向行程内的连杆与接头包围盒。axial_tip 可补充固定工件端部外包络，fitting_shaft 可补充随动轴外包络。
    shaft_step 可对照随动轴单实体 STEP，实体超出外包络或邻件盒时停止出图。
    ports[].tap 可选，检查攻牙余量、交叉孔对牙区的切入和隔离余壁。
    drawing 给出图号和标题时按候选输出 A3 剖面与孔表。仅考虑该段长度偏差和钻尖全角。其他尺寸固定，未验证螺纹、外壁、承压和密封。"""
    from ..errors import CAPABILITY_UNSUPPORTED
    from ..learn.port_body import plan_ports

    try:
        verification = None
        if shaft_step:
            installation = flat.installation if flat else None
            shaft = installation.fitting_shaft if installation else None
            if not shaft:
                raise ValueError("shaft_step requires flat.installation.fitting_shaft")
            verification = _shaft_report(shaft, shaft_step, installation.fitting_neighbours_mm[shaft.obstacle])
        if verification and verification["issues"]:
            report = dict(issues=verification["issues"], candidate=None, production_release=False,
                          scope="shaft_step_review", flat_search=None)
            body = None
        else:
            report, body = plan_ports(request, depth, flat=flat)
        if verification:
            report["shaft_step"] = verification
        candidate = PortBody.model_validate(report["candidate"]) if report["candidate"] else request
        if drawing:
            report["drawing"] = port_sheet(candidate, report, drawing, body)
        if solidworks_plan:
            from ..adapters.solidworks.port_body import replay_candidate

            if report["issues"]:
                plan = dict(status="withheld", reasons=report["issues"], operations=[], executed=False)
            else:
                plan = replay_candidate(candidate, body)
            report["solidworks"] = plan
        return dict(ok=True, **report)
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline geometry support") from exc
    except (ValueError, OverflowError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_review_port_body(file: str, expected_sha256: str, request: PortBody,
                         solidworks_plan: bool = False, drawing: PortSheet | None = None) -> dict[str, Any]:
    """按中心 X 轴圆料、铣平面和分段钻孔重建 STEP 名义几何，核对指定连通、隔离和钻尖余壁。
    直段长度不含钻尖。坐标单位 mm。按光孔对照 STEP。可选 ports[].tap 复核攻牙包络，不推断牙型、公差、密封性或流量。
    solidworks_plan 可离线生成并回放 SW 特征指令，不连接 CAD。drawing 可输出 A3 剖面与孔表。"""
    from ..errors import CAPABILITY_UNSUPPORTED, DOC_NOT_FOUND
    from ..learn.port_body import review_ports
    from .thread_review import _source

    try:
        data = _source(svc().policy, file, (".step", ".stp"), expected_sha256)
        report = review_ports(request, data)
        if drawing:
            report["drawing"] = port_sheet(request, report, drawing)
        if solidworks_plan:
            from ..adapters.solidworks.port_body import prepare_port_plan

            report["solidworks"] = prepare_port_plan(request, expected_sha256, data, report)
        return dict(ok=True, sha256=expected_sha256, **report)
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline STEP geometry support") from exc
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read port body STEP") from exc
    except (ValueError, OverflowError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_drill_backing(part: PartSpec, drawing: DrawingSpec, request: BackingStudy) -> dict[str, Any]:
    """按矩形工件唯一的钻尖穿出孔组和图样板厚公差，反算贴合式通孔避让垫板。仅覆盖该组钻削。
    以垫板最薄处为轴向净空，假设下方障碍不伸入避让孔。按最大许可出口和偏心核径向间隙。
    按风险、总成本、制造及安装难度比较候选。workpiece 和 built 可给出工件和垫板原位导出 STEP
    的绝对路径和 sha256，核对工件钻尖出口、垫板双向差集、逐孔避让和名义重叠体积。
    assembly 还需当前变更内两份原生零件文件名及摘要，生成固定工件、可编辑偏移坐标系定位垫板的试装
    和带明细表、序号的工程图规格。用 cad_check_native_step 复核两件，再查夹紧、排屑和实际空间，禁止直接投产。"""
    from .station_input import drill_backing

    return {"ok": True, **drill_backing(svc(), part, drawing, request)}


@mcp.tool(annotations=RO)
@safe
def cad_plan_drill_route(part: PartSpec, group: str, request: DrillRoute) -> dict[str, Any]:
    """矩形板同一进刀面的圆孔组，复算钻尖极限并检查固定装夹下的进退刀和连续横移。
    入口面为零，沿外法向为正。平面按零件 XYZ 去掉法向轴，保留其余两轴正向。夹具和支承按矩形最高包络，
    刀柄各段从最小起距向外按最大直径延伸。nodes_mm 的 0 为起终点，余按孔实例顺序编号。
    反算在这些节点间走直线、原路可回退的最小共用抬刀高度。仅首次到孔钻削。给 trial_prefix 且主选降低抬刀时，
    返回夹具与横移净空对照包络试装规格，供精确干涉复验。
    水平单板上方进刀且直接三点承托时，可传 loads 和各方案 contacts，压点和支点按同名 bounds 核对。
    按每孔正反向载荷、接触误差及承压限值反算各压点共用设定力范围。可同时传 loads.side 和各 contacts.edges，
    在 bounds 覆盖 StopA、StopB、StopX、PushX、PushY，复核横向力、扭矩和附加倾覆。fixture_drawing 按工件名和摘要
    生成主选方案的量规、装配和试装图规格。gauge_drawings 按量规型号和单套用量生成配套图规格。
    各方案可同时给 arm，按负 Y 侧直推导向滑台的悬臂试算调压范围、回程及截面并生成 arm_drawing。
    压点同排，同名 bounds 覆盖闭合压臂，Drive_加压点名覆盖后端安装区和驱动。
    grid_n 仅为竖向范围，驱动可达档见 arm.feasible_commands_n。
    各方案同时给 arm.mount 可按双钉直压盲螺纹座查完整牙、钻尖余壁、工具间距及偏载预紧窗口，生成 seat_drawing。
    每方案一种螺钉和一种工艺，费用计入总价。仅试装，不含真实螺钉、防松验证和导向副。
    各方案同给 unload 可试算回 home 后直线停刀、竖直开夹、工件先升再沿正 Y 直出的高度窗口。
    三挡两推均可沿外法向直退时，各方案同给 unload.edge_release，按全程扫掠和保持位置复算。
    侧挡同名 bounds 仅含随动件，固定座另列。fixture_trial.unload_poses 给出开夹、抬升、退出三套备选试装规格。
    仅验所给包络，另核侧向松开、夹爪和机架、实际行程、失压保持与联锁。
    另核侧向限位、扭矩、挠度、排屑和机床，禁止直接下机。"""
    try:
        if request.fixture_drawing:
            from ..changeset import _sha256
            ref = request.fixture_drawing.workpiece
            session = svc()._session()
            path = svc()._work_file(ref.file, session=session)
            if path.parent != session.work or _sha256(path) != ref.sha256:
                raise ValueError("fixture workpiece digest or location changed")
        return {"ok": True, **plan_drill_route(part, group, request)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_screen_drill_limits(part: PartSpec, group: str, request: DrillLimits) -> dict[str, Any]:
    """按局部平行端面间距、钻削直径、全角及深度误差复算钻尖余壁和出口直径范围。单位 mm 和度。
    攻牙余量只计底孔直壁。可用 tap_process 分列丝锥前端、超程和孔底预留，与项目最低余量取较大值。须提供覆盖组内所有孔的局部料厚和刀具范围，不推定成品孔公差等于钻头误差。
    point_feed 按钻尖位置反求单次钻削可行范围。仅限明确标注孔径及直段深度偏差的简单钻尖穿出孔。提供正出口范围、步距、钻尖位置误差、背面净空和保留间隙。原直段控制筛查仍独立保留，试算不放行生产。
    opposed 可联合复算两组相向盲螺孔。stock_mm 为实际进刀面间距范围，min_wall_mm 为两钻尖最小间隔。按同轴最不利投影复核，给出两侧独立或共用深度的试算范围，仅供审核。
    opposed_trial 比较两侧共用丝锥和专用直段参数的候选，先验算规格、额外余量及零件规则，再按同口径总成本筛选待审副本。
    side_trial 可试增矩形板侧面盲螺孔的独立底孔深度，按名义投影筛查相邻切除，输出待审规格。"""
    try:
        return screen_drill_limits(part, group, request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_screen_locator_pair(base: PartSpec, moving: PartSpec, base_bores: str, moving_bores: str,
                            base_taps: str, moving_mounts: str, limits: LocatorLimits | None = None,
                            slot_witness: SlotWitness | None = None,
                            compare_creo_socket_caps: bool = False, slot_revision: SlotRevision | None = None) -> dict[str, Any]:
    """按双圆孔和安装孔组寻找平行板名义装配位置。两板顶面同向，索引从零开始，单位 mm。
    可选成品销径范围和两组中心距绝对误差，按固定平行双圆销、活动板自由找正试算。未验证固持、干涉或装配方向。
    bore_paths 按两板贴合、孔内无销和密封件计算定位孔到背面的名义通路。不能据此判定泄漏或密封。
    slot_witness 按活动板坐标中的下方支座原点与绕 +Z 转角，核对支座顶面螺孔是否穿过底板通槽并贴合。supported 仅筛查公称杆径。
    installation 另列沉槽空间。可选 hardware 核算直接落座的螺钉头、杆、直入工具及误差下共同位移，未核承压与螺纹强度。
    hardware.through_lengths 可按贯通螺孔的板厚、夹厚及候选螺钉的完整牙段筛查长度。轴向结果独立于横向间隙。
    compare_creo_socket_caps 按直径及长度整数标记比对本机保存属性，不确认型号、分配或采购。
    slot_revision 可对指定螺钉试算独立沉槽深度，返回满足输入余量且改动最小的试算规格。须在隔离工作区重建和审图。"""
    try:
        result = screen_locator_pair(base, moving, base_bores, moving_bores, base_taps, moving_mounts, limits, slot_witness)
        if slot_revision:
            result["revision"] = plan_slot_revision(base, moving, base_bores, moving_bores, base_taps,
                                                   moving_mounts, limits, slot_witness, slot_revision)
        if compare_creo_socket_caps:
            hardware = slot_witness.hardware if slot_witness else None
            if not hardware or not hardware.through_lengths:
                raise ValueError("socket history requires through_lengths")
            lengths = hardware.through_lengths
            options = [dict(code=o.code, length_mm=o.length_mm) for o in lengths.options]
            result["socket_history"] = _socket_history(lengths.major_mm, {"options": options})
        return result
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_screen_mount_play(request: MountPlay) -> dict[str, Any]:
    """同一平面内两处及以上等规格圆孔，按有效杆径、轴心误差和工作点位置筛查装入余量、
    单次偏移及两次重装距离。可按批量比较孔加工和检验报价。刚体上界不等于实测重复定位精度，不用于放行。"""
    return screen_play(request)


@mcp.tool(annotations=RO)
@safe
def cad_plan_pin_span(request: PinSpan) -> dict[str, Any]:
    """按贯穿件背面定位，在多个圆孔或短槽工位求平端试验销共同内缩区间。给 increment_mm 时
    按零基刻度比较各销长的最小剩余轴向余量，优先返回正余量最大者及逐站复算。仅复核轴向包络。"""
    return plan_pin_span(request)


@mcp.tool(annotations=RO)
@safe
def cad_plan_mount_shift(request: MountShift) -> dict[str, Any]:
    """按平行安装面的厚度变化更新试装副本的背面实例、孔入口与贯穿孔深度。未执行 CAD，须另查贴合和干涉。"""
    try:
        return plan_mount_shift(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_search_mounting_poses(request: MountSearch) -> dict[str, Any]:
    """从主圆孔和定向孔或圆端槽反求安装平面内的平移、转角。逐孔查组别、单侧余量和一对一配对。
    两侧坐标按同一观察方向输入。返回所有找到的候选，不代选方向。仅查名义几何，未查轴向及强度。"""
    return search_mounting_poses(request)


@mcp.tool(annotations=RO)
@safe
def cad_plan_mount_key(request: MountKeyPlan) -> dict[str, Any]:
    """在唯一参考姿态下同步偏移指定孔与配对轴。按组提供单边尺寸偏差绝对值、中心径向误差和槽长增量。
    正装按最小孔、最大轴保守核算。反装在半圈±指定角度内允许共同平移，跨组搜索全部已占用轴的配对。
    反装下界是孔对向量的剩余不匹配量，非实体干涉深度。仅选满足平面条件的最短候选。
    仅适用于所列轴全部必须同时穿入的场景。另验分步装配、板边、孔肩、强度、成本和轴向空间。"""
    try:
        return plan_mount_key(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_bore_growth(file: str, expected_sha256: str, part: PartSpec, group: str,
                          indices: list[int], diameter_mm: float) -> dict[str, Any]:
    """在同坐标毫米单实体 STEP 的内存副本上试扩普通圆通孔或尖底盲孔。给原规格、孔组、从零开始的
    实例序号和试验直径。保留直壁深度及尖角，核对去料体积和扩孔前后的邻面测线。最多同时试 16 孔。
    measured 只表示测线有效，未判定最小允许壁厚、牙型、强度或装配。仅读取允许路径及已登记摘要。"""
    return svc().check_bore_growth(file, expected_sha256, part, group, indices, diameter_mm)


@mcp.tool(annotations=RO)
@safe
def cad_check_mount_reversal(file: str, expected_sha256: str, request: MountSearch,
                             probe_z_mm: dict[str, tuple[float, float]] | None = None) -> dict[str, Any]:
    """复核同一组轴上的反装可能。给安装件毫米单实体 STEP 绝对路径、登记摘要和同坐标 XY 孔位。
    先按独立依据确定唯一名义姿态，再去掉指定配对，保留相同轴及组别重算。最多比较八个备选姿态。
    输出配对变化和两向实体差集范围（固定系 XY，安装件原 Z）。可按每个已占用轴组给出递增的探针
    Z 起止值，以轴径平端圆柱测重叠体积。零重叠不保证间隙。孔位由调用方核实，未查实装干涉、
    间隙浮动、配合公差和功能。未找到备选不代表已物理防反。"""
    return svc().check_mount_reversal(file, expected_sha256, request, probe_z_mm)


@mcp.tool(annotations=RO)
@safe
def cad_plan_slot_layout(request: SlotLayout) -> dict[str, Any]:
    """从杆位和目标行程试排矩形板顶面的一组 X 或 Y 平行通槽。含误差、净隙、边距和槽间余壁。
    selected 为通过几何初筛且试算费用最低的候选下标，无解时为 null。仅供试算，仍需工程复核。"""
    return plan_slot_layout(request)


@mcp.tool(annotations=RO)
@safe
def cad_review_plate_duty(request: AdjustablePlate, installation: PlateInstallation, access: PlateAccess,
                          fasteners: PlateFasteners, duty: PlateDuty, export_step: bool = False) -> dict[str, Any]:
    """复核调节板各连接工况、预紧、抗滑与平均面压。比较整套紧固工艺并用选出的规格重建试件，缺项不出图。"""
    from .station_input import adjustable_plate

    return adjustable_plate(svc().policy, request, export_step, installation=installation,
                            access=access, fasteners=fasteners, duty=duty)


@mcp.tool(annotations=RO)
@safe
def cad_plan_plate_fasteners(request: AdjustablePlate, installation: PlateInstallation, access: PlateAccess,
                             fasteners: PlateFasteners, export_step: bool = False) -> dict[str, Any]:
    """在试板与真实座体上按组筛选直压螺钉，核对样件、旋合、搭边、背面及工具空间。只供试装。"""
    from .station_input import adjustable_plate

    return adjustable_plate(svc().policy, request, export_step, installation=installation,
                            access=access, fasteners=fasteners)


@mcp.tool(annotations=RO)
@safe
def cad_plan_plate_access(request: AdjustablePlate, installation: PlateInstallation, access: PlateAccess,
                          export_step: bool = False) -> dict[str, Any]:
    """按实际座体和邻件复核分段工具直退、头部避让、可行紧固顺序和合装后原位操作。仅作工序试算。"""
    from .station_input import adjustable_plate

    return adjustable_plate(svc().policy, request, export_step, installation=installation, access=access)


@mcp.tool(annotations=RO)
@safe
def cad_review_plate_installation(request: AdjustablePlate, installation: PlateInstallation,
                                  export_step: bool = False) -> dict[str, Any]:
    """在登记的座和邻件上复核调节板全程间距、支承下界、底孔与直进工具，按序试算缩边。仅供试装。"""
    from .station_input import adjustable_plate

    return adjustable_plate(svc().policy, request, export_step, installation=installation)


@mcp.tool(annotations=RO)
@safe
def cad_design_adjustable_plate(request: AdjustablePlate, export_step: bool = False) -> dict[str, Any]:
    """从所需平移区域反算各向槽端圆心距，检查每组可用槽宽、位置误差、板边和相邻孔余壁。
    blank 为保留圆孔但不含长槽的 PartSpec。可绑定已有 STEP 复核起始板，export_step 复开核对试件。
    trial_steps 只供试建，不证明装机运动、承载或密封。"""
    from .station_input import adjustable_plate

    return adjustable_plate(svc().policy, request, export_step)


@mcp.tool(annotations=RO)
@safe
def cad_review_step_groups(scene: RingFile, groups: dict[str, dict[str, list[str]]], reference: str, anchor: str,
                           expected_poses: dict[str, dict[str, list[list[StrictFloat]]]] | None = None,
                           manifest: StepGroupManifest | None = None) -> dict[str, Any]:
    """按组名、角色、完整 STEP 实例编号路径查同构组。可另给各组各角色的独立 4×4 绝对位姿，平移用 mm。
    未给绝对坐标时只查相对位置。manifest 用独立工位清单核对数量、角色或实体摘要。不自动改配或放行。"""
    from .step_change import _load
    from ..learn.step_review import review_rigid_groups

    data = _load(svc().policy, scene)
    try:
        return dict(ok=True, **review_rigid_groups(data, groups, reference=reference, anchor=anchor,
                                                   expected_poses=expected_poses, manifest=manifest))
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_trial_project(project: str, uses: list[TrialUse]) -> dict[str, Any]:
    """将各位置的独立试件按图号归并并离线预检 SW 队列。每项提交 source、quantity、part、drawing、issues。
    只接收无冲突试算件。通过后 jobs 可用于 cad_draw_parallel，数量仅供核对，不代替装配 BOM。"""
    return _trial_project(project, uses)


@mcp.tool(annotations=RO)
@safe
def cad_design_adjuster_plate(request: AdjusterPlate, revised: RingFile | None = None) -> dict[str, Any]:
    """从背板与调节螺钉 STEP 复原矩形板，或指定 stepped_polygon 复原带背面台阶的多边形板。
    仅按独立登记恢复通螺孔，按指定刀径生成可编辑试件、出图队列及几何比对。
    revised 可选，须是试件局部坐标下的单实体 STEP。仅当两次几何比对与 SW 预检通过才返回非空 jobs。"""
    from .step_change import _load

    policy = svc().policy
    try:
        from ..learn.adjuster_plate import design_plate

        report = design_plate(request, lambda ref: _load(policy, ref), revised)
        if report["uses"]:
            queue = _trial_project(request.project, [TrialUse.model_validate(u) for u in report["uses"]])
            report.update(jobs=queue["jobs"], preflight=queue["preflight"], register=queue["register"])
            if not queue["jobs"]:
                report["uses"] = []
                report["issues"].append("drawing_preflight")
        report.setdefault("jobs", [])
        return dict(ok=True, **report)
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_trial_slot_inset(request: SlotInsetTrial, revised: RingFile | None = None) -> dict[str, Any]:
    """以台阶板及固定杆 STEP 核验横向行程，按余壁和位姿约束试移对称腰孔，重建并核验试件。
    revised 为同坐标系复开导出件。其他孔必须登记处置。仅几何试算，禁止投产或据此操作机械。"""
    from .step_change import _load

    policy = svc().policy
    try:
        from ..learn.slot_inset_trial import design_inset

        report = design_inset(request, lambda ref: _load(policy, ref), revised)
        if report["uses"]:
            queue = _trial_project(request.project, [TrialUse.model_validate(u) for u in report["uses"]])
            report.update(jobs=queue["jobs"], preflight=queue["preflight"], register=queue["register"])
            if not queue["jobs"]:
                report["uses"] = []
                report["trial"].pop("step_base64")
                report["issues"].append("drawing_preflight")
        return dict(ok=True, **report)
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_recessed_slot_travel(request: RecessMount) -> dict[str, Any]:
    """从 STEP 识别双层沉槽、测螺钉和配套孔，求头部与杆部共同行程，核对板厚和标注深度。
    未提供配套板时仅作假设轴线试算。底孔与螺钉匹配不证明有效啮合、强度或工具可达。"""
    from .step_change import _load

    policy = svc().policy
    try:
        from ..learn.recessed_mount import inspect_recess_mount

        return dict(ok=True, **inspect_recess_mount(request, lambda ref: _load(policy, ref)))
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_rebuild_recessed_plate(request: RecessedTrial, revised: RingFile | None = None) -> dict[str, Any]:
    """从配准 STEP 重建四角等切角的双层沉槽试板，核对实体、孔登记及旧图质量，生成待审图。
    revised 应为试件坐标系的复开 STEP。冲突螺纹仅保留光底孔，不授权投产或装机。"""
    from .step_change import _load

    policy = svc().policy
    try:
        from ..learn.recessed_trial import design_recessed_trial

        report = design_recessed_trial(request, lambda ref: _load(policy, ref), revised)
        if report["uses"]:
            queue = _trial_project(request.project, [TrialUse.model_validate(u) for u in report["uses"]])
            report.update(jobs=queue["jobs"], preflight=queue["preflight"], register=queue["register"])
            if not queue["jobs"]:
                report["uses"] = []
                report["trial"].pop("step_base64", None)
                report["issues"].append("drawing_preflight")
        return dict(ok=True, **report)
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_screen_backed_joint(request: BackedJoint) -> dict[str, Any]:
    """配准带沉孔的夹持件、攻丝件和实心背板，实测螺钉 STEP，核对止底、有效牙段和工具直线抽出。
    轴向为装配 +Z，无垫片。指定导出时保留名义杆与底孔重叠。局部试验不证明牙型、承载或整机可达。"""
    from .step_change import _load

    policy = svc().policy
    try:
        from ..learn.backed_fastening import plan_backed_joint

        return dict(ok=True, **plan_backed_joint(request, lambda ref: _load(policy, ref)))
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_review_backed_joint_loads(request: BackedLoads) -> dict[str, Any]:
    """重测指定螺钉、背板和头下支承环，在实际贴合面按工况逐孔分配载荷。可试算预紧区间和平均面压。
    坐标沿用装配，拉开方向为 −Z。只供等刚度敏感性分析，不能验证实物强度或批准装配。"""
    from .step_change import _load

    policy = svc().policy
    try:
        from ..backed_loads import review_backed_loads

        return dict(ok=True, **review_backed_loads(request, lambda ref: _load(policy, ref)))
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_trial_backed_patterns(request: BackedPatterns) -> dict[str, Any]:
    """复核固定四孔矩形接口，或对一对新制试件搜索孔距。保持载荷坐标、邻件和背板不动，逐项复算。
    试件按预紧余量选择，可输出局部 STEP 及矩形机脚试图。不得据此改钻原机、采购或投产。"""
    from .step_change import _load

    policy = svc().policy
    try:
        from ..learn.backed_patterns import trial_patterns

        report = trial_patterns(request, lambda ref: _load(policy, ref))
        if report["uses"]:
            queue = _trial_project(request.foot.project, [TrialUse.model_validate(u) for u in report["uses"]])
            report.update(jobs=queue["jobs"], preflight=queue["preflight"], register=queue["register"])
            if not queue["jobs"]:
                report["uses"] = []
                report["pending"].append("drawing_preflight")
        return dict(ok=True, **report)
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_trial_pin_bracing(request: PinBracing) -> dict[str, Any]:
    """保留机脚孔，在新制底板试排对置圆柱靠销。按给定离散刚度分配横力与扭矩，正间隙不计分担。
    可导出指定组合及平端销试图，不能证明实际接触、防脱、承载或批准改钻。"""
    from .step_change import _load

    policy = svc().policy
    try:
        from ..learn.pin_bracing import plan_pin_bracing

        report = plan_pin_bracing(request, lambda ref: _load(policy, ref))
        if report["uses"]:
            queue = _trial_project("PinTrial", [TrialUse.model_validate(u) for u in report["uses"]])
            report.update(jobs=queue["jobs"], preflight=queue["preflight"], register=queue["register"])
            if not queue["jobs"]:
                report.update(uses=[], export=None)
                report["pending"].append("drawing_preflight")
        return dict(ok=True, **report)
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_compare_pin_service(request: PinService) -> dict[str, Any]:
    """对同一长槽连接比较直退背板与抬升取销。复核整组工具、轴向拔销及侧移至板外，限几何评审。"""
    from .step_change import _load

    policy = svc().policy
    try:
        from ..learn.pin_service import compare_pin_service

        return dict(ok=True, **compare_pin_service(request, lambda ref: _load(policy, ref)))
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_trial_captive_pins(request: CaptiveBracing) -> dict[str, Any]:
    """复核背装凸缘靠销两端止挡、侧隙和背板退出路径。仅可导出试件，禁止据此批准改制或投产。"""
    from .step_change import _load

    policy = svc().policy
    try:
        from ..learn.captive_bracing import plan_captive_bracing

        report = plan_captive_bracing(request, lambda ref: _load(policy, ref))
        if report["uses"]:
            queue = _trial_project("CaptiveTrial", [TrialUse.model_validate(u) for u in report["uses"]])
            report.update(jobs=queue["jobs"], preflight=queue["preflight"], register=queue["register"])
            if not queue["jobs"]:
                report.update(uses=[], export=None)
                report["pending"].append("drawing_preflight")
        return dict(ok=True, **report)
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


def _trial_project(project, uses):
    from .sw_preflight import preflight

    try:
        report = plan_trials(project, uses)
        jobs = [DrawingJob.model_validate(job) for job in report["jobs"]]
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc
    check = preflight(svc(), jobs, None, None, 25.)
    if check["errors"]:
        report["jobs"] = []
    return dict(ok=True, preflight=check, **report)


@mcp.tool(annotations=RO)
@safe
def cad_design_slot_bridge(request: SlotBridge) -> dict[str, Any]:
    """按装配 STEP 双平行长槽及两处贯通底孔反算一片压板，核查全程四条支承带和双侧螺钉顶碰。
    仅生成试件规格与 STEP。实际受力、有效牙深、安装工具和整机均需独立验证。"""
    from .step_change import _load
    from ..learn.slot_bridge import design_bridge

    policy = svc().policy
    try:
        return dict(ok=True, **design_bridge(request, lambda ref: _load(policy, ref)))
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_slot_pattern_motion(request: SlotPatternMotion) -> dict[str, Any]:
    """求异向长槽在固定杆组上的共同直线调节范围。可叠加挡肩与头部到直边的法向净距限制。
    各方向区间不可拼成矩形。只核几何边界，不能证明支承面积或承载。"""
    return plan_slot_pattern_motion(request)


@mcp.tool(annotations=RO)
@safe
def cad_plan_slot_joint(request: SlotJoint, fixture: SlotFixture | None = None,
                        export_step: bool = False) -> dict[str, Any]:
    """联合比较平行长槽与盲孔螺钉的几何方案。限同规格直压头、无垫片、同轴直入工具。
    检查行程内头部、槽边支承、随板障碍和夹紧时伸入量。selected 指向 combinations，null 表示待调整。
    提供 fixture 时对外六角样件和限定板坯另做试装，返回 trial_index、blanks 与包络试规步骤。
    export_step 用实测样件导出零位 STEP，复查两端。
    试算未核实预紧、强度、有效啮合或未登记的障碍，不作投产依据。"""
    if not fixture:
        if export_step:
            raise CadError(SPEC_INVALID, "STEP export requires fixture and hex sample")
        return plan_slot_joint(request)
    from .station_input import slot_fixture

    return slot_fixture(svc().policy, request, fixture, export_step)


@mcp.tool(annotations=RO)
@safe
def cad_check_slot_readback(request: SlotReadback) -> dict[str, Any]:
    """按复开位姿和精确干涉清单核对固定圆杆与平行通槽。首项为安装位，板局部 axis 指向行程正向，inward 指向板内。
    可传 probe_margin_mm 生成七个虚拟试验位姿，核对其余实例是否固定及背景干涉是否一致。
    核对每对实例的干涉数量、体积和形心。缺测姿态、其他干涉单列，不能据此放行。"""
    try:
        return check_slot_readback(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_screw_readback(request: ScrewReadback) -> dict[str, Any]:
    """按复开位姿及完整干涉清单核对沉孔光杆模型。确认盲孔时可用 blind_bottom 复算钻尖干涉。可用 tap_groups 核对螺纹证据，用 supply 核对采购行和实例分配，保留全部干涉。"""
    return check_screw_readback(request)


@mcp.tool(annotations=RO)
@safe
def cad_check_guide_screws(request: GuideScrewCheck, routes: GuideRoutes | None = None) -> dict[str, Any]:
    """按 guide_mounts 核对 11 个位姿，或用 service_trials 中的 mount 和 parts.head 核对含压头的 12 个位姿。
    observation 来自 cad_check_interference(file=..., capture_slot_pose=true) 的 slot_observation。
    核对螺杆与底孔的重叠体积、形心及实例对应，保留全部干涉。access 可试算无工件时头顶圆柱空间内
    的工具跟随和退出。staged 可试算先旋出、退刀横移停放、再独立提取，须给出完整侧通道与取件器包络。
    routes 可指定已通过试算的工具和备选方位角。逐件提供原生件与毫米 STEP 绝对路径、摘要和构型。
    按回读位姿比较四处轴向通道和横移全程。只检查输入的静态障碍物，导出对应关系须独立核实。
    仅诊断，不验证现场净空、交接防落、螺纹、预紧或防松。"""
    try:
        report = check_guide_screws(request)
        if routes:
            from .station_input import service_routes
            report["routes"] = service_routes(svc().policy, request, report, routes)
        return dict(ok=True, **report)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_screw_routes(request: ScrewRouteStudy) -> dict[str, Any]:
    """按 cad_read_assembly_structure 保存的完整 JSON 与同构型单实体毫米 STEP 复核单层装配拆装空间。
    每次仅移除目标螺钉。默认头顶为局部原点，沿局部 −Z 直抽，按局部 XY 方位横移。传入同一文件构型的
    measured_profile 时，核对原生和 STEP 轮廓，按实测头顶与杆端定位。横移从装配坐标中与轴线最接近垂直的
    正轴投影起算，同等时按 XYZ 顺序选取。common_moves 逐孔比较共用方向及行程。输入含头总长、工具杆半径、
    有效杆长及可选的杆尾同轴圆柱手柄。逐段核对净距和横移末端是否越过所有已建模障碍物的投影。
    limits 以装配坐标点和单位法向的点积不超过 limit_mm 为界。只比较所给离散距离与角度。
    初始孔内配合、工具接合、夹持防落、外部设备和实际误差须另验。"""
    from .station_input import screw_routes

    return dict(ok=True, **screw_routes(svc().policy, request))


@mcp.tool(annotations=RO)
@safe
def cad_audit_tap_overlaps(request: TapAudit) -> dict[str, Any]:
    """复核单层装配所有 STEP 交集与 SW 完整精确干涉记录，保留每一条。要求 capture_slot_pose=true。
    按接收件文件摘要、构型和 PartSpec 的螺孔组逐孔匹配平端光杆。计算重叠落在标注攻牙环带内外的体积。
    可附零件图审阅记录，重查引线和 PDF。仅供几何诊断，不证明实际螺纹、强度或允许豁免干涉。"""
    from .tap_overlap import tap_overlaps

    return dict(ok=True, **tap_overlaps(svc().policy, request))


@mcp.tool(annotations=RO)
@safe
def cad_check_screw_mixups(request: TapAudit, candidates: list[str],
                           replays: list[MixupReplay] | None = None, sheet: ReviewedSheet | None = None) -> dict[str, Any]:
    """先复核攻牙与完整装配干涉，再将 candidates 中 1 至 32 个实装螺钉实例按文件和构型去重。
    对 request.screws 各孔分别试换同杆径的其他来源，按头下支承面对齐，回报伸入量、交集和待核项。
    每次仅换一个位置。可用 replays 复核错装试验的原生装配结构和完整精确干涉记录，各文件须提供摘要。
    可用 sheet 指定原方案总装图的审阅记录，按实测头下长和已核序号生成防错试验说明，重新出图后逐行复核。
    未验证实际螺纹、承压、装拆路径和防错措施。不得因无干涉认定紧固有效。"""
    from .tap_overlap import tap_overlaps

    return dict(ok=True, **tap_overlaps(svc().policy, request, mixup_candidates=candidates, replays=replays, sheet=sheet))


@mcp.tool(annotations=RO)
@safe
def cad_check_screw_substitution(request: ScrewSubstitution) -> dict[str, Any]:
    """按单层原生装配回读与各构型的毫米 STEP 同时试换一组圆柱头光杆螺钉。screws 给实例名，
    clamped 指头下承压件，receiver 指单一直孔接收件。按完整头下环面与轴线对正 candidate，
    可传 cad_measure_screw_geometry 的 screw_geometry 作为 candidate_profile，复核原生件与 STEP 的
    圆边、位置及表面积。输出替换位姿、接触面积、伸入量、直孔段剩余长度及实体重叠。不能证明螺纹、
    防松、受力、实际孔底余量或装拆路径，不修改 CAD。"""
    from .station_input import screw_substitution

    return dict(ok=True, **screw_substitution(svc().policy, request))


@mcp.tool(annotations=RO)
@safe
def cad_plan_screw_seat(request: ScrewSubstitution, limits: SeatRework,
                        plate: dict[str, Any], drawing: dict[str, Any]) -> dict[str, Any]:
    """按实测螺钉和实际装配孔位反算加深整组沉孔的候选。输入含 candidate_profile 的换件请求、
    接板 PartSpec 和配套 DrawingSpec。总轴向误差须含夹持误差，孔深损失另计。按最坏轴向余量从大到小
    试切 STEP，核对侧壁、支承接触和干涉，首个通过项给试验图规格。仅适用直孔，不证明螺纹或承载。
    出图前复核原规格与实物对应、图签和备注。不得据此加工原件。"""
    from .station_input import screw_substitution

    try:
        rework = limits, PartSpec.model_validate(plate), DrawingSpec.model_validate(drawing)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc
    return dict(ok=True, **screw_substitution(svc().policy, request, rework=rework))


def _socket_history(major_mm, screen):
    from ..learn.creo_screws import compare_socket_caps

    corpus = svc()._learned().corpus / "creo-metadata.jsonl"
    try:
        return compare_socket_caps(corpus, major_mm, screen["options"])
    except OSError as exc:
        raise CadError(SPEC_INVALID, str(exc), hint="用 cadmcp learn creo-metadata 更新本地清单") from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_common_screws(groups: list[CounterboreJoint], min_opposed_gap_mm: Allowance = 0,
                           gauge_readback: GaugeReadback | None = None) -> dict[str, Any]:
    """对同一装配坐标系内 2 至 32 组直压沉孔比较共用螺钉与分组选型。每组先独立核对安装位和降面。
    各组 prefix 唯一，须提供相同螺纹、头型及含 root_mm 的同一候选清单。价格同币种同口径。
    先排除任一组不合格的料号。可行项价格齐全时先按成本，再按最小轴向误差余量排序。
    同一 tap 实例的同轴对向通螺孔按最薄厚度和最长伸入核验，两端间隙须为正且不小于 min_opposed_gap_mm。
    查 opposed_pairs 确认配对完整。未识别偏轴、盲孔、异件及其他干涉，须另做装配验证。
    有对向孔时另查 grouped_plan，允许组间不同料号、组内统一。价格可比时先比总价，再减少料号数。
    顶层 status 只描述共用料号，分组试算另看 grouped_plan.status。optimized 为假时未证明最优。
    可传 gauge_readback 按头顶位置和轴向逐件核对复开量规。指定 common 或 grouped，另查 gauge_check.status。
    同长候选仅为错装分析假设，几何不能确认实际料号。
    premium_vs_independent 是统一规格增加的硬件费用，缺价或分组方案冲突时为空。trial 仅为分组试装量规。"""
    try:
        result = common_screws(groups, min_opposed_gap_mm)
        if gauge_readback is not None:
            result["gauge_check"] = check_gauges(groups, result, gauge_readback)
        return result
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_counterbore_joint(request: CounterboreJoint, adjustment: SeatAdjustment | None = None,
                               compare_creo_socket_caps: bool = False, plate: PartSpec | None = None,
                               group: str | None = None, tap_part: PartSpec | None = None,
                               tap_placement: TapPlacement | None = None,
                               screw_geometry: ScrewGeometry | None = None,
                               fillet_offsets_mm: list[Allowance] | None = None,
                               bore_adjustment: BoreAdjustment | None = None,
                               clearance_search: ClearanceSearch | None = None) -> dict[str, Any]:
    """从一组同规格沉孔安装位筛选无垫片螺钉头下长，检查盲孔或全厚攻丝通孔、完整牙段交集及头部空间。
    新设计可单独传 clearance_search，按允许的通孔直径与螺钉组合筛选，保持原沉孔和孔距。
    无 review 仅按追加偏心余量试画，传入 review 时须覆盖所有可行 model。selected 指向组合行。
    bore_adjustment 可按候选扩通孔，须给实测螺钉、plate、group、最小圆角间隙及最小支承宽度。
    只改同组通孔，价格齐全时先比总成本，同价或缺价取最小合格直径。trial 仅供另建试验副本。
    提供实测样件后可传 fillet_offsets_mm，按平行偏心、直孔锐边和四分之一圆角估算局部相交体积。
    偏心量单独试算，不叠加 radial_allowance_mm，不改变原筛选结论。超出适用范围另查实体。
    可用 screw_geometry 单独复算一个圆柱头光杆样件，以共享圆边实测头径、头高和根径替代候选假设。须另核原件哈希和螺纹。
    配作件可传 tap_part 和 tap_placement，按固定轴 XYZ 旋转再平移至清单坐标。盲孔核对标注深度，通孔核对局部毛坯全厚。
    横槽降面时传 plate 和 group，按零件局部坐标核对整组安装位并取最大降面量。仅识别直边矩形横槽。
    其他降面用 mouth_drop_mm 明示。头高与槽深等误差计入 recess_allowance_mm。后续复算用 channel_review.effective_request。
    radial_budget 分别反推直孔口单边损失、根径和通孔直径范围。每次只变一项，开区间端点不可用，未校核承压。
    可按候选提供头下圆角外径 root_mm。length_window 仅在其余输入不变时反推名义长度范围，实际规格须复算。
    可传 adjustment 按允许加工范围、步距、最小余壁和附加余量另选沉孔深度，只使用有 root_mm 的候选。
    seat_depth_window 按 min_web_mm 和 min_head_cover_mm 限制深度，未核余壁强度。revised_request 已含附加余量，复算勿重复叠加。
    axial_budget 给出轴向误差单项和同时增加的整微米上限。通孔两深度误差联动。仅供几何复核。
    compare_creo_socket_caps 按原沉孔试算尺寸查本地圆柱头内六角料号，调整后须另算。
    selected 指向 options。trial 为底孔直径代替啮合段的试装量规及配合位姿，不能用作采购件、质量或强度依据。"""
    try:
        if clearance_search is not None:
            if compare_creo_socket_caps or any(x is not None for x in (
                    adjustment, plate, group, tap_part, tap_placement, screw_geometry, fillet_offsets_mm, bore_adjustment)):
                raise ValueError("use clearance_search alone with the new joint and bounded screw options")
            return search_clearance(request, clearance_search)
        report = plan_counterbore_joint(request, adjustment, plate=plate, group=group,
                                        tap_part=tap_part, tap_placement=tap_placement,
                                        screw_geometry=screw_geometry, fillet_offsets_mm=fillet_offsets_mm,
                                        bore_adjustment=bore_adjustment)
        if compare_creo_socket_caps:
            report["socket_history"] = _socket_history(request.major_mm, report)
        return report
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_screen_joint_preload(request: JointPreload) -> dict[str, Any]:
    """结合沉孔几何、最不利单钉设计载荷、预紧力上下界和防松依据，筛选同一连接的紧固工艺。
    仅限单摩擦面轴向拉开与横向受力，未求螺栓组载荷分配。trial 和 selected 为 processes 下标。
    试设值只供对照，不能指定拧紧力矩或批准投产。"""
    return screen_joint_preload(request)


@mcp.tool(annotations=RO)
@safe
def cad_plan_panel_ends(parts: list[PartSpec], assembly: AssemblySpec,
                        adjustable: dict[str, Literal["left", "right"]],
                        clearance_mm: Allowance, tolerance_stack_mm: Allowance,
                        max_trim_mm: Allowance, min_wall_mm: Allowance) -> dict[str, Any]:
    """按相邻包络缩短固定封板，保持装配孔位和缺口圆角位置。adjustable 按实例 ID 指定局部 X 左或右端。
    板长用 Length，首孔距左边用 HoleX，左侧缺口宽用 NotchWidth。净空、总偏差、最大缩边和孔边余量单位为 mm。
    输出沿用输入名称及图号，仅限独立试验副本。覆盖、受力、公差依据和原生干涉另核。"""
    try:
        models, result, report = fit_panel_ends(
            parts, assembly, adjustable=adjustable, clearance_mm=clearance_mm,
            tolerance_stack_mm=tolerance_stack_mm, max_trim_mm=max_trim_mm, min_wall_mm=min_wall_mm)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc
    return dict(ok=True, requires_review=True, native_executed=False, **report,
                parts=[p.model_dump(mode="json", exclude_none=True) for p in models],
                assembly=result.model_dump(mode="json", exclude_none=True))


@mcp.tool(annotations=RO)
@safe
def cad_plan_counterbore_pads(request: CounterborePads) -> dict[str, Any]:
    """为居中矩形板沿 X 的单排顶面沉孔在两侧局部加宽，保持孔系及端部。可保留四角等距倒角。
    给出余壁与误差预算、单侧增高上限、每孔允许的轴向半跨、根部半径及网格步距，单位 mm。
    先按余壁求增高，再核算含圆角的最短合格平台。trial 仅供独立建模，须复核工位、强度、工艺和安装。"""
    try:
        return dict(ok=True, **plan_counterbore_pads(request))
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_inspect_saved_coupler(file: str, source_sha256: HandoffDigest,
                              joint: ForkJoint | None = None) -> dict[str, Any]:
    """只读检查 SW 零件保存的显示采样，按局部 Z 轴推断同轴双六角挡肩的试验包络，不启动 CAD。
    输入绝对路径和原件摘要。可给同一基准的 fork_joint 核对颈部、窗口、挡肩。外接圆直径向上取至 0.001 mm。
    仅用于筛查低估风险，须复核当前构型、原生实体、位姿与公差。不能据此消除型号冲突或放行。"""
    from .station_input import inspect_saved_coupler

    try:
        return {"ok": True, **inspect_saved_coupler(svc().policy, file, source_sha256, joint)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_pickup_surface(request: PickupSurface) -> dict[str, Any]:
    """用同配置产品 STEP 和两工位的双杯配准复核纯平移。查各件几何差异反例和杯口完整圆盘至平面内外边界的余量。
    在共面、同径、对称改距前提下筛查新座板孔距。原位和最近候选另查两站唇缘射线。未发现反例不能证明对称。
    可选 seat_trial 按两头相同的座板生成新制 STEP 试件，双孔沿本地 X 排列，沿 -Y 伸出。仅检查孔位与实体改动。
    可选 vacuum 按起点头的水平搬运位姿、产品实体质量和工况核对各孔距的单杯偏载、压差和失源时段。最近几何候选不代表选型通过。
    vacuum.total_reference.alternative 可复核旧总重是否可能重复计入另一规格的主体，不把对照件加入搬运质量。
    vacuum.reselection 按两端完整支承面、偏载和摩擦假设重筛目录与孔距。单列对照质量和分时动作，给定压差下反算孔距范围内的理想直径下界与可容外径上界。仅供试验。
    redesign 逐档核对新制座板，through_pilot 允许同规格两端共用贯穿底孔。联合重选时只按原工况筛选试件，不用降载或分时对照替代。
    不验证座板、动态干涉、实际吸附、承载或运动安全。"""
    from .station_input import _part_export
    from ..learn.pickup_surface import check_surface
    from ..learn.step_pair import _read
    try:
        policy = svc().policy
        solids = {k: _read(_part_export(policy, ref)) for k, ref in request.products.items()}
        seat = _read(_part_export(policy, request.seat_trial.seat)) if request.seat_trial else None
        ref = request.vacuum.total_reference if request.vacuum else None
        alternate = _read(_part_export(policy, ref.alternative.source)) if ref and ref.alternative else None
        return {"ok": True, **check_surface(request, solids, seat=seat, alternate=alternate)}
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "cup checks require offline geometry support") from exc
    except (ValueError, ArithmeticError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_bank_reversal(request: BankReversal) -> dict[str, Any]:
    """复核平行气缸的双挡肩接头与贯通 T 槽。输入缩回气缸、定位后的座板和独立接头 STEP。
    核对锁母位置、两肩空程、槽底同时接触和两端行程余量。可选 relief 按增量试铣矩形槽底并复开局部试件。
    travel 可选装回试件，按各缸独立运动和全部空程检查试装外部净距，复开全伸 STEP 并反查。
    travel.guides 可加装每缸一轨一滑块，核对安装孔、工作及自由极限轨端余量、连续导向与邻件。
    travel.dampers 在已通过外部扫掠的装配上另查双锁母、止动套和触挡时序。只导出局部初触诊断件。
    pickup 可从产品与目标位姿、杯口中心和座孔反算共用横移及各头工作位移。另查朝向，不能证明真空密封。
    transfer 用起点头核同高转送，按产品位姿反算横移两端，核实同一基板、叉件、气缸、导轨和止挡。不代替整机扫掠。
    transfer.rail_fit 联查原孔列允许移轨量，无交集时保留孔位试加长轨端，复开并复算。仅导出局部轨条试件。
    不确认整机安全、完整壁厚、承载、螺纹、刀具通道或生产放行。"""
    from functools import partial
    from .station_input import _bytes, _part_export, _source_path, bank_transfer
    from ..learn.bank_reversal import check_reversal
    try:
        policy = svc().policy
        path = _source_path(policy, request.step, (".step", ".stp"))
        guides = request.travel and request.travel.guides
        pair = (_part_export(policy, guides.rail), _part_export(policy, guides.block)) if guides else None
        dampers = request.travel and request.travel.dampers
        buffers = (_part_export(policy, dampers.damper), _part_export(policy, dampers.collar)) if dampers else None
        return {"ok": True, **check_reversal(request, _bytes(path, 8 << 20, request.sha256),
                                            _part_export(policy, request.cylinder.source),
                                            _part_export(policy, request.joint), pair, buffers,
                                            transfer_check=partial(bank_transfer, policy))}
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "reversal checks require offline geometry support") from exc
    except (ValueError, ArithmeticError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_bank_stroke(request: BankStroke) -> dict[str, Any]:
    """复开多气口试装 STEP，以缩回气缸的实测腔长、活塞和锁母识别平行直驱轴。
    按声明的刚性随动件与参考伸出量，筛查整个行程以及各轴独立进度下的外部间隙。
    可选 seating 在发现指定固定件间隙不足时试闭合平面间隙并重算。可导出全伸位并反向复算。
    不验证内部滑动配合、传力、支承孔、调位路径或未登记的邻件。仅供设计评审。"""
    from .station_input import _bytes, _part_export, _source_path
    from ..learn.bank_stroke import check_bank_stroke
    try:
        policy = svc().policy
        path = _source_path(policy, request.step, (".step", ".stp"))
        return {"ok": True, **check_bank_stroke(request, _bytes(path, 8 << 20, request.sha256),
                                               _part_export(policy, request.cylinder.source))}
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "stroke checks require offline geometry support") from exc
    except (ValueError, ArithmeticError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_port_bank(request: PortBank) -> dict[str, Any]:
    """按同型号多缸、多气口的实测环面反算每缸共同滚转角，按输入顺序联选弯头预装角。
    base_step 为基板系试装 STEP，配套 bounds_mm 与摘要来自 backing_trial。各实例位姿由调用者提供。
    可选 fit 按缸轴分开检查槽底和凸起区域，考虑缸体偏转、径向游隙、定位及轮廓损失。
    同缸附件共用刚体偏移，异缸独立计入。仅验证接头和出管的外部间隙，缸体自身运动及支承待核。
    复核缸体接触、接头及直管对邻件和彼此的静态间隙。可选导出含直管占位的 STEP。
    角度试算不验证螺纹、锁紧、密封、装拆、弯管或运动。所有结果待审。"""
    from .station_input import _bytes, _part_export, _source_path
    from ..learn.port_bank import screen_bank
    try:
        policy = svc().policy
        path = _source_path(policy, request.base_step, (".step", ".stp"))
        return {"ok": True, **screen_bank(request, _bytes(path, 8 << 20, request.base_sha256),
                                          _part_export(policy, request.cylinder),
                                          _part_export(policy, request.fitting))}
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "port bank requires offline geometry support") from exc
    except (ValueError, ArithmeticError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_design_channel_plate(request: ChannelPlate, drive: SeatDrive | None = None) -> dict[str, Any]:
    """以安装孔列中心为原点，从导向孔轴、开口槽、螺钉及支承边界反求座板和图纸规格。单位 mm。
    开口沿 +X，安装孔列沿 Y。筛查倒角后净壁、背边悬出及盲孔螺钉，校核图纸布局。
    可选 backing_layout.sweep 连续检查整组直线行程和越程，受阻或无法确认时拦截该候选出图。
    可选 drive 重读产品和流程，绑定同一工位的气缸实例与候选型号。先核验分段时间，
    按候选 neck、成品偏差和游隙从给定系列反求共用导向孔及槽宽，固定安装孔列和槽根端距。
    可选 drive.extension 按项目孔边距预筛值和指定净壁中的较大值，向上取整试加长前端，保留后缘。
    带 trace 且同一座型覆盖轮访执行器时，drive.exchange_screen 对比各组合的时序、导向配合与前端净壁。
    该对比固定原槽端。所选组合在原端距下无解时，可用 drive.relief 在指定范围内向安装孔列加长槽。
    max_end_mm 为导向轴到封闭槽端上限，increment_mm 为从原槽端起算的步长，basis 记录允许调整的依据。
    先取最小可行端距，再取系列内最窄槽宽，原报价失效。配合通过后仍须复核座板、安装孔和邻件。
    仅作筛选，不替换型号。时长变化须先更新工序和分段再重排。原工位有超时则不生成图纸。
    试算仅生成待审试件。未提供 installations 时不验证气缸实体与装拆，不能套用其他工位结论。
    installations 按原座导向孔和实测孔列定位，核对邻件静态干涉和指定间隙。withdrawal 试查拆紧固件后沿局部 X 直退。
    fitting_orientation 依气口与接头贴合环试选预装角，保留螺纹交叠疑点，另核锁紧、密封及气管。
    guide_fit 从气缸定位段及槽内肩部实位截取实体，核对径向游隙、轮廓损失和接头角误差范围。
    可用 guide_fit.pose 试算绕槽底孔心的倾斜和正向净抬升，联查导向、肩部、弯头和直管。不能据此确认贴合或预紧。
    guide_fit.support 按槽底与缸肩真实平面、退让边和孔轴偏心校核连续支承环。倾斜或净抬升时不能认定整圈贴合。
    mount_support 用实位基板核对安装面、每孔连续支承与后悬，另查列内螺纹孔出口。单位载荷反力下界不代表许用载荷。
    backing_layout 从单实体 STEP 的同面盲孔排布一个或多个座板，核对每座支承与座间净距。可独立使用或与 installations 联查。
    backing_layout.neighbors 按基板坐标登记需避开的单实体 STEP 邻件，逐座查净距、穿透及安装面额外贴合，计入工具扫掠和基板试装导出。
    backing_layout.relief 可对单一净距不足的通孔锁紧邻件试铣侧边。按基板系给侧面及进刀端外法向，指定解析后的毛坯序号。
    neighbor_trial 仅提供原零件坐标中的独立试件，须另存并重报路径和摘要再试装。未核实强度、刀具可达性及实机运动。
    邻件 through_mount 核对一组基板沉孔及邻件通螺纹底孔，按螺钉头和杆部包络反算共用平移区间。仅建议试移，复算须重报位姿。
    fork_joint 从推件 STEP 复核半圆底开口、接头颈部侧向进退及挡肩轴向窗口，可与安装孔组联求调节范围。型号冲突保留待核。
    可加 shoulders 分端分叉臂核算平面搭接，并扫查轴向贴靠及脱杆后三段包络沿槽口直退。仅限登记实体，不证明承载或整机可拆。
    邻件给 saved_coupler 时按 identity 的摘要重读 SW 保存显示数据，试验包络低估风险时停止。
    hex_key 逐孔联查全部工位的螺钉进退与扳手连续转角，按拆管后试算。backing_key_export 仅导出基板局部检具。
    key_recess_sizes_mm 可给出允许的沉孔直径，头部进退余量不足时另试最小可用直径，重算余壁和全部工位，改后价格待核。
    export_step 可返回复开的试装体，攻丝孔按底孔表示。需另核支承、配合、承载和实际装配。"""
    try:
        from .station_input import channel_backing, channel_installation, inspect_saved_coupler, intake

        def design(q):
            return design_channel_plate(
                q, load_installation=lambda design, ref: channel_installation(svc().policy, design, ref),
                load_backing=lambda ref: channel_backing(svc().policy, ref),
                inspect_coupler=lambda *args: inspect_saved_coupler(svc().policy, *args))

        if drive is None:
            return {"ok": True, **design(request)}
        report = intake(svc().policy, drive.product, drive.process, drive.snapshot, drive.station)
        return {"ok": True, **design_actuator_seat(request, drive, report["allocation"], design)}
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP output requires offline geometry support") from exc
    except (ValueError, ArithmeticError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_round_stock(request: StockCheck, section: RoundSection | None = None) -> dict[str, Any]:
    """核对圆管、棒料及工序。section 可按 STEP 摘要和外圆柱面在三处核对指定内外径。局部截面不确定采购形式。"""
    result = check_stock(request)
    if section:
        from ..learn.round_section import sample
        from .station_input import _bytes
        from .thread_review import _source_path

        path = _source_path(svc().policy, section.step.file, (".step", ".stp"))
        data = _bytes(path, 64 << 20, section.step.sha256)
        try:
            result["section_check"] = sample(data, section, request)
        except (ValueError, RuntimeError, OverflowError) as exc:
            raise CadError(SPEC_INVALID, str(exc)) from exc
        if not result["section_check"]["all_sampled_match"]:
            message = "截面与指定内外径不一致，复核偏心、开孔、焊接部位与截取位置"
            result["issues"].append(message)
            result["findings"].append(dict(code="sample_mismatch", message=message,
                                           evidence_ids=[result["evidence"][-1]["id"]]))
    return result


@mcp.tool(annotations=RO)
@safe
def cad_plan_edge_stock(request: EdgeStock) -> dict[str, Any]:
    """固定矩形件孔系试算直边余壁，可用 cross_cut 同时筛查正交贯穿多边形切口的投影间距。
    cross_cut.bevel 可联动全宽斜面落差，筛查角度范围、圆角后直段和端面余量。trial 从 0 起，
    按跨度、切口参数改变量、落差改变量依次择小。实体、装配、强度和斜面功能须另核。"""
    try:
        return plan_edge_stock(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_linear_chain(request: LinearChain) -> dict[str, Any]:
    """核对共线总尺寸与各分段的极限尺寸。区分参考、单注和 GB/T 1804-2000 表 1 未注线性尺寸。"""
    try:
        return plan_linear_chain(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_radial_pockets(request: RadialPocketStudy) -> dict[str, Any]:
    """试筛均布梯形单腔或带中肋的矩形双腔。按圆角与厚度链复核切除惯量及条带比，可核对轮缘、相邻腔和圆孔投影余壁。整盘和中肋刚度需另核。"""
    try:
        return plan_radial_pockets(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_compare_rotary_payloads(request: PayloadStudy) -> dict[str, Any]:
    """按工位枚举互斥装载状态，对同位增载的两套回转装配分别检查惯量降幅和候选质心偏轴距离。仅供试算。"""
    return compare_rotary_payloads(request)


@mcp.tool(annotations=RO)
@safe
def cad_compare_rotary_groups(request: RotaryComparison) -> dict[str, Any]:
    """同轴同安装位逐一配对两套随动件，按候选减基线给出质量和惯量变化。指定降幅时另算相同惯量预算，负值为缺口。仅供试算。"""
    return compare_rotary_groups(request)


@mcp.tool(annotations=RO)
@safe
def cad_compare_rotary_options(request: InertiaStudy) -> dict[str, Any]:
    """同材料、同位姿、同毛坯的减重试算。按整组惯量降幅和径向重心位移筛选，优先追加去料最少的方案。
    trial 是从 0 起的候选下标。不会验证毛坯、接口、刚度、强度、动平衡或加工成本，须复建复验。"""
    try:
        return compare_rotary_options(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_assembly_revision(request: AssemblyRevision) -> dict[str, Any]:
    """按独立实例清单替换同一装配规格内所有直接引用。阵列按实际展开名核对。
    返回新图号试装规格，不改原档。须复核子装配、实际文件、构型、基准、干涉与明细。"""
    try:
        return plan_assembly_revision(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_rotary_layout(request: RotaryLayout) -> dict[str, Any]:
    """按装配坐标系下首站零件的刚体矩阵绕指定轴等分布置。平移 mm，方向 ±1，once 中的组件只放一次。
    返回可供 cad_build_assembly 试装的 assembly 规格，须另验零件来源、安装、干涉与运动净距。"""
    try:
        return plan_rotary_layout(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_cam_index(request: CamIndex) -> dict[str, Any]:
    """匀速连续凸轮每输入一转等分前进一站，按输入轴各档转速范围联算周期、分度和停歇。
    pattern 可按声明的回转方向核同构型载具的位置和朝向。低速核周期，高速核停歇和摆线负载。资料不全或型号冲突时只列可算项目，禁止放行。"""
    return plan_cam_index(request)


@mcp.tool(annotations=RO)
@safe
def cad_plan_index_cycle(request: IndexCycle) -> dict[str, Any]:
    """固定周期内一次摆线分度，按最大负载惯量及全周期外力矩上界筛选输出轴能力。load.states 须为空。
    仅用于能单独调分度时间的机构。连续凸轮请用 cad_plan_cam_index。只延长分度时间并保留必要停歇。无候选只算需求，有候选先核限值，报价齐全再比总成本。
    限值须适用于输出轴全速域正反向，不得填电机铭牌。仅供试算，不控制设备。"""
    return plan_index_cycle(request)


@mcp.tool(annotations=RO)
@safe
def cad_plan_rotary_drive(request: RotaryDrive) -> dict[str, Any]:
    """按装配零位和随动清单汇总定轴负载惯量，试算离散位姿的输出轴驱动力矩、功率和动能区间。
    使用 kg、mm、rad、s、N·m。空工况只汇总惯量和重力矩幅值。不含传动换算、选型或连续峰值保证。"""
    return plan_rotary_drive(request)


@mcp.tool(annotations=RO)
@safe
def cad_prepare_moving_mass(request: MovingMass) -> dict[str, Any]:
    """核对独立随动清单与活动叶件，按文件哈希和配置列出缺测项。输入刚体矩阵平移单位 mm。
    可选 assembly_check 对照同一活动叶件整组的独立 CAD 质量和重心。装配系重心以 mm 给出，覆盖或超差暂停汇总。
    可选 physical 按实例绑定实物质量和重心读数，限平移，不得用于转动惯量。
    可选 catalog 复核型号、单件或按长度折算的质量范围，冲突时暂缓汇总。
    读数齐全后按各实例位姿汇总质量和随动系重心，生成 rail_mount.translation 所需的 parts 和 moving_instances。
    density_sensitivity 仅试算同名库密度变化对总质量和重心的影响。无库项及实物称重保持原值，原选型输入不变。"""
    try:
        return prepare_moving_mass(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_slide_drive(request: SlideDrive, contact: DriveContact | None = None) -> dict[str, Any]:
    """按单导轨纯平移工况反算驱动力与导轨载荷。随动系 X 沿驱动，输入 mm、N、N·mm、kg、m/s²。
    y_mm、z_mm 是驱动线名义区间。分别最小化含驱动位置偏差的两项峰值弯矩，另列绕 X 力矩。
    difference_from 要求同一随动组、姿态和加速度。缺质量证据时仅给相对增量，不能用作选型载荷。
    contact 可用随动件 STEP 核对 +X 极面上圆形接触区的边距和实体厚度。不检查执行器可装性、强度、寿命或运动安全。"""
    try:
        result = plan_slide_drive(request)
        if contact:
            from .station_input import check_drive_contact
            check_drive_contact(svc().policy, request, contact, result)
        return result
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_joint_loads(request: JointLoadPlan) -> dict[str, Any]:
    """对刚性接合面、等刚度且持续贴合的平面螺钉组，按装配坐标分配偏心载荷和转动惯性载荷。
    输入单实体质量读数、位姿及离散同时工况，单位 mm、N、N·mm、kg、m/s²、rad/s、rad/s²。
    螺钉下标从 0 起。按各工况最不利分量包络试算预紧，不验证实际刚度、工况完备性或强度。"""
    try:
        return plan_joint_loads(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_groove_joint(request: GrooveJoint, seat: DrawingJob, post: DrawingJob,
                          screws: ScrewScreen | None = None,
                          tooling: CounterboreTooling | None = None) -> dict[str, Any]:
    """按贯穿直槽、反面沉孔及柱端盲螺纹孔组推算固定装配和安装位，输入两份零件出图任务。
    post_width_axis 为柱宽局部轴，width_direction 指该轴对底座槽宽轴的正负方向。由图纸读取带符号偏差。
    可选 screws 提供同族候选与误差依据，安装位和盲孔牙深取自两件。攻牙及底孔误差须分别覆盖图示偏差。配合或候选筛选失败时 assembly 为空。
    post_cross_webs 逐对复核立柱盲孔和正交通孔。指定 min_cross_web_mm 后，无法判定的孔对阻止装配。cross_position 按孔组径向偏移及基准转换核对净距下界。
    可选 tooling 针对共同沉孔通道，联合检查螺钉随动和固定螺钉时工具单独退出。
    tooling.neighbors 可提供邻件外廓盒，逐孔筛查工具包络后比价。
    tooling.alternate_follow_mm 可另比较最多八个行程，follow_comparison 不改变原试装。
    仅作试装规划，另验原生干涉、孔壁、紧固、工艺和载荷。"""
    try:
        return plan_groove_joint(request, seat, post, screws=screws, tooling=tooling)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_groove_options(request: GrooveOptions) -> dict[str, Any]:
    """按 groove_fit 输入以 step_mm 分配所需收紧量。默认冻结柱宽、固定最大槽宽。
    allow_outer_limit_change 允许收紧最大槽宽来限制总间隙。同步允许 allow_post_change 时也可提高最小柱宽。
    require_original_post 和 require_original_groove 分别要求兼容原柱和原槽。先筛互换要求和最小可加工公差带。
    配对报价按四个成品极限尺寸匹配，人民币分计价。
    可行组合报价齐全时按批量总价排序，否则优先保留两件中较低的公差带保留比例。仅供试算。"""
    try:
        return plan_groove_options(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_socket_trial(request: SocketTrial) -> dict[str, Any]:
    """联合筛选平底沉孔螺钉和单柄六角工具，输出公称光杆与直入工具的试装规格。仅检查共同沉孔通道。"""
    try:
        return plan_socket_trial(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_screen_dovetail(request: DovetailFit) -> dict[str, Any]:
    """对称燕尾副共肩贴合截面预筛。原图上下偏差按带符号值输入，缺项留空。输出槽底、颈宽及斜面水平单侧间隙。"""
    try:
        return screen_dovetail(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_review_mate_notes(request: MateReview) -> dict[str, Any]:
    """按当前装配两端的完整图号核查逐页配作说明，保留异版、否定、漏标和多来源线索。仅作复核。"""
    try:
        return review_mate_notes(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_screen_thread_wall(request: ThreadWall) -> dict[str, Any]:
    """仅凭同一孔口的攻牙深度及相贯点深度，估算最长连续孔壁的上限。单位 mm。不能证明有效牙长或接头插深。"""
    return screen_thread_wall(request)


@mcp.tool(annotations=RO)
@safe
def cad_screen_thread_fit(request: ThreadFit) -> dict[str, Any]:
    """核对内外螺纹配作图号、直径、螺距、旋向、线数及轴向窗口。单位 mm。完整牙段未知时留空，不用钻深代替。交叉孔传入 internal_wall 核对断牙，退刀槽传入 internal_relief 核对牙段、径向间隙和台阶。"""
    return screen_thread_fit(request)


@mcp.tool(annotations=RO)
@safe
def cad_plan_socket_access(request: SocketAccess) -> dict[str, Any]:
    """试算内六角直入及撤出。以端面为原点向外分层，单位 mm。按预装和合装分别比较候选工具。
    removal 表示螺钉跟随工具整体抽出，withdrawal_mm 仅为随后的相对退出量。需计入各层轴向和径向偏差。
    preassembly 和 installed 是满足几何条件的最低费用候选下标，无解为 null。未验证扭矩或承载。"""
    return plan_socket_access(request)


@mcp.tool(annotations=RO)
@safe
def cad_plan_socket_sweep(request: SocketSweep) -> dict[str, Any]:
    """生成内六角工具的直线扫掠包络。指定 removal 时从沉孔肩部开始，包含螺钉头和工具跟随段。
    未指定时只检查端面外工具插拔。hold 也可输出反例。螺纹和肩部以下的杆部须另验。
    可选 sections 按各安装位的同轴实料截面复算包络重叠体积及装配形心，接触或重叠均保留 hold。
    可选 neighbors 逐段筛查直线扫掠体，支持斜向孔及带实例位姿的局部外廓盒。
    每次只检查一个工具，排除其他虚拟工具的相互干涉。仍需独立核对实物和整机。"""
    try:
        return plan_socket_sweep(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_service_route(request: ServiceRoute) -> dict[str, Any]:
    """比较刚性子组多段直线拆出方案。每段沿一个世界轴，位置为增量 mm。包围盒按 xmin,xmax,ymin,ymax,zmin,zmax。
    终点检查外侧圆柱空间及额外退出行程，触碰待核。先决条件未证实时不选方案。只读，不能批准投产。"""
    return plan_service_route(request)


@mcp.tool(annotations=RO)
@safe
def cad_search_service_route(request: ServiceSearch, saved: AssemblySpec | None = None) -> dict[str, Any]:
    """在累计位移界限及目标区内按给定步长反求刚性子组的低费用路径，单位 mm。每步查连续扫掠和槽口，终点查退出空间。
    saved 可提供同实例的固定姿态装配，返回独立诊断规格。原位相切或前提未核实的试算保留 hold，不能批准投产。"""
    try:
        return search_service_route(request, saved)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


# ---------- 目标 ----------
@mcp.tool(annotations=RO)
@safe
def cad_list_targets() -> dict[str, Any]:
    """列出可用的 CAD 目标（CAD 类型、版本、节点、状态）。sw_reconnect 仅列出可复查的原进程，未证明当前可用。"""
    return svc().list_targets()


@mcp.tool(annotations=WR)
@safe
def cad_reconnect_sw(target: str) -> dict[str, Any]:
    """仅对 cad_list_targets 返回的 sw_reconnect 目标重试初次连接。保留原 SW，绝不另启进程。
    只接受已解锁且空闲、无文档的原进程。成功后恢复该目标，不重放命令或切换已有默认目标。"""
    return svc().reconnect_sw(target)


@mcp.tool(annotations=RO)
@safe
def cad_select_target(target: str) -> dict[str, Any]:
    """设置默认 CAD 目标（新变更会话使用）。"""
    return svc().select_target(target)


@mcp.tool(annotations=RO)
@safe
def cad_get_capabilities(target: str | None = None) -> dict[str, Any]:
    """查询目标对各能力的支持级别（full/partial/none）。不支持的能力不要尝试。"""
    return svc().capabilities(target)


# ---------- 变更会话 ----------
@mcp.tool(annotations=WR)
@safe
def cad_change_begin(project: str, sources: list[str] | None = None, target: str | None = None,
                     base_revision: str | None = None, base_delivery: str | None = None,
                     reference_map: dict[str, str] | None = None, include_references: bool = False,
                     output_dir: str | None = None) -> dict[str, Any]:
    """开启隔离变更会话。必须传 output_dir，图纸保存到那里：填 AI 软件当前项目文件夹的绝对路径，没有就问用户存哪里。
    返回的 model_dir（原生模型、工程图、规格）和 export_dir（PDF、STEP、BOM）是实际目录，发布版本在 output_dir/发布/ 下；
    已有的同名项目文件夹不会被覆盖，会改用 项目名-2 等。续版不传时沿用上一版的 output_dir。
    base_revision 从该项目的已发布版本恢复规格、原生文件和已归档的图纸 PDF。
    restored_pdfs 返回经 SHA-256 校验后复制到工作区的 PDF 路径。sources 可导入其他已有文件。
    restored_calculation_files 返回从归档或交付包校验后恢复的选型计算文件。
    SolidWorks 新导入可用 reference_map 将旧版本保存的绝对引用路径映射到 sources 中已核实的源文件绝对路径。
    include_references=true 时递归导入 SolidWorks 装配和图纸保存的模型引用，并核对工作副本重绑。自动导入的源路径见 imported_references。
    base_delivery 可使用当地 cad_receive_delivery 返回的目录续改。使用该参数时留空 base_revision。
    从交付包续改时，CAD 会重新导出工作区图纸并核对收到的 PDF。通过后返回 restored_drawing_print_verifications。
    含形位公差核验记录的图纸会在工作区重读原生框格并核对已识别的引线目标，结果见 restored_drawing_tolerance_verifications。
    含已核验 BOM 的交付包会在工作区重新核对原生明细。基准工作簿路径见 restored_bom_workbooks。
    SolidWorks 和 Creo 的 restored_native_models 返回原生零件、装配和关联工程图的工作区相对路径。用 cad_edit_existing 修改零件或装配。
    SolidWorks 和 Creo 按归档记录校验共享库件。external_native_references_verified 表示归档包含外部引用校验记录。"""
    return svc().change_begin(project, sources, target, base_revision, base_delivery=base_delivery,
                              reference_map=reference_map, include_references=include_references,
                              output_dir=output_dir)


@mcp.tool(annotations=RO)
@safe
def cad_change_status() -> dict[str, Any]:
    """当前会话：模型列表、检查点、提交门禁状态。"""
    return svc().change_status()


@mcp.tool(annotations=WR)
@safe
def cad_checkpoint(label: str = "") -> dict[str, Any]:
    """打检查点（工作区快照），之后可回滚到这里。"""
    return svc().checkpoint(label)


@mcp.tool(annotations=DESTRUCTIVE)
@safe
def cad_change_rollback(to: int = 0) -> dict[str, Any]:
    """回滚到检查点（0 = 会话开始）。之后的修改会丢弃。"""
    return svc().rollback(to)


@mcp.tool(annotations=COMMIT)
@safe
def cad_change_commit(revision: str, description: str = "", by: str = "", verify_assembly_bom: bool = False,
                      step_models: list[str] | None = None, verify_drawing_views: bool = False,
                      verify_drawing_freshness: bool = False, verify_drawing_tolerances: bool = False,
                      verify_native_layout: bool = False, verify_drawing_dimensions: bool = False,
                      flat_dxf_models: list[str] | None = None) -> dict[str, Any]:
    """把工作区发布为新修订版本（不可覆盖）。门禁（再生无错、规则无 error、图纸无 error、装配实体干涉已查）不通过会被拒绝。
    设计项目件须工程师签署过图纸门；干涉豁免同样须工程师签署。未签署的单件发布记“图纸未经签署”。
    配置 drawing_delivery_baselines 的项目会重新核对版次、实例来源、文件、主图及补图，有差异时拒绝发布。
    若另指定 study_sha256，提交前按节点留存的 v2 排图清单复核所列自制件、主图与补图规格。试算匹配不代表投产批准。
    description 为更改内容（写进图纸更改记录表；首版可省略），by 为更改人。图纸标题栏自动写入版本号。
    published_files 按会话模型名返回归档内的实际文件名，包含 Creo 保存的迭代号。
    SolidWorks 和 Creo 校验包内引用，从写入修订号后的登记工程图导出 PDF，published_pdfs 返回归档路径。
    SolidWorks 装配图发布时从最终归档原生图回读圆圈序号，在归档 PDF 检查越框、圆圈重叠及印刷错号或缺号。检出问题时撤回该修订版。
    明细表网格可配准时，按原生单元格核对 PDF 中的序号、图号及数量等列。确认错值或缺值时撤回发布。
    verify_drawing_views=true 逐个检查登记工程图的计划视图区是否有完整可见的图形，verified_drawing_views 返回通过的视图。
    verify_native_layout=true 从最终归档的 SolidWorks 或 Creo 单页工程图读取原生投影法、纸幅和视图轮廓，核对是否符合登记规格及纸面边界。
    verify_drawing_dimensions=true 同时核对原生布局，并比较工作图纸和归档图纸的总体尺寸及轴段长度。任一图使用 overall_plus_minus_mm 或 overall_deviations_mm 时自动开启整版核对。尺寸、指定公差、关联或原生标识不符时撤回整版。verified_drawing_dimensions 返回通过的归档图纸文件名。
    verify_drawing_freshness=true 从最终归档位置在内存再生工程图，比较原生内容及打印图面，变化时撤回整版发布。
    verify_drawing_tolerances=true 从最终归档位置读取可见原生形位公差框格、基准标记及局部粗糙度符号，与登记出图方案逐项核对。verified_tolerance_drawings 返回通过的图纸文件名。
    已有原生工程图改版后，native_drawing_pdfs 按归档图纸文件名返回配套 PDF，并校验其原生输入和 PDF 的 SHA-256。
    native_models 按模型名返回本版接续的原生文件及类型。随这些模型恢复的图纸会写入当前修订号。
    SolidWorks 和 Creo 还记录 external_native_sha256 中的共享库文件路径及 SHA-256，包括外部子装配的引用件。
    verify_assembly_bom=true 会在归档路径重开装配图，核对顶层明细与装配实例，并随包发布带图纸序号的 XLSX。
    published_boms 按图纸归档文件名返回工作簿路径。任一装配图核对失败时，整个版本可修正后重试。
    step_models 可指定随版交付 STEP 的已登记零件和装配名。平台使用 policy.step_validator_config 中的 FreeCAD 重建规格并校验导出实体和装配位姿。
    published_steps 按源原生文件名返回校验通过的 STEP 路径。任一 STEP 校验失败时，整个发布可修正后重试。
    SolidWorks 的 flat_dxf_models 指定随版交付展开 DXF 的已登记钣金件。平台从归档原生零件导出并校验毫米单位、平面图元和源模型校验和。
    published_flat_dxfs 按源零件文件名返回展开文件路径。导出或校验失败会撤回整版。
    published_calculation_files 按归档相对路径记录选型计算文件的 SHA-256。
    specs_reusable 表示整套已归档规格能否续用。native_only_models 列出需要用原生文件续改的模型。"""
    return svc().commit(revision, description, by, verify_assembly_bom=verify_assembly_bom, step_models=step_models,
                        verify_drawing_views=verify_drawing_views, verify_drawing_freshness=verify_drawing_freshness,
                        verify_drawing_tolerances=verify_drawing_tolerances, verify_native_layout=verify_native_layout,
                        verify_drawing_dimensions=verify_drawing_dimensions, flat_dxf_models=flat_dxf_models)


# ---------- 建模 ----------
@mcp.tool(annotations=RO)
@safe
def cad_drawing_capacity(inspect_solidworks: bool = False) -> dict[str, Any]:
    """查询单项目出图阶段、并行规划容量与内存余量，单位 MiB。原生 CAD 写入只有一路。
    planning_step 为单个预检任务所需余量，standalone_steps 分别列出原生文档及装配预算。
    inspect_solidworks 返回的 memory_snapshot 区分系统提交率 commit_used_percent 与物理占用率 ram_used_percent。
    可选的 pagefile_used_percent 为分页文件当前使用率，configured_gdi_process_quota 为每进程 GDI 配置值。
    单个分页文件可报告历史峰值 pagefile_peak_used_mb。各 SW 进程可报告 solidworks_gdi_peak 和 solidworks_user_peak。
    system_commit_peak_mb 为开机以来的系统峰值。任务准入仍按当前进程可用余量判断，不能据此推断 SW 告警阈值。
    inspect_solidworks 只读采样当前环境可见的 SW 进程、提交量、物理工作集（含共享页）、句柄及 GDI 和 USER 对象数，不连接或启动 SW。not_observed 不能证明桌面未运行。"""
    service = svc()
    adapter = service._target().adapter if service.current or service.active_target else None
    result = service.drawing_pool.status(adapter, change_id=service.current)
    if inspect_solidworks:
        from ..adapters.solidworks.memory import client_memory_snapshot, solidworks_snapshot
        from ..adapters.solidworks.resource_counts import inspection_resources

        result["solidworks"] = solidworks_snapshot()
        if snapshot := client_memory_snapshot():
            snapshot.update(inspection_resources())
            result["memory_snapshot"] = snapshot
    return result


@mcp.tool(annotations=RO)
@safe
def cad_preflight_sw_queue(jobs: list[DrawingJob], assembly: AssemblySpec | None = None,
                           assembly_drawing: DrawingSpec | None = None,
                           frame_left_mm: float = 25.,
                           required_mounting_sites: list[MountingSite] | None = None,
                           delivery_project: str | None = None, delivery_revision: str | None = None,
                           quantity_per_assembly: bool = False,
                           stations: list[StationDrawingJob] | None = None) -> dict[str, Any]:
    """离线预检 cad_draw_parallel 的独立零件批次或自包含单层装配。按 SW 切除方式编译，不连接 CAD。
    多工位时用 stations 代替单个装配参数，每项给 assembly、drawing 和可选 required_mounting_sites。
    共用零件只提交一次。按所有工位合并核对交付清单，按各自装配分别核对单台用量和安装位。
    实机时在同一变更项目内先生成共用件及其图，再依次建各套装配和装配图，最后统一审图。
    空图号或不同来源共号时停止。仅进 BOM 的附件可按本地库解析。
    整批交付时传 delivery_project 和可选 delivery_revision，按策略的独立清单比对全部图纸与展开实例。
    quantity_per_assembly=true 时按单台装配 BOM 核对零件图 Quantity 数字属性。批量采购图不适用，打印另核。
    SW 内嵌 GB 横版 A2/A3 零件图可设 title_block.QuantityLayout=GBAboveDescription，在名称上方空格印单台用量。
    禁用剖视且出现 D015 时，section_option 另试自动剖视，列出未选内部特征组及名义腔底余厚，原输入不变。
    缺少清单或范围不符时返回 hold。离线通过仍需核对原生文件与 PDF。
    零件指定 cylinder_seat 时从解析后的槽、圆角与孔复算 seat_fit，无法确认时暂停。使用 [[=表达式]] 的工程图在 technical_notes 中返回求值后的技术要求。
    可传独立完整孔表 required_mounting_sites，按登记值逐项比对。discovery 中对齐的候选只供核查。
    frame_left_mm 是假设的图框左边距。返回操作计数和问题。nominal_mounting 按实例姿态复核孔段及识别到的贯穿板厚侧缺口，edge_notches 为空不代表无干涉。可在 mounting_sites 及对应独立清单声明 notch_fit，按两端成品偏差和相对偏移上限校核最小间隙。notch_options 给出待复核的尺寸候选，保留独立孔轴清单重新预检。仍需实机检查孔壁、模板、干涉、标注及保存回读。"""
    from .sw_preflight import preflight
    return preflight(svc(), jobs, assembly, assembly_drawing, frame_left_mm, required_mounting_sites,
                     delivery_project=delivery_project, delivery_revision=delivery_revision,
                     quantity_per_assembly=quantity_per_assembly, stations=stations)


@mcp.tool(annotations=WR)
@safe
def cad_draw_parallel(jobs: list[DrawingJob], background: bool = True, assembly: AssemblySpec | None = None,
                      assembly_drawing: DrawingSpec | None = None, resume: bool = False,
                      required_mounting_sites: list[MountingSite] | None = None) -> dict[str, Any]:
    """在当前项目内并行规划所有新零件，按依赖顺序用同一个 CAD 会话建模和出图。
    排队前核对已知模型与装配依赖的图号，重复安装须复用同一来源。
    每种零件传一次 part 和 drawing。可附带装配与装配图，重复件通过组件实例复用。保留检查点，
    可传独立完整孔表 required_mounting_sites，写入前检查登记与零件名义几何，续画必须保留同一清单。
    已配置的项目安装基线自动生效，出图前核对配置，完成前复核独立孔壁测量。
    逐件保存文件与进度。用 cad_job_status 取结果。已锁定 SW 时可在操作边界等待内存恢复。
    超过 memory_wait_s、进程硬上限或取消时停止，不会在等待中重新启动 SW。
    同一会话和 SW 进程中传原参数及 resume=true，核对文件哈希后续画。完成后核对 review，不发布。"""
    service = svc()
    pool = service.drawing_pool
    jobs = [job.model_copy(update={"drawing": job.drawing.for_ai()}) for job in jobs]
    if assembly_drawing is not None:
        assembly_drawing = assembly_drawing.for_ai()
    if background:
        def cancelled():
            current = _jobs.running()
            return current is not None and current.cancel_requested
        return _submit_job("cad_draw_parallel", {"count": len(jobs)},
                           lambda: pool.run(service, jobs, assembly, assembly_drawing, cancelled, resume=resume,
                                            required_mounting_sites=required_mounting_sites))
    return pool.run(service, jobs, assembly, assembly_drawing, resume=resume,
                    required_mounting_sites=required_mounting_sites)


@mcp.tool(annotations=RO)
@safe
def cad_plan_snapshot_assembly(request: SnapshotProject) -> dict[str, Any]:
    """从单件 STEP 和位姿逐一核对安装及检修快照，复核穿入、状态变化与每张图的明细。仅作试装规划。"""
    from .snapshot_project import review

    return review(svc(), request)


@mcp.tool(annotations=WR)
@safe
def cad_build_snapshot_assembly(request: SnapshotProject, change_id: str, input_sha256: str,
                                pid: int, rehearse: bool = True) -> dict[str, Any]:
    """核对固定 SW 实例与原生件版本，在当前变更内导入试样、创建固定装配和图纸并复开核验。
    卸载后核对原生表格、气泡目标和打印证据。须先用 cad_plan_snapshot_assembly 取得摘要。
    默认试建后回退，明确 rehearse=false 才保留。"""
    from .snapshot_project import build

    return build(svc(), request, change_id, input_sha256, pid, rehearse)


@mcp.tool(annotations=WR)
@safe
def cad_build_checked(request: CheckedBuild) -> dict[str, Any]:
    """在当前 change_id 中按依赖顺序新建一批零件、装配和工程图。每步 spec 必须给 kind。
    默认 dry_run 只预检。设 false 后按顺序保存并核对 expect（CAD 体积、质量、三轴尺寸或 PDF 页数），
    同时设 rehearse=true 可真实试建并在成功后也恢复工作区，返回测量和摘要，不交付试建文件。
    零件 step_change 可按活动构型复开导出，并与旧 STEP 上独立重放的改动比较。
    装配步骤 socket_trials 按所列库件和试装材料导入独立 SW 零件，复开比对后以固定位置装入。无牙型，仅供试装。
    socket_sources 可逐编码绑定参考 STEP，预检比较槽形与完整实体，导入前和完成时复查源文件摘要。
    工作区独立零件用 expected_native 绑定版本与构型，并以 workspace_steps 按 file: 引用逐一给出 STEP。
    planned_warnings 列预检警告。workspace_contacts 按计划姿态比对 STEP。require_no_penetration=true 拒绝交叠或覆盖不全，贴合仍待复核。
    执行时从原件导出复核实体、复开核固定实例，发布前复核输入。
    任一步不符即停止并尝试回退整批，核对 error.details.rolled_back。成功也须审图及验证。"""
    return build_checked(svc(), request)


@mcp.tool(annotations=RO)
@safe
def cad_build_history(change_id: str, after_record: int = 0, limit: int = 10,
                      record: int | None = None) -> dict[str, Any]:
    """按当前变更的原始日志行号升序查 cad_build_checked 执行摘要。每页 1 至 50 条，按 next_after_record 续读。
    指定 record 展开单批步骤，不能同时续读。失败行号可交给 cad_review_build_retries。只读，不调用 CAD。"""
    from .build_history import build_history

    return build_history(svc(), change_id, after_record, limit, record)


@mcp.tool(annotations=RO)
@safe
def cad_review_build_retries(change_id: str, failure_record: int | None = None) -> dict[str, Any]:
    """复核当前变更中最近一次 cad_build_checked 执行失败及后续同名批次的实测记录。
    failure_record 可指定从 1 起算的变更日志行号。区分规格、验收条件变更和试建恢复、正式执行。
    仅供检查，不重放或批准交付。"""
    from .build_retries import review_build_retries

    return review_build_retries(svc(), change_id, failure_record)


@mcp.tool(annotations=WR)
@safe
def cad_build_part(spec: PartSpec) -> dict[str, Any]:
    """按零件 spec 建模（新建或按同名覆盖重建）。返回尺寸、质量、孔标注、设计规则检查结果。
    SolidWorks 独立零件可返回 part_recovery。保存其中 change_id、sha256，另开同项目会话后可用 cad_restore_part 恢复。
    基准：草图在 XY(Z=0)，实体向 +Z；面名 top/bottom/front(-Y)/back(+Y)/left(-X)/right(+X)。"""
    return svc().build(spec)


@mcp.tool(annotations=WR)
@safe
def cad_restore_part(change_id: str, sha256: str) -> dict[str, Any]:
    """在本机同一项目、同一 SolidWorks 目标及版本的新变更中恢复独立零件，参数取自原 cad_build_part 返回的 part_recovery。
    原工作区须保留。不要先通过 sources 导入同名文件。核对原生文件、规格和副本摘要，冷读质量、体积、外形并重跑规则。
    不覆盖已有模型，不重建零件，不恢复装配、工程图或旧审核结论。恢复后可直接 cad_build_drawing 并重新审图。"""
    from .part_recovery import restore_part

    return restore_part(svc(), change_id, sha256)


@mcp.tool(annotations=WR)
@safe
def cad_restore_part_drawing(record: ReviewedSheet, spec: DrawingSpec) -> dict[str, Any]:
    """恢复同项目同目标的单页 SW 零件图。先恢复原零件，record 给旧审图 JSON 路径、摘要和图名，spec 给本轮完整规格。
    要求原生零件、两份规格、版次及设计签名一致。仅重绑副本，复开核引用、标注和重印内容后才登记。
    不覆盖同名文件，不沿用旧审批。仍需在当前会话核对单套用量、cad_prepare_review 和 cad_validate。"""
    from .drawing_recovery import restore_part_drawing

    return restore_part_drawing(svc(), record, spec)


@mcp.tool(annotations=WR)
@safe
def cad_build_assembly(spec: AssemblySpec, background: bool = False) -> dict[str, Any]:
    """按装配 spec 建装配：组件用 CS_ 坐标系对齐定位（align → to + offset/rotate），可线性阵列。返回 BOM 和初步干涉。
    SolidWorks 可用 mounting_sites 声明独立安装基准。沉孔需给出座径和座深，普通通孔需明确 hole_type="plain" 并用 web_mm 指定全长。检查 measured.mounting 和 rules.passed，A008 表示安装孔壁未匹配。
    对有独立依据的结合面偏心圆槽，另给 clearance_groove 的 basis、offset_mm 和 radius_mm。偏置从孔中心指向槽轴，采用装配坐标。
    insert_sites 声明平底孔与圆柱嵌件的名义贴底位置。A009 时核对 measured.insert.sites 的端面间隙和凸出量。
    大装配（零件实例 > 200）返回精简结果，全量写入工作区文件；结构用 cad_get_structure 分页读。
    background=true：后台执行，立即返回 job_id（大装配可能超过客户端工具超时），用 cad_job_status 取结果。"""
    if background:
        return _submit_job("cad_build_assembly", {"name": spec.name}, lambda: svc().build(spec))
    return svc().build(spec)


@mcp.tool(annotations=WR)
@safe
def cad_build_drawing(spec: DrawingSpec, background: bool = False) -> dict[str, Any]:
    """按出图 spec 生成工程图：自动选图幅比例、视图、总体尺寸、孔坐标与孔标注、技术要求、标题栏、明细表，并做出图检查。
    装配图：明细表放不下时标题栏左边续排或 A4 续页（preview_pages）；序号自动选分得最开的视图。
    SolidWorks 新建装配图保存重开后校验首次 PDF 的纸幅、计划视图、明细表排版及可识别的单元格内容。
    SolidWorks 会测量可识别的原生左内框并据此排版，测量与实际使用的边距见 drawing_frame_inspection。
    首次 PDF 的 balloon_frame_print 记录圆圈留边、相邻间隙及印刷序号比对。检出越框、重叠、错号或缺号时停止交付。
    通过时返回 drawing_pdf 和 drawing_pdf_inspection，校验失败时保留上一次的工程图与 PDF。
    build_preview.pages 只取本次构建结束后的 PDF 快照，含逐页 PNG 和摘要。审图交付另取 cad_prepare_review。
    background=true：后台执行，立即返回 job_id，用 cad_job_status 取结果（大装配出图）。"""
    spec = spec.for_ai()
    if background:
        return _submit_job("cad_build_drawing", {"name": spec.name, "model": spec.model}, lambda: svc().build(spec))
    return svc().build(spec)


@mcp.tool(annotations=WR)
@safe
def cad_build_missing_part_drawings(names: list[str] | None = None, overrides: list[DrawingSpec] | None = None,
                                   dry_run: bool = False, background: bool = False) -> dict[str, Any]:
    """为缺图的登记自制件补画工作图。names 接受登记的零件和装配名，省略时检查整个会话。
    overrides 为各件的 DrawingSpec。dry_run=true 返回拟出图规格和跳过原因。已登记的图纸和有实际引用的导入图纸计入覆盖。
    原生件缺少规格、模型待更新或输出名被占用时，在 skipped 中定位。批次内出图失败恢复到检查点。
    external_drawing_checks 按文件列出装配引用位置、待核出图状态 pending 和交付问题 issues。外部件不会自动补图。
    invalid_registered_drawings 列出需要修复的登记图纸，保留已有文件。
    出图后调用 cad_prepare_review 核对原生关联和最终 PDF。background=true 返回 job_id。"""
    if background:
        return _submit_job("cad_build_missing_part_drawings", {"names": names, "dry_run": dry_run},
                           lambda: svc().build_missing_part_drawings(names, overrides, dry_run=dry_run, ai_authored=True))
    return svc().build_missing_part_drawings(names, overrides, dry_run=dry_run, ai_authored=True)


@mcp.tool(annotations=WR)
@safe
def cad_build_missing_drawings(names: list[str] | None = None, overrides: list[DrawingSpec] | None = None,
                               include_subassemblies: bool = False, dry_run: bool = False,
                               background: bool = False, quantity_per_assembly: bool = False) -> dict[str, Any]:
    """批量补齐登记装配及自制件的工作图。省略 names 时选取顶层装配和会话内的自制件。传入装配名会包含其下各层自制件。
    names 也可直接指定登记零件与子装配。include_subassemblies=true 时一并补齐范围内所有登记子装配的缺图。
    quantity_per_assembly=true 时 names 限一个装配，按其各层登记实例数量填写新图 Quantity。仅表示单台用量，标题栏打印另核。
    overrides 为各件 DrawingSpec。dry_run=true 只预检。保存已有工程图，检查装配及关联模型的版本，出图失败时按批次回滚。
    missing_part_drawings 和 missing_assembly_drawings 列出登记模型的剩余缺图。external_drawing_checks 按文件列出装配引用位置、
    待核出图状态 pending 和交付问题 issues。外部件不会自动补图。invalid_registered_drawings 列出需要修复的登记图纸，
    保留已有文件。完成后用 cad_prepare_review 复核。
    background=true 返回 job_id。"""
    def build():
        return svc().build_missing_drawings(names, overrides, include_subassemblies=include_subassemblies,
                                            dry_run=dry_run, ai_authored=True, quantity_per_assembly=quantity_per_assembly)

    if background:
        return _submit_job("cad_build_missing_drawings", {"names": names, "include_subassemblies": include_subassemblies,
                                                          "quantity_per_assembly": quantity_per_assembly, "dry_run": dry_run},
                           build)
    return build()


@mcp.tool(annotations=WR)
@safe
def cad_set_parameters(name: str, updates: dict[str, float | str], preserve_native: bool = False,
                       dry_run: bool = False, atomic: bool = False) -> dict[str, Any]:
    """修改模型驱动参数（值或表达式），自动重建该模型及依赖它的装配/工程图。
    SolidWorks 和 Creo 可用 preserve_native=true 原位更新普通通孔矩形板的独立板厚、已登记直肩阶梯轴的原生尺寸，或固定组件的定位参数。
    原位更新时核对原生模型、装配位姿、实体干涉、关联尺寸和视图轮廓，并校验导出的 PDF。写入后的校验失败会回滚。
    dry_run=true 仅预检，返回受影响模型、预计图纸尺寸和规则结果。原位预检会读取当前原生文件并检查其视图空间和关联尺寸。
    atomic=true 预检通过后再写入。任一依赖模型再生失败或规则不通过时恢复整个工作区，成功后返回可回到更改前的检查点。"""
    return svc().set_parameters(name, updates, preserve_native=preserve_native, dry_run=dry_run, atomic=atomic)


@mcp.tool(annotations=WR)
@safe
def cad_set_project_parameters(updates: dict[str, dict[str, float | str]], dry_run: bool = False,
                               require_clear_assemblies: bool = False, verify_drawing_pdfs: bool = False,
                               verify_drawing_dimensions: bool = False, preserve_native: bool = False,
                               verify_sheet_metal_dxfs: bool = False, recalculate_bound: bool = False) -> dict[str, Any]:
    """按模型名称提交同一工作区内多个已登记零件或装配的驱动参数。
    dry_run=true 用合并后的规格预检，返回计划顺序、各模型规则结果和预计工程图尺寸。
    装配的 parameter_links 自动传播驱动尺寸，linked_changes 列出受影响的公式。只写源参数。
    recalculate_bound=true 在规格重建时复算与修改参数绑定的计算书，预检先看结果和警告。
    写入时按依赖顺序重建，每张受影响的工程图只重建一次。整个批次使用一个检查点，失败时恢复工作文件和登记规格。
    SolidWorks 和 Creo 可用 require_clear_assemblies=true 要求所有受影响装配通过原生实体干涉检查。
    预检会列出待测装配。正式提交会读取已保存的原生装配和组件，遇到干涉、占位件或不完整的测量时回滚。
    verify_drawing_pdfs=true 从已保存的工程图重新导出 PDF，核对引用、纸幅和各计划视图。
    verify_drawing_dimensions=true 从已保存的原生工程图复核布局及关联尺寸。预检列出 planned_dimension_checks。
    SolidWorks 重建模式可用 verify_sheet_metal_dxfs=true 导出受影响钣金件的毫米展开 DXF，预检列出 planned_sheet_metal_dxf_checks。
    成功后 sheet_metal_dxfs 返回文件及源模型校验和，任一项验证失败时恢复本批次工作文件。
    SolidWorks 和 Creo 的 preserve_native=true 支持同批原位修改已登记直肩阶梯轴、独立板厚驱动的通孔矩形板及固定组件定位。
    装配定位接收数值参数并保持原实例、BOM 数量与约束。建模时可用 place.mode=fixed 请求固定定位。
    原生坐标系配合的组件可跟随定位目标移动，预检通过 follow_occurrence 列出该实例及其目标。
    支持 build_assembly.offset_csys 的节点还可原位修改装配偏移坐标系，预检列出 update_placement_datum。
    原位更新的零件和装配坐标系随版保存校验记录。SolidWorks 和 Creo 在最终归档、交付路径及恢复工作区复核原生 ID 和坐标变换。
    先保存变更零件，再按依赖顺序定位组件并刷新装配和工程图，校验实体干涉、关联尺寸和 PDF。
    任一图纸验收失败时整批回滚。"""
    return svc().set_project_parameters(updates, dry_run=dry_run, require_clear_assemblies=require_clear_assemblies,
                                        verify_drawing_pdfs=verify_drawing_pdfs,
                                        verify_drawing_dimensions=verify_drawing_dimensions, preserve_native=preserve_native,
                                        verify_sheet_metal_dxfs=verify_sheet_metal_dxfs, recalculate_bound=recalculate_bound)


@mcp.tool(annotations=WR)
@safe
def cad_move_plate_holes(name: str, moves: list[HoleMove], dry_run: bool = False) -> dict[str, Any]:
    """按孔组和从 1 开始的规格序号修改矩形通孔板原生位置，更新关联装配和工程图。dry_run 预检。
    SolidWorks 和 Creo 检查装配实体干涉，并在保存和重开时核对同一工程图的原生形位公差。异常会回滚改版。
    drawing_verification 返回复核数量、图纸路径及 SHA-256。drawing_pdfs 返回已校验的工作区 PDF 路径。"""
    return svc().move_plate_holes(name, moves, dry_run)


# ---------- 读取 ----------
@mcp.tool(annotations=RO)
@safe
def cad_get_model(name: str) -> dict[str, Any]:
    """读取模型：spec、解析结果摘要、规则发现、（装配）BOM、（图纸）尺寸清单。"""
    return svc().get_model(name)


@mcp.tool(annotations=WR)
@safe
def cad_build_frame(spec: dict[str, Any]) -> dict[str, Any]:
    """铝型材机架：给 name/part_no/title、width/depth/height（外形 mm）、profile（默认 PRF-4040）、
    levels（横梁层中心高度，默认底层+顶层）、bracket（角码，默认 BRK-4040），生成立柱+横梁装配并建模。
    返回下料清单 cut_list、型材总长、BOM（含角码/T 螺母/螺钉）。之后可用 asm:<name> 把机架装进总装，
    或在其上加安装板（坐标原点在机架底面中心）。
    construction="welded" 生成方管焊接机架（section 默认 SHS40x3，feet 地脚板），作为一个焊接件零件，
    返回切割清单；之后可 cad_build_drawing 出焊接件图（焊缝符号、切割清单、焊接技术要求）。"""
    return svc().build_frame(spec)


# ---------- 跨 CAD 统一原语：同一组调用、同一种返回，适用于所有目标 CAD ----------
@mcp.tool(annotations=RO)
@safe
def cad_doc_read(file: str) -> dict[str, Any]:
    """读工作区中的现有文件，返回统一文档模型（document：特征、尺寸、变量、方程式、属性、材料、质量、包围盒、组件）
    和统一参数表（parameters：尺寸/全局变量/属性合成一张表，editable=false 时 reason 说明原因）。各 CAD 字段一致。
    文件须先用 cad_change_begin(project, sources=[...]) 复制进工作区；file 为工作区内相对路径。"""
    return svc().doc_read(file)


@mcp.tool(annotations=WR)
@safe
def cad_doc_set(file: str, values: dict[str, float | str], dry_run: bool = False,
                save_as: str | None = None) -> dict[str, Any]:
    """按名字改参数：values = {参数名: 新值}，名字取自 cad_doc_read 的 parameters（不区分大小写）。
    平台自动判断是尺寸、全局变量还是属性；被方程式驱动或从动的尺寸会拒绝并提示改驱动变量。
    之后与 cad_edit_existing 相同：校验 → 重建 → 改前改后对比 → 更新引用它的装配和工程图；dry_run=true 只校验。"""
    return svc().doc_set(file, values, dry_run, save_as)


@mcp.tool(annotations=RO)
@safe
def cad_doc_structure(file: str) -> dict[str, Any]:
    """读现有装配文件的一级组件表：每种零件的文件、编码、实例名、数量（同一文件合并计数），以及零件种数和总件数。"""
    return svc().doc_structure(file)


@mcp.tool(annotations=WR)
@safe
def cad_doc_export(file: str, format: Literal["step", "pdf", "dxf"],
                   view_dimensions: ViewDimensionCheck | None = None) -> dict[str, Any]:
    """把工作区中的现有文件导出为 STEP（零件/装配）、PDF（工程图）或 DXF（工程图/钣金展开），输出到会话 out 目录。
    SolidWorks PDF 可传 view_dimensions，按指定图页、视图、模型及配置核对简单线性尺寸和坐标尺寸的位置、原生值及打印文字。
    仅检查列出的视图，默认每视图列全尺寸。scope=ordinates 时须列全坐标尺寸含各轴零点，其余尺寸见 excluded_dimensions。
    scope=chamfers 核对全部简单 45° C 倒角。value_mm 为单边退距，chamfer_edges_mm 列各处可见斜边的零件坐标端点。
    可给 chamfer_span_mm 沿第三轴核对倒角面有符号延伸量。检查原生关联、几何、数量和 PDF 文字，其他尺寸另核。
    view_dimensions.title_cells 可指定标题栏格线位置与预期文字，检查漏印、跨格及压字。核验失败不替换原 PDF。"""
    return svc().doc_export(file, format, view_dimensions)


@mcp.tool(annotations=RO)
@safe
def cad_find_locator_interfaces(base_file: str, mate_file: str, request: InstalledLocatorPair | LocatorPair) -> dict[str, Any]:
    """从两个工作区零件自动查找成对平底盲孔的侧靠候选，以及底件两段孔与邻件中间一段同轴孔的组合。
    优先给 assembly_file、assembly_configuration、base_instance 和 mate_instance。也可给 base、mate 的摘要、配置与位姿。
    只试等径圆柱和外支承平面，轴向范围取邻件最远投影。不能推断销型、销长或装配功能。"""
    return svc().measure_side_locators(base_file, mate_file, request, discover=True)


@mcp.tool(annotations=RO)
@safe
def cad_measure_side_locators(base_file: str, mate_file: str, request: InstalledSideLocator | SideLocator) -> dict[str, Any]:
    """只读复核底板平底盲孔与相邻实体最外侧平面，文件在工作区。优先给装配文件、活动配置、两个实例路径（用 / 分隔）。
    未提供装配时给 base 和 mate 的文件摘要、配置、实例和位姿。pose 为零件到装配的 4×4 刚体变换，单位 mm。
    projection_mm 是假定伸出量。按侧面真实直线与圆弧边界计算投影区间。正间隙为分离，负间隙表示越过支承平面。
    assembly_pose_verified 只说明位姿是否来自实读装配。未验证销用途、孔径配合、承载或全装配干涉。"""
    return svc().measure_side_locators(base_file, mate_file, request)


@mcp.tool(annotations=RO)
@safe
def cad_measure_socket(file: str, probe: SocketProbe, configuration: str | None = None,
                       access: SocketAccess | None = None) -> dict[str, Any]:
    """只读复开工作区单实体零件，按口面中心和内向轴抽样六角直壁，单位 mm。多构型须指定名称。
    可选 access 按实测收窄对边和直壁区间后重算工具可达性。抽样不能证明连续通径、制造公差或扭矩。"""
    return svc().measure_socket(file, probe, configuration, access)


@mcp.tool(annotations=WR)
@safe
def cad_collect_moving_mass(request: MassQueue) -> dict[str, Any]:
    """按引用哈希和配置串行回读已关闭的工作区零件。每件成功后记录到变更日志，同会话重试复用。
    files 可只提供部分哈希。缺测、内存暂停或不符合单实体条件时不汇总部分质量。"""
    try:
        return collect_moving_mass(svc(), request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_measure_screw_geometry(file: str, configuration: str | None = None) -> dict[str, Any]:
    """只读复开已关闭的工作区 SW 光杆圆柱头螺钉，按七圈圆边、相邻面和面积还原外形。
    允许整圆或无缺口无重叠的分段圆弧，支持头顶倒角或四分之一圆角、头下圆角及杆端倒角。
    多构型须指定 configuration。将 screw_geometry 交给 cad_plan_counterbore_joint 复核一个候选。
    不推断螺距、有效牙长、等级或采购料号。"""
    return svc().measure_screw_geometry(file, configuration)


@mcp.tool(annotations=RO)
@safe
def cad_measure_screw_gauges(file: str, groups: list[CounterboreJoint], plan: Literal["common", "grouped"],
                             min_opposed_gap_mm: Allowance = 0) -> dict[str, Any]:
    """只读复开工作区内已关闭的 SW 单构型量规装配体，自动核对全部直接实例的三段实体和装配位姿。
    groups 和 min_opposed_gap_mm 沿用 cad_plan_common_screws 的输入。plan 选择共用或分组方案。
    gauge_check.status 判断错装，gauge_readback 可离线重验。仅用于量规，不代替干涉、强度或真实螺纹检查。"""
    return svc().measure_screw_gauges(file, groups, plan, min_opposed_gap_mm)


@mcp.tool(annotations=RO)
@safe
def cad_plan_face_delta(probe: FaceProbe, prior: FaceProbe, readback: ProbeReadback,
                        tolerance_mm: Radius) -> dict[str, Any]:
    """仅规划平面差异测量。传入本次探测请求、上次原始请求和成对保存的 cad_measure_face_clearance 结果。
    原件及 STEP 摘要、构型、法向、坐标与预期半径一致时按本次公差复核旧读数。
    measure 为需交回 cad_measure_face_clearance 的测点，空值表示无新增测点。未查验当前文件或历史来源。"""
    return {"ok": True, **probe_delta(probe, prior, readback, tolerance_mm)}


@mcp.tool(annotations=RO)
@safe
def cad_measure_face_clearance(file: str, probe: FaceProbe, tolerance_mm: Radius) -> dict[str, Any]:
    """只读复开工作区已关闭的 SW 单实体，核对零件坐标中平面各点到最近边界的距离。
    probe 取自 pickup.native_probes。比较传入的 STEP 预期半径，核对原生摘要、构型和每点偏差。
    不重新读取 STEP，不确认真空密封、背衬或运动安全。须检查 matched 和未定位的点。"""
    return svc().measure_face_clearance(file, probe, tolerance_mm)


@mcp.tool(annotations=RO)
@safe
def cad_measure_mass_frame(file: str, configuration: str | None = None) -> dict[str, Any]:
    """只读复开已关闭的工作区单实体零件，核对重心和体积。返回零件坐标系重心 mm 与质心惯量对角项 kg·m²。
    以均匀密度计算惯量，多构型须明确指定，不证明实际材料或质量分布。"""
    return svc().measure_mass_frame(file, configuration)


@mcp.tool(annotations=RO)
@safe
def cad_trial_axial_adjustment(request: AxialTrial) -> dict[str, Any]:
    """按装配快照试调一个实体，保留同一零件内的其他实体。只读，不启动 CAD。
    用原生实例全路径和装配系包围盒 body_bounds_mm 唯一定位。origin_mm、单位 axis 均在装配系。
    offsets_mm 是相对原位的非零轴向位移，自动加原位。可选 signed_lead_mm 为绕正轴每转的有符号位移，
    缺省仅平移。按全转动圆柱包络与 screen_distance_mm 筛选邻件，exports 给本地构型 STEP。
    缺件见 missing_exports。按 poses 顺序查 samples。可选 ring 将虚拟圆环置于指定偏移处的实体轴向中点。
    按 outside_mm 输入顺序选首个满足静态留量且制图规则无警告的方案，readback 可对照生成的 STEP。
    ring.withdrawals_mm 给从该试算位向两侧抽出的有符号行程，逐侧核对完整环形扫掠及新进入的邻件。
    fork 可独立按六角对边试算开口检具直线退出与定轴摆角，offset_mm 要选已试位置。
    fork.outside_margin_mm 可逐方向延长退出行程，直至开口端越过全装配投影并留余量。仅核对本次装配范围。
    fork.alternate_leads_mm 追加导程假设，null 表示纯平移。cover_flats_only 按实际两对边的完整跨度核对短开口端。
    不同假设允许不同进退方向，未证明扭矩、螺纹联动或手柄可操作性。
    静态试算不能证明连续无干涉、可调、可锁紧或可生产。"""
    from .station_input import trial_axial_adjustment
    return dict(ok=True, **trial_axial_adjustment(svc().policy, request))


@mcp.tool(annotations=RO)
@safe
def cad_recheck_placed_solids(request: PlacedPair) -> dict[str, Any]:
    """按已核装配快照复算两件静态重叠。工作区提供两份 SW 零件副本，instance 为原生完整实例路径。
    同一 SW 会话逐件只读打开，核实构型和实体包围盒，按两种顺序求交。可选 export 对齐 STEP 体积顺序。
    重叠体积不一致见 volume_disagreement。原生实体下标从 0 开始，STEP 序号从 1 开始，不明确则留空。
    未复现装配级切除或变形。无正体积不代表间隙合格，也不能消除已有共享内部点冲突。"""
    return svc().recheck_placed_solids(request)


@mcp.tool(annotations=RO)
@safe
def cad_compare_part_properties(original: str, replica: str, original_configuration: str | None = None,
                                replica_configuration: str | None = None) -> dict[str, Any]:
    """分别只读复开工作区内两份已关闭的零件，比较实体体积、表面积、质量、等效密度与材料标签。
    SolidWorks 多构型零件要指定各自的构型名。ok 仅表示测量成功，差异与质量覆盖等风险见 issues。
    不能由数值相符推断形状、材料性能、孔位或加工合格。"""
    return svc().compare_part_properties(original, replica, original_configuration, replica_configuration)


@mcp.tool(annotations=RO)
@safe
def cad_inspect_existing(file: str, hole_check: HoleCheck | None = None, view_layout: bool = False,
                         tap_layout: bool = False, tap_reference: TapReference | None = None) -> dict[str, Any]:
    """读出工作区中现有模型（旧零件/装配/工程图）：特征树（压缩状态、父子关系）、全部尺寸全名与数值、
    方程式与全局变量、自定义属性、材料、质量，以及引用它的装配/工程图（used_by）。
    SolidWorks 零件的孔向导特征可返回 hole_definition。传 hole_check 可核对活动构型中指定特征的
    孔型、标准和规格。普通圆孔另填孔径，长圆沉孔填窄槽宽、总长、沉槽宽和深。螺纹孔可填螺纹深度。
    顶层 ok 表示读取成功，核对结果看 hole_check.ok。catalog_conflict 表示目录直径与孔定义冲突。
    普通圆孔和长圆沉孔可传 wall_sites 逐项核对成品孔壁，省略时仅核对原生定义。不验证有效啮合或 PDF。
    SW 零件传 tap_layout=true 读取螺纹孔直壁、定位草图和工作副本 source_sha256。hole_check.holes[].tap_layout 可按起止端核对整组，不能证明实际攻牙方向。
    tap_reference 传原件构型和同坐标系候选零件规格，按两端圆心配对全部可读孔向导螺纹孔，检查 tap_comparison.ok。
    SolidWorks 工程图可传 view_layout=true，读取图页、视图、引用模型、配置和尺寸原位。用独立规格核对后再规划 PDF。
    各视图 model_projection 给出模型原点在图纸上的毫米坐标和三轴每毫米投影向量。不可测时为空。
    简单 C 倒角可读出退距、角度、关联边和显示文字，用 cad_doc_export 的 view_dimensions 核对预期位置与数量。
    view_layout.ordinate_review 列出悬空坐标及关联缺失。candidate 附带待复核的 edit，需先核对同版生产图并试算。
    原生零件质量与体积可读、材料名匹配本地库时，density_review 对照模型等效密度与库值。review 仅提示复核，不能据此更换材料。
    文件须先用 cad_change_begin(project, sources=[...]) 复制进工作区；file 为工作区内相对路径。"""
    return svc().inspect_existing(file, hole_check=hole_check, view_layout=view_layout, tap_layout=tap_layout,
                                  tap_reference=tap_reference)


@mcp.tool(annotations=WR)
@safe
def cad_edit_existing(file: str, edits: list[dict[str, Any]], dry_run: bool = False,
                      save_as: str | None = None) -> dict[str, Any]:
    """修改现有模型。edits 为指令列表：
    {"op":"set_dimension","name":"D1@凸台-拉伸1","value":20} / {"op":"set_variable","name":"pitch","value":180} /
    {"op":"suppress","feature":"圆角1","suppressed":true} / {"op":"set_property","name":"Description","value":"..."} /
    {"op":"set_material","material":"AL6061-T6"} /
    {"op":"replace_component","instance":"CYL-1","source":"lib:CYL-SC40x50"}（装配换件，比对安装接口与配合基准）。
    SolidWorks 坐标重关联可使用 view_layout.ordinate_review 中核对过的 edit。保留 expected_projection 核对配置、轴、零点及纸面圆心。
    SolidWorks 装配图可用 {"op":"rebuild_bom_balloon","sheet":"图纸1","view":"工程图视图4","name":"细节项目7",
    "position_mm":[100,80]} 重建已附着的圆圈序号。mode="move" 可保留原注释和引线附着，仅调整圆圈位置。
    图纸、视图及标注名见 native_bom_balloon_locations 或复核包。一次可修复多个序号，从图纸左下角量取坐标。
    预检回读原附着，保存重开后核对明细、引线和 PDF。检出圆圈越框或重叠时回滚本次修改。
    先校验（名称存在、方程式驱动的尺寸要改变量、变化幅度）；dry_run=true 只校验。执行后重建，出错不保存；
    成功则返回改前改后对比（尺寸/质量/包围盒），并自动更新引用它的装配和工程图、检查悬空标注。
    file 和 refreshed[].file 返回工作区中实际保存的文件名。Creo 保存为新迭代时（如 .prt.10），previous_file 记录修改前的文件。
    SolidWorks 和支持实体干涉的 Creo 节点在形状或装配编辑前后测量相关原生装配。新增或加重干涉会在更新图纸前回滚。
    assembly_verification 记录实际装配、活动引用的 SHA-256 和实测体积。仅使用 CREOSON 的 Creo 节点返回 E020。
    SolidWorks 和 Creo 在依赖链通过检查后更新配套 PDF。refreshed[].exports 返回路径，pdf_inspection 记录页数、纸幅和逐页渲染检查。
    SolidWorks 及支持 drw.sheet_sizes 的 Creo 核对原生纸幅和方向，其他 Creo 节点核对页数。PDF 导出或校验失败会恢复本次改版。
    SolidWorks 与支持 drw.annotation_references 的 Creo 会比较改版前后的原生尺寸、备注和形位公差。标注缺失、公差内容变化或关联丢失会阻止保存图纸。
    保存后会从磁盘重开图纸再次核对。此时发现标注丢失会恢复本次改版。
    每次修改前自动建检查点（rollback_to）。发布后可用 cad_change_writeback 查看适用的回写文件。
    共用件：引用它的文件按 policy 目录规则 update（一起更新）/ report（只报告，E018）/ frozen（已定版，E017 拒绝）；
    save_as="新文件名" 另存为新图号再改，原件和其他项目都不受影响。"""
    return svc().edit_existing(file, edits, dry_run, save_as)


@mcp.tool(annotations=DW)
@safe
def cad_change_writeback(confirm: bool = False) -> dict[str, Any]:
    """把已发布版本中修改过的源文件回写到原位置（共享盘 / PDM 检出目录），confirm=false 只列出计划。
    Creo 新迭代写到原目录。已导入的配套 PDF 随图回写，原 PDF 和其他被替换的文件备份至 _writeback_backup。
    检测到源文件有变更、更新迭代、只读或超出 policy.writeback_allow 时，整批回写暂停。"""
    return svc().writeback(confirm)


@mcp.tool(annotations=RO)
@safe
def cad_trial_seat_extension(request: SeatExtension) -> dict[str, Any]:
    """按居中孔排与开口气缸座反算新毛坯后缘，联选支承条。只读，单位 mm。
    孔排对应座局部 -Y，开口 +X，保持前端和孔坐标不动。逐站限制后缘增量，保留槽宽冲突。
    仅适用于背缘至槽底为完整平面的新座。试算按少改座、少用支承条材料排序，未验强度及成本。"""
    try:
        return {"ok": True, **trial_seat_extension(request)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_measure_mounting_seats(source: RingFile, access: SeatAccess | None = None) -> dict[str, Any]:
    """从单实体 STEP 识别两端有平座的连续圆通孔，量夹厚、轴向外形和两侧有效搭边。只读。
    access 可按实测座面、同坐标邻件与分段工具包络查直进直退全行程，单列径向余隙风险。
    仅测解析直孔，未识别孔及不完整座面须另核。结果不能证明螺纹、承载、实际贴合或扳手回转。
    """
    from .station_input import mounting_seats

    return {"ok": True, **mounting_seats(svc().policy, source, access)}


@mcp.tool(annotations=RO)
@safe
def cad_check_indexed_hardware(request: IndexedSamples) -> dict[str, Any]:
    """按 SHA-256 核对内六角圆柱头螺钉、无倒角平垫与六角螺母 STEP，在原预调板上复算。只读。
    variants 可对指定螺纹族的替代螺母和平垫去重并交叉试配，分别核对单换和合换的效果。
    device 可绑定阀体单实体，未唯一匹配孔距、孔径、座面和夹厚时排除几何候选。
    指定 device.valve_outward 后按各选项的工具与紧固件最大半径检查阀体侧直进直退。
    loading 可按两孔中点的局部坐标输入各站同步工况，逐颗试算抗滑、预紧、承压和防松限制。
    绕孔排的未平衡力矩需另核支承，不输出拧紧扭矩。
    沿用输入的轴向偏差、有效杆径下限和牙损失假设。返回必要尺寸边界，不能证明牙型、强度或可采购性。"""
    from .station_input import indexed_samples

    return {"ok": True, **indexed_samples(svc().policy, request)}


@mcp.tool(annotations=RO)
@safe
def cad_design_indexed_mount(request: IndexedMount) -> dict[str, Any]:
    """按直通阀安装前的绕轴调位范围反算两条直槽及板边。只读，单位 mm 和度。
    接头、直管和阀同步调位，锁紧后禁止滑动。可用 fastening 核对板侧单平垫的通栓、两侧工具及各站空间。
    返回试算板与评审图规格，不验证软管、锁紧或运动安全。"""
    try:
        return {"ok": True, **plan_indexed_mount(request)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_design_inline_mount(request: InlineMount) -> dict[str, Any]:
    """按一排座孔和阀两端口设计多站共用的侧置安装板与隔套。只读，单位 mm。
    首孔安装面为原点，孔排沿 +X，阀从近端到远端沿 -X，安装面朝 +Z。所有站须先转到同一局部基准。
    strip 可将隔套换成连续支承条，需核实全排平面。anchor 可校核头下、完整牙、底隙和平均面压。
    支承条模式下 spacer_od_mm 记录原隔套直径。未给 anchor 时只筛选长度。禁止据此放行。"""
    try:
        return {"ok": True, **plan_inline_mount(request)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_metering(request: MeteringStudy) -> dict[str, Any]:
    """核对单杆双作用气缸双向节流、直通阀口径和直段空间。只读，单位 mm、mL。
    rod 是杆侧，cap 是无杆侧。按目录参考姿态填 restriction，排气 exhaust、进气 supply、
    无节流 none、未知 unknown。reversed_inline 表示反向安装。每条支路限同径管及至多一个直通件。
    容积仅计外露前段，不能推断调速、响应、失压或运行安全。"""
    try:
        return {"ok": True, **plan_metering(request)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_port_transfer(request: PortTransfer) -> dict[str, Any]:
    """比较两支缩回气缸的两个径向孔，可在一端试换等插深直角接头。仅按档案试装，不改文件。单位 mm、度。
    substitute 按接口肩和出管方向对齐单实体 STEP，不推定调速功能、额定工况或型号等效。
    inline_probes 按原实例名传直通件、支路和占位半径。该支路改用前后两段管长，未指定端沿用 straight_mm。
    同时给出 rod_travel_mm 与独立的 rod_gap_mm 可从缩回位复核活塞杆到接头和直管的实体距离。
    缸内距离可能跨越缸体材料，不能解释为空气间隙。未决或不足的组合不推荐。
    保持缩回杆尖和缸轴方向。reference_from_fittings_mm 将接头局部坐标变换到原缸 STEP 坐标。
    angles_deg 是绕各孔向外轴的转角增量。试查固定缸件、双阀及直管净距，另列阀肩采样与阀杆重叠。
    neighbors 可传固定座与其他静止单实体，均按原缸 STEP 定位。未提供时仅筛查缸件。
    不能推定可转角度、运动件、其他邻件、弯管、螺纹及密封合格，禁止据此安装或运行。"""
    from .station_input import port_transfer

    try:
        return {"ok": True, **port_transfer(svc().policy, request)}
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "port transfer requires offline geometry support") from exc
    except OSError as exc:
        from ..errors import DOC_NOT_FOUND
        raise CadError(DOC_NOT_FOUND, "cannot read cylinder or fitting source") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_ports(assembly: str, required: list[PortSite]) -> dict[str, Any]:
    """只读核对已保存的 SolidWorks 装配中平面气口及带端部倒角的接头。
    body、fitting 指顶层实例。入口与 inward 用缸体局部坐标，seat_mm、stem_axis 用接头局部坐标。
    两轴均指向孔内。尺寸为 mm，bore_mm、land_mm、stem_mm、tip_mm、shoulder_mm 为直径。
    roll_axis 指穿过缸体原点的局部轴。至少两个接口同意同一修正才返回试算姿态，不改模型。
    保留全部干涉与 hold。光面重叠相符不代表螺纹、密封、接线、运动和安装可用。"""
    return check_ports(svc(), assembly, required)


@mcp.tool(annotations=RO)
@safe
def cad_compare_pair_regions(snapshots: list[PairSnapshot], mode: Literal["same_pair", "mate_variants"] = "same_pair") -> dict[str, Any]:
    """按首份装配坐标复核跨工位的同一对顶层实例。传 2 至 64 份精确干涉 report、实例树与报告原件摘要，
    anchor 和 mate 含实例名、配置、零件摘要及零件到装配的 4×4 刚体 pose（mm）。工位相对旋转限坐标轴置换及翻转。
    逐区比较体积、质心和边界。重复匹配或相对位姿改变均待查。其他干涉保留索引，不验证文件来源或批准工艺。
    mate_variants 固定 anchor 文件和配置，比较不同 mate 文件或配置的相交区读数。位姿不可比，
    consistent 固定为 false，matching_region_measurements 仅表示读数吻合，不证明形状相同或可互换。"""
    try:
        return {"ok": True, **compare_pair_regions(snapshots, mate_variants=mode == "mate_variants")}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_compare_local_axial_overlaps(report: dict[str, Any], study: LocalAxialStudy) -> dict[str, Any]:
    """用复开实例 poses_mm 和各件局部轮廓复算精确报告的同轴相交。按完整实例名配对。
    各件给出局部原点、单位轴及递增的 [轴向位置,半径] 表。位姿为局部到装配的 4×4 刚体矩阵，平移单位 mm。
    允许反向轴。偏心、倾斜或实例不明时停止比较。只解释重叠几何，所有相交仍须审核。"""
    try:
        return {"ok": True, **compare_local_axial_overlaps(report, study)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_compare_axial_overlaps(report: dict[str, Any], joints: list[AxialJoint]) -> dict[str, Any]:
    """离线对照 cad_check_interference 的精确报告与独立给定的同轴回转轮廓。按原生实例完整名称配对。
    outer 为外圆件，bore 为孔件。origin_mm 和 axis 取装配坐标，两条轮廓均按 [轴向位置,半径] 填 mm。
    basis 写明版本、位姿与尺寸依据。只核对单处重叠的体积、质心及边界。unmatched_indices 从零起计。
    不验证输入来源、螺纹、密封或实际装配许可。即使几何一致也保留所有干涉，状态始终为 hold。"""
    try:
        return {"ok": True, **compare_axial_overlaps(report, joints)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_assembly_order(components: dict[str, list[float]], joins: list[Join],
                            fastenings: list[Fastening]) -> dict[str, Any]:
    """复核给定预装树。只读，每个实例用终态世界坐标包围盒 [xmin,xmax,ymin,ymax,zmin,zmax]，单位 mm。
    joins 自底向上合并 children。可给一个移动子项 moving 及单轴起点相对终态的 offset_mm。
    每个紧固任务在 required 首次齐备时安排，按试验依据 basis 核对已知阻挡实例 blockers。
    可选 socket_access 按该步实际实例重算预装排除项，默认同时要求合装后原位可达。
    指定 removal 且原位不通时，removal_trials 列出移除阻挡层后的通道试算，不授权拆卸。
    final_contacts 仅接受明确的终态贴合平面，要求此前始终分离。其余包围盒接触、已有遮挡、缺行程均 hold。
    未检查真实工具、未列工序、实体贴合或实体运动，不能批准投产。"""
    try:
        return {"ok": True, **plan_order(components, joins, fastenings)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc), hint="核对实例范围、预装分组、装入方向和紧固依据。") from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_transfer(request: TransferRequest, catalog: dict[str, TransferItem] | None = None,
                      proposal: StationProposal | None = None, baseline: StationBrief | None = None) -> dict[str, Any]:
    """按工件同一基准的取放坐标和朝向，生成单横轴、升降轴、平行夹爪的候选工位。只读。
    pickup、delivery 含 xyz_mm 及可选 yaw_deg。transit_z_mm 为上方横移平面的绝对高度。
    输出闭合的动作顺序、行程需求、功能部件、应出图项及工位复核。可按角色提供 catalog、
    按动作提供 proposal，并用独立 baseline 复查。未确认对称性不得忽略转向。
    不计算实际碰撞、夹持力或安全行程，未设计项和假设保留待审，不批准采购或制造。"""
    try:
        return {"ok": True, **plan_transfer(request, catalog, proposal, baseline)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc), hint="核对共同坐标系、转向要求、横移高度和执行件工况。") from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_damper_fit(request: DamperFit) -> dict[str, Any]:
    """双锁母缓冲器的静态安装试算。只读。缓冲头指向坐标减小方向，轴向位置使用同一基准，单位 mm。
    假设两母夹住居中台阶、自由头刚好接触挡面。保持采购件刚体、座板中面和安装轴不变。
    按给定余壁和锁母外径包络筛查板厚、台阶、偏移及挡面高度。未验证真实锁紧方式、行程和强度。"""
    return {"ok": True, **plan_damper_fit(request)}


@mcp.tool(annotations=RO)
@safe
def cad_plan_damper_setting(request: DamperSetting) -> dict[str, Any]:
    """在正向直驱坐标中联算双锁母缓冲器、止动套和气缸终点区间，单位 mm。
    假设前锁母贴套筒和座，后锁母可调，套筒须留隙。error_mm 是每个净余量的总误差上界。
    evidence 可按装配快照及四件同版 STEP 复核贴合和初触，记录求交与内部点冲突。
    access 在假设锁紧角偏差内分别检查前后锁母的径向进退与摆动，保留其余实例的实体包围盒。
    access.pair 可按两个已筛方向检查同时进退、摆动与球形占位，试排错位握持，复核五实例局部试装。
    初次不通过时，可选 alternate_nose_mm 仅调整试验轴心，保持开口深度和角度要求，保留原失败记录。
    可生成离机对照样板规格。只作试算，不能证明螺纹、吸能、动作或安全。"""
    if request.evidence:
        from .station_input import damper_setting
        return dict(ok=True, **damper_setting(svc().policy, request))
    return {"ok": True, **plan_damper_setting(request)}


@mcp.tool(annotations=RO)
@safe
def cad_plan_stop_window(request: StopWindow) -> dict[str, Any]:
    """直线下行缓冲器的对称无槽止挡试算。只读，所有位置沿同一 Z 轴，单位 mm。
    从自由头、止动套、导轨端、沉孔和假定下降量反算挡面区间。error_budget_mm 为每个结果的
    总误差假设。无交集时 trial 为空。限于套筒要求留隙的假设，不适用套筒本身承担硬限位的设计。
    未验证接触范围、装配偏转、制动性能与承载。"""
    return {"ok": True, **plan_stop_window(request)}


@mcp.tool(annotations=RO)
@safe
def cad_plan_stop_relief(request: StopRelief) -> dict[str, Any]:
    """朝负 Z 下降的缓冲装置，试算两孔止挡的中央导轨槽与端部台阶。只读，长度 mm。
    沿孔排由中点指向止动套为正，step_options_mm 为各台阶起点距中点距离。两处让位等深贯通，
    按两根圆杆同时约束时的平面偏移和转角核对孔壁、接触面投影、导轨与止动套间隙下界。
    unproven 表示未能证明余量，须查实体。trial 仅供试验，未核承载、支承、紧固和实际压缩。"""
    return {"ok": True, **plan_stop_relief(request)}


@mcp.tool(annotations=RO)
@safe
def cad_screen_damper_duty(request: DamperDuty) -> dict[str, Any]:
    """单支缓冲器在同一种水平或下行冲击下的候选初筛。只读。
    取初触速度、运动总质量、实际压缩、沿运动方向的持续助推力（不含重力）和最忙小时冲击次数。
    分型号核速度、单次能量、每小时能量、等效质量及行程。缺项保留未知。实际型号、厂家曲线、
    复位能力等仍需核实，不分摊多支载荷，不批准采购或制造。"""
    try:
        return {"ok": True, **screen_damper_duty(request)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc), hint="核对输入量级、单位和额定值。") from exc


@mcp.tool(annotations=RO)
@safe
def cad_compile_drawing_studies(stations: list[StationStudies]) -> dict[str, Any]:
    """按独立留存的工位 baseline 和试算生成时的 brief_sha256 核对自制件图纸规格。只读。
    建议各站同时传当前 proposal 和生成试图时的 proposal_sha256。v2 基线强制核对，变更需重新审查。
    未传方案的旧清单不能证明工况一致。各站 proposal_review 单列复算结果和待核项。
    studies 每项列完整实例组、基线型号、配置、零件规格及主图和补图列表。改型须标 trial 并另编号。
    相同作业跨站合并。jobs 可交 cad_draw_parallel 建模出图，补图另交 cad_build_drawing。
    装配图、缺件及改型原图保留待办。仅核对规格，不验证原生文件、基线来源或制造放行。"""
    try:
        baseline = svc().policy.drawing_baseline_for(stations[0].baseline.project) if stations else None
        return {"ok": True, **compile_drawing_studies(stations, baseline=baseline)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc), hint="核对基线版本、完整实例组、图号和共用件规格。") from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_product_support(request: TripodStudy) -> dict[str, Any]:
    """对各产品规格的毫米制单实体 STEP 筛选共用三点支承。每项提供绝对路径、SHA256 和 SW Transform2.ArrayData。
    原装配 +Z 极面同高，绕 X 翻转后支承。origin_xy_mm 指定装配坐标下的网格中心。
    在等腰三角形网格上核查接触圆及余量、实体深度与几何体心投影边距。最多复核 48 个位置的深度。
    plate_xy_mm 是翻转后的板中心相对坐标。候选仅供几何试验，配置、实际重心、受力、夹持和工艺姿态均待核。"""
    return _product_geometry(request.variants, review_tripod, request)


@mcp.tool(annotations=RO)
@safe
def cad_plan_product_guides(request: GuideStudy) -> dict[str, Any]:
    """按共用三点支承与各规格 STEP，筛选四角圆销竖直导向布局。板心为原点，正象限网格对称复制。
    radial_float_mm 为每根销轴心的最大平面平移，计入间隙上下界。返回销顺序与各规格的名义最短距离。
    只沿 Z 装入。对每个规格分别平移 ±X、±Y 和绕板心偏转 ±角度，检查与销公共内圆柱的正体积交集。
    half_turn_by_variant 为产品反转 180° 后的间隙和可容纳的支承圆半径。对称导向本身无法判向。
    pose_limit 可附加检查名义坐实后连续平移和偏转的联合边界，不涵盖悬空、倾斜和其他装入姿态。
    每次最多复核八个布局。单向试探不证明组合位姿精度或夹紧，未计销倾斜、变形或产品公差。"""
    return _product_geometry(request.support.variants, review_guides, request)


@mcp.tool(annotations=RO)
@safe
def cad_plan_orientation_ports(request: OrientationStudy) -> dict[str, Any]:
    """按各规格产品 STEP 与三点支承、四角导向试排一对从板下观测的直通孔。围绕板心相隔 180°。
    仅搜索首个规格水平凹面包围框中心。逐规格检查平面、观察路径、姿态偏差、孔间余壁和差分高度区间。
    选配 samples 按板面 A、B 两孔顺序给坐标及相对支承平面向上的高度。无读数填 null。区分正向、反向和未知。
    只验证假设误差下的几何候选。未验证夹紧、实物测头、安装光路或自动放行。"""
    return _product_geometry(request.guides.support.variants, review_orientation, request)


def _product_geometry(variants, review, request):
    from ..errors import CAPABILITY_UNSUPPORTED
    from .thread_review import _source_path

    paths = [_source_path(svc().policy, v.file, (".step", ".stp")) for v in variants]
    try:
        return dict(ok=True, native_executed=False, requires_review=True, **review(paths, request))
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline STEP geometry support") from exc
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_read_station_inputs(product: str, process: str, snapshot: str, request: StationInput) -> dict[str, Any]:
    """核对 SW 产品零件或单层装配回读记录、原件哈希和 PPTX 流程页。snapshot 为单条已保存回读 JSON。
    先选 pages 读取文本，再以页号/形状ID/段号作为 anchor，按场景明确动作和前置关系。
    feed_window 按节拍上限和储料时间下限的两处原文计算周期数下限，不推断供料数量。
    flow_diagram 指定流程页及可选组 ID，按同组块箭头和双分支大括号试排场景。有指定场景时只比对拓扑。
    allocation 按原文节拍上限、每拍预留和不可拆动作时长试分同步工位。同一实物资源必须同站，
    separate 指定必须分站的动作对。互斥路径分别串行计时，输出各站的 brief、proposal、交接和旁路。
    可选 allocation.bank 独占一站，按满载轮访独立并行模块，duration_ms 必须等于卸、装、自主三阶段各自上界之和。
    核对跨拍占用、每拍返回及预留。只优化站数和最忙站用时，未验证产品追踪、空间隔离或真实产能。
    allocation.trace 在有 bank 时逐拍核算混流、空拍、排空和结果延迟。slots 为各场景名或 null，
    末拍非空。deadline 选 unload 或有独立结果缓存依据时选 branch。原节拍余量不含结果延迟，
    另查 trace.selected 和 issues。迟到时按同一节拍反算模块数并试排，未批准变更。
    allocation.actuators 按实物编号覆盖全部关联动作。每段试算一支直驱双作用缸的一次伸出、缩回，
    按两向力、速度、动能求最短时间并核对该段预算。并行站绑定 unload、load 或 return。仅作初筛。
    bank_retiming 保留原阶段时间下限，组合试算超时后的跨拍占用、共用机构及整线余量。
    原 allocation.pitch_margin_ms 仍是输入预算的结果。试算不得直接采购或用于运动控制。
    文本顺序不代表箭头关系。仅供复核，未确认分支时序、配置、单件用量和整线节拍。"""
    from .station_input import intake
    return intake(svc().policy, product, process, snapshot, request)


@mcp.tool(annotations=RO)
@safe
def cad_compare_selection(request: SelectionReview) -> dict[str, Any]:
    """按安全、总成本、易于制造、易于安装比较选型。checks 必查 function、interface、manufacturable、
    installable 及 safety_checks 各项。失败淘汰，缺证或缺剩余风险等级待核。只对合格项按顺序逐项取小，
    同级再比下一项。唯一领先项也须具备四项依据，缺项暂停推荐。任一候选提供 costs_minor 时，全组按采购、
    配套改造、加工检验、安装调试、维护五项合计，缺项不按零算。按 evidence_gaps 补证。
    涉及 SW 螺纹接口可填 tap_sources，按候选名绑定工作副本、摘要、构型和全部活动螺纹孔组。
    各候选填 direct_seat 可从另一份平底沉孔件实测头下夹持厚度，按给定位姿和头下长试算名义伸入。仅限直接贴合无垫片。
    可在顶层指定 seat_assembly，从保存的装配读取两件实例位姿，此时所有候选省略手动位姿和依据。试算端点不证明实装螺钉。
    seat_assembly.survey_shanks 可另测启用零件的实体边界，排除未穿过过孔中截面的第三件。包围盒命中仅作待查线索。
    指定 seat_assembly.trial 时只试装，不推荐型号。seat_trial 返回独立阶梯量规和局部装配规格，单排孔 row_cases 只诊断静力分量，不能证明承载。
    trial.contact=true 时用实测构型和装配位姿求名义平面接触面积、偏载压缩合力下界。需 OCP，不证明预紧、强度或实际接触。
    同时提供 screw_screen 才核对盲孔极限尺寸和完整牙交集。缺少极限依据、孔口不完整或几何冲突时暂停推荐。
    回读缺证或不匹配时该候选待核。孔位匹配不证明有效旋合。不得据此采购或放行。"""
    request = SelectionReview.model_validate(request)
    if request.tap_sources is not None:
        return dict(ok=True, **svc().compare_tap_selection(request))
    return dict(ok=True, **compare_selection(request))


@mcp.tool(annotations=RO)
@safe
def cad_plan_station_supports(product: str, process: str, snapshot: str, request: StationInput,
                              exports: str, batch: SupportBatch, slide: SlideTrial | None = None) -> dict[str, Any]:
    """从工序和单层产品装配的导出记录生成一体三点试验座出图任务。只读，不启动 CAD。
    exports 为完整实例 JSON 清单，单实体毫米 STEP 与清单同目录。用原文 anchor 绑定工序。
    alternatives 仅放备选实例，同一工序各分支共用一项。contact_side 和网格原点按原装配坐标。
    direction 可先按误差与所需阻挡量筛查凸键，允许后备测量时再试排对称观察孔。
    guides 可试排四角导向孔并共用阶梯销。分别核对坐实后平移与转角的联合边界，竖直装入从销顶起算。
    guide_assemblies 给出各座和四根销的固定姿态试装，不含工件、驱动与防脱件。
    guides.fit 可输入孔、小径、大径偏差与有效配合截面间距，计算最坏游隙和倾斜，复核轴心预算和装入空间。
    只将三处直径偏差写入试验图。孔位、同轴及高度偏差为试算输入，配合和防脱未经实物确认。
    guides.retainer 可配合 fit 与固定 Y 间距试排穿心导向套和两根背面螺纹压条。按全牙螺钉头部、
    孔壁、轴向余量和旋合筛长度。另给 retainer.screw 时以 guide_screw.part 单独建标准件光杆模型，
    试装加入四颗螺钉。guide_mounts 配合 cad_check_guide_screws 核查。未验证预紧与防松。
    同时有压头行程解时，service_trials 按接触高度提供含抬起压头的固定姿态试装，无工件及执行器。
    slide 可附同一坐标系下的滑块、导轨原生件及毫米 STEP 导出记录。限 Z 向导轨、滑块 +Y 侧四个
    居中对称的 Ø3 光孔。按局部孔壁、后侧空间和行程筛选侧伸压臂与接板，另见 slide.trial_jobs、
    slide.assemblies。未确认导轨配副、安装螺纹、紧固、运动和承载。
    slide.fixings 可联查两处压臂螺钉与四处滑块螺钉。只对唯一可行的共用试验组合生成 6 件光杆包络。
    滑块仅校验伸入量和孔底余量，不根据光孔认定攻牙或有效旋合。removal 检查接触、抬升两姿态
    的直抽头部通道与上方余量，不验证侧向取出或工具。未审成本和风险时不得采购。
    slide.drive_trials 对整段满足试算的压紧力区间提供静态反力边界工况，供 cad_plan_slide_drive 复核。
    slide.drive_projection_mm 可按驱动连接件最大突出量复核限高，不足时拦截试装。另验固定障碍和实际驱动。
    seat_projection 在空座、压臂已移除条件下逐孔计算沿 Y 直抽所需抬升量。默认相对横向误差为零。
    slide.refit 可指定单座网格、支承直径和相对横向误差，锁定压头、行程及原可用力段复算。
    仅 slide.refit.candidate 为另版试装，原结果保留。投影通过不代表可拆装。
    clamp 可共用双点压头。各工况给出支承面原点的外载合力（向下为正，含自重）和右手矩，
    不含压头。只试算竖向静力，各座和判向共用同一位姿误差。候选总力区间须整体落入交集。
    clamp.travel 可试排共用抬升行程，按各座支承面中心输入上方净高和固定禁入盒。
    samples 为接触前相对支承面的双孔读数复盘，检查工件和通道顺序，结果不授权运动。
    trial_jobs 供试验图预检。未验证工艺对应、防错、定位、夹紧或承载，不可投产。"""
    from .station_input import station_supports
    return station_supports(svc().policy, product, process, snapshot, request, exports, batch, slide)


@mcp.tool(annotations=RO)
@safe
def cad_plan_station(brief: StationBrief, proposal: StationProposal,
                     baseline: StationBrief | None = None) -> dict[str, Any]:
    """将工位要求和设计建议拆为动作顺序、工况比选与按模型和配置去重的出图任务。只读。
    brief 按版次列动作目标、前置动作 after、独占资源 resources 的完整实例路径及组件清单。
    baseline 可传独立留存的工位要求。逐实例、动作及要求核对改动，有变化时暂停，保留原应出图清单。
    proposal 按动作列耗时及依据、验收方法和每个直线气缸的独立工况。候选按实例提供，逐台核对全部工况。
    合格候选先比安全评审等级，再比同口径总成本 cost_cny、制造和安装难度。安全同级才比价。
    preferred 优于 acceptable，rejected 淘汰。最优安全档缺报价或来源时不推荐，四项并列不代选。
    cycle_limit_s 只填该工位单次循环的确认预算。时间不含跨周期重叠，不能据此推断整线产能。
    缺项、资源次序冲突、超时或型号需复核时保持 hold。review_only 仅供方案复核，不写模型或批准投产。"""
    try:
        return {"ok": True, **plan_station(brief, proposal, baseline)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc), hint="核对工位动作、启用实例、每台执行器的工况和数据来源。") from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_mounting_coverage(assembly: str, required: list[MountingSite]) -> dict[str, Any]:
    """用独立于装配规格的非空应验安装位清单，对比已声明项和原生孔壁。仅核对指定装配及姿态。
    required 按已确认接口逐处填写，勿从待验装配的 mounting_sites 复制。每项引用顶层零件实例。
    从联合面量到直柱终点为 drill_depth_mm。整段直孔不填 drill_profile。锥形入口、直柱、
    截锥和平底必须同时给出孔口直径、入口深度、终端深度及底面直径。仅验证几何，不推断牙长。
    沉孔小径若有偏心圆槽切入，须在独立清单声明 clearance_groove，并核对实际交线、邻面、圆弧及肩环。
    查看 passed、matched、total 和 sites。申报漏项、重复、额外项或孔壁不符都不能通过。
    返回清单与原生文件摘要供留档。调用方负责基线来源和版本，工具不替代整机验收。"""
    return svc().check_mounting_coverage(assembly, required)


@mcp.tool(annotations=RO)
@safe
def cad_check_counterbore_shoulders(assembly: str, required: list[MountingSite]) -> dict[str, Any]:
    """按独立沉孔清单核对保存装配中零件的环形支承面和孔壁。仅核对指定姿态及零件本身的几何。
    required 为非空 counterbore 清单，entry_mm 在结合面，inward 朝螺纹底孔内部。
    shoulders_matched 核对环面，walls_matched 核对完整孔壁或声明的偏心圆槽轮廓。计划外开口或无法测量时保留 hold。
    不验证螺钉接触、承载、装配加工或工具通道，不改变已有安装位及发布检查。"""
    return svc().check_counterbore_shoulders(assembly, required)


@mcp.tool(annotations=RO)
@safe
def cad_plan_seat_tail(request: TailRequest) -> dict[str, Any]:
    """反面沉孔跨过底槽侧边时，试算将尾端两侧凸边全宽铣至槽底。只读，单位 mm。
    从尾端向内量孔心、最近受保护支承边界，给定孔缘及支承余量和长度步距 pitch_mm。
    沉孔原深从未铣低的外缘计，孔肩和对面的贴合面保持不变。可填螺钉头及垫片最大总高。
    仅适合同一排等径等深孔。结果保留 hold，须另核强度、公差、头部与装拆空间。"""
    return {"ok": True, **plan_seat_tail(request)}


@mcp.tool(annotations=RO)
@safe
def cad_plan_insert_cover(assembly: AssemblySpec, parts: list[PartSpec], insert: str, cover: str,
                          contact_face: Literal["top", "bottom"], opening: tuple[float, float, float],
                          params: dict[str, Any]) -> dict[str, Any]:
    """只读试算平底孔嵌件与矩形平板 U 口的自由态重叠。装配用 part: 引用，声明 insert_sites。
    insert 和 cover 填实例名，contact_face 是封板局部接触面，opening 是装配坐标系预期开口单位方向。
    params 按 insert_fit 给四组名义尺寸及上下偏差，可另给整组六个封板参数交叉检查。
    贴底、朝向、位置或尺寸不符时返回 hold。planned 仅供几何复核，不代表密封合格或允许投产。"""
    from ..insert_cover_plan import plan_insert_cover
    try:
        return {"ok": True, **plan_insert_cover(assembly, parts, insert, cover, contact_face, opening, params)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_side_fastening(part: PartSpec, request: SideFastening) -> dict[str, Any]:
    """固定孔位，反算侧盲螺孔的攻牙与底孔深度，按配套夹持厚度和候选头下长度试算伸入区间。
    对矩形机加工板的一组侧孔和全部上下表面贯通柱形沉孔，在给定偏差下核对螺纹、直段和钻尖。
    可另用 runner 联算指定螺钉的最小孔深与滑块、四沉孔的共同移量。分别复核各站行程和止挡。
    仅按请求的长度生成新制试验板和工程图规格，不能用于旧件减深。未验有效旋合、强度及工具空间。
    """
    try:
        return {"ok": True, **plan_side_fastening(part, request)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_runner_shift(part: PartSpec, request: RunnerShift) -> dict[str, Any]:
    """试算矩形板滑块与四个沉孔沿 −Y 同移。只读。板局部 Y 与导向轴世界 Y 同向。
    mounts 为顶面四沉孔阵列，side_taps 为从 +Y 面进入的两盲螺孔。垂直导轨关于板 Y=0 对称。
    可选 seat_options 按明确的头部、工具、偏心与直径偏差试算更小沉孔，先保原径。须复核承压与公差。
    seat_options.screw 可按四处实际夹持厚度试算同一盲孔螺钉的通孔余隙、头下搭接、头顶退让和伸入极限。
    trial_readbacks 配合原档检查各站试板与滑块的相对移位、圆壁及沉孔肩面，仅核对安装接口。
    readbacks 可按各站原生回读的装配变换和圆边核对原板四孔、滑块定位及端距，不证明改型已装配。
    catalog 可核对四孔间距和公称规格，按同一坐标系中目录和模型包络的并集核算端余量，不推定有效牙深。
    station 命名主工位，shared_axes 按名称给出其他共用板工位的同向 Y 轴。共用相同板、导轨投影宽度和净距要求。
    每步同时核对各站导轨端余量，选中几何方案后另看 station_motion 与 motion_issues 中的行程和挡块冲突。
    给定轴行程、步距和上限、净距要求及试算图号。relative_position_bound_mm 是各相对平面距离
    的独立不利偏差上限，不含直径与孔深偏差。输出候选零件、滑块位移及行程疑点。
    保留 hold，须同步更新装配、独立复核孔位和工具空间。"""
    try:
        return {"ok": True, **plan_runner_shift(part, request)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_installed_cylinder_tools(request: InstalledTools) -> dict[str, Any]:
    """以 solid_bounds 装配快照复核杆端双检具，分别报告保存状态和假设贴合位置。
    近邻按路径提交同版 STEP，其他实体保留保守包围盒。可反算紧凑空间检具。
    axis_study 由实测导轨、滑块轴向范围复核直驱行程，给出贴合试算请求。
    explain_overlaps 拆分接头与零件内部锁母两处重叠。trial 在已筛方向生成局部装配与诊断图，
    可复核独立静态支承副本及打印后原生装配的位姿、干涉、重导实体。禁止据此放行。"""
    from .station_input import installed_tools

    return dict(ok=True, **installed_tools(svc().policy, request))


@mcp.tool(annotations=RO)
@safe
def cad_plan_cylinder_tools(request: CylinderToolFamily) -> dict[str, Any]:
    """按杆尖、对称扁位和锁母对齐缩回气缸，判断不同行程的单元能否复用同一对空间检具。
    reference 和 variants 各给原生及 STEP 记录、实体数、行程、杆尖伸出锁母的长度。
    tip_length_mm 从杆尖向后量，覆盖锁母、两侧扁位和一段余料。access 须含 counterhold。
    根据 reference_specs 各出一张检具图。两件复开后回填各自 saved。材料差异和周边让位分别核实。
    common_pairs 仅为缩回单缸局部结果，杆尖对齐原点，杆轴向 +X，扁位法向沿 Y。装机另核。"""
    from .station_input import cylinder_tools

    return dict(ok=True, **cylinder_tools(svc().policy, request))


@mcp.tool(annotations=WR)
@safe
def cad_prepare_cylinder_pose(request: CylinderTrial) -> dict[str, Any]:
    """在空闲 SW 变更中为工作位置另建 TrialCylinder.SLDPRT。需先导入已登记、完全缩回的多实体气缸。
    可直接使用调位试算给出的 cylinder_request。trial_projection_mm 保留锁母贴合面，只改变活塞杆的伸出量。
    按共轴腔壁、活塞和杆端螺母识别移动件，复开核对各实体。仅供试装，不能重复计入采购。"""
    from .traverse_guide import prepare_cylinder

    return prepare_cylinder(svc(), request)


@mcp.tool(annotations=WR)
@safe
def cad_prepare_traverse_rail(request: TraverseLayout, options: TraverseOptions, guide: TraverseGuide) -> dict[str, Any]:
    """在当前空闲 SW 变更中截取独立的 TrialRail.SLDPRT 试件。先导入 stock，按实际孔位试排两端截取量。
    已登记试件且仅空临时目录被占用时返回 cleanup_warning。复查试件和日志，避免重复截取。
    不改源件。核对截取前后 STEP 实体和复开结果。仅限干涉试验，禁止用作采购料号或切轨指令。"""
    from .traverse_guide import prepare_rail

    return prepare_rail(svc(), request, options, guide)


@mcp.tool(annotations=RO)
@safe
def cad_plan_traverse_layout(request: TraverseLayout, compare_creo_socket_caps: bool = False,
                             options: TraverseOptions | None = None, mount: TraverseMount | None = None,
                             guide: TraverseGuide | None = None, motion: TraverseMotion | None = None,
                             bridge: TraverseBridge | None = None) -> dict[str, Any]:
    """按工件取放位置试算横移导轨、直连缸和支承板。只读，单位 mm。限负向伸出、低端单止挡。
    options.replacements 中的 rail_change 按对称滑块和安装高度换轨，在新板改等距单排螺孔并检查钻尖余壁。
    bridge.flat_interface 以实测滑块顶面设计平底推板，登记模型孔径和假设有效深度。须另核供应商图纸。
    high_extension_mm 为工件在高坐标端时的气缸伸出量。min_drive_reserve_mm 与 min_guide_reserve_mm
    是两个工作端都须满足的名义余量。可用 replacement 比较安装截面、缩回杆尖及滑块包络相同的方案。
    可选 budget 核对导轨、气缸和挡块最坏余量，并复查无止挡全行程。drive_only_high_extension_mm 只反算气缸约束。
    可选 support_fit 配合 budget 在指定步距上核对轨端支承及全行程，只有 optimize_extension 为真才调整高端伸出。
    support_fit.end_obstacles 按支承板低端或高端给出随该端固定的障碍物内伸、相对误差和净距要求，逐端取最严限制。
    rail_catalog 联合核对替换轨孔距、端距偏差和新板盲孔。障碍物 datum 为 hole_pattern 时按孔阵列定位，默认跟随轨端。
    axial_budget 给出轴向误差单项和同时增加的整微米上限。通孔两深度误差联动。仅供几何复核。
    计入直拔行程时读取 axial_budget_with_follow。
    compare_creo_socket_caps 对照导轨试算尺寸和本地圆柱头内六角料号，保留目录冲突和安装限制。
    rail_mount 依据新板孔位筛选螺钉和直拔工具，邻件坐标用新板局部系。仅试算，须复核轨底退槽及滑块位置。
    rail_mount.parking 以滑块和工具全高投影筛查停位，邻件只填静止件。分步方案须核实临时定位。
    parking.movement 按卸下工具、待装孔为空、工作时全部落座，筛查换位和全行程螺钉头部净距与临时旋合。
    movement.recheck_order 按全部孔的零基下标指定复紧试算顺序，沿用原停位检查回程。
    rail_mount.preload 以工作时最不利单钉载荷联合筛查预紧、防滑和防松。临时夹持另核。
    rail_mount.moving_loads 可按工作行程分配单排孔载荷，要求 trial 和空 loads，绕轨力矩须为零。
    rail_mount.translation 可替代 moving_loads，按完整随动质量、平移加速度、驱动力及其他外力反算轨条受力。
    可选 blank 以居中矩形新毛坯生成试算零件，零件局部 X 指向低端。仅改长度、从高端量的受控尺寸
    和顶面螺孔阵列。options 在同一取放要求下比较原装、复用重排和替换方案，按板长和缸尾空间约束重新求解。
    使用 options 时给原装请求、blank、budget 及自动优化 support_fit，结果在 options 内，不能用无空间约束的单方案代替。
    mount 选取可行新板候选，按登记实体核对高端座通孔、缸颈、台肩、缩回杆尖和尾部，返回静态试装与图纸规格。
    可传 mount.readback 复核同版装配位姿和精确干涉。guide 根据已验装配、长轨和滑块试排截轨和螺钉。
    补 guide.rail 复核独立截轨试件并生成缩回位五件诊断装配，guide.readback 复验实装干涉。
    可再传 motion 假设缸杆、螺母和滑块等量随动，核对外部净距，分别按 low、high 登记两工作端试件与装配复开记录。
    双端复开后，bridge 按螺母端面和滑块四孔反算刚性台阶推板，返回零件和图纸试画规格。补 saved、low、high
    可复核实际座面、随动净距及六件装配干涉。再传 bridge.fastening 筛查全牙内六角螺钉目录和偏差，
    补其 saved 核对包络试件、四处座面和两端直拔工具空间。补其 low、high 复核十件装配。
    原六件装配两端复核后，bridge.rod_probe 按杆尖实测轮廓复算螺纹环带重叠，生成独立无牙对照件。
    补其 saved、low、high 核对去料范围和两端对照干涉。原干涉保留，对照件不得装机。
    bridge.rod_engagement 依据原推板双端复开记录、杆端轮廓和螺母直孔核对两处轴向旋合区间，并生成端位装配图规格。
    其 setting 另取旋合和行程约束的交集中点，保持原工位与锁母位置。两端分别给出 cylinder_request。
    传回独立的 low/high.cylinder 导出件，逐实体核对后给出试装。两端补 readback 后出复核图。单点无调节余量。
    setting.locknut_access 按六面锁母推导开口检具，比较双端直抽和定轴摆动。角度从 +Y 朝 +Z，绕 +X。
    saved 给复开检具。用 low/high.angle_deg 指定试装方向，补 readback 实测静态干涉。未验转动副、扭矩与螺纹进给。
    加 counterhold 可按活塞杆对称扁位试验双检具。candidates 填扳手目录的名义尺寸、出处及可选价格。
    给两处握持中心距与假设球半径，查 common_tool_pairs。两件检具各给 saved，counterhold.low/high 各填
    rod_deg、nut_deg，另给八件装配 readback。目录初筛、握持球和静态试装均不确认真工具适用。
    两端试装读回后，可加 counterhold.turn，填 basis、hand（right 或 left）、backoff_deg。
    假设单线、杆固定、旋合下限全程有效，按螺距筛退转、直抽和复位，查 setting.turn 的各工况及两端结果。
    rod_thread、nut_thread 须显式写出螺距。cases 各损失从相应端面量起，含倒角，与实测损失取大。
    shared_window 只供重新设计时试算。移动螺母必须重新校核安装基准、行程、紧固和承载。
    螺纹、传力、偏载、止挡与实际装拆另验。保留 hold。"""
    try:
        if bridge and not motion:
            raise ValueError("bridge requires motion")
        if motion and (not guide or not guide.readback):
            raise ValueError("motion requires guide.readback")
        if guide and not mount:
            raise ValueError("guide requires mount")
        if mount and not options:
            raise ValueError("mount requires options")
        if options:
            if compare_creo_socket_caps:
                raise ValueError("请对每个重排方案单独复核螺钉")
            comparison = compare_layouts(request, options)
            result = {"ok": True, "status": "hold", "production_release": False,
                      "purchase_authorized": False, "motion_authorized": False, "options": comparison}
            if mount:
                from .station_input import traverse_mount
                result["mount"] = traverse_mount(svc().policy, request, comparison, mount, guide, motion, bridge)
            return result
        report = plan_traverse_layout(request)
        if compare_creo_socket_caps:
            rail_mount = (report.get("rail_catalog") or {}).get("mount")
            if not request.rail_mount or not rail_mount:
                raise ValueError("需要有效的 rail_mount 安装试算结果才能比对历史螺钉")
            report["socket_history"] = _socket_history(request.rail_mount.screws.major_mm, rail_mount["screws"])
        return {"ok": True, **report}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_compare_configuration_fit(request: RecordedFit) -> dict[str, Any]:
    """离线复算各姿态中登记零件的位置、双向交量与最小距离。逐件提供局部单实体 STEP。
    位姿为分装坐标系中的毫米刚体变换。保留抑制信息，明确区分归档读数、推算和试算。不能证明原生实装。"""
    from .configuration_fit import replay

    return replay(svc().policy, request)


@mcp.tool(annotations=RO)
@safe
def cad_capture_configuration_fit(request: NativeFit) -> dict[str, Any]:
    """用当前变更的已登记副本，在指定单一 SW 进程依次只读打开各保存构型。要求无打开文档。
    仅核对顶层登记件。按引用构型单独导出单实体零件，比较已启用实例并返回可供变更核对的 readings。
    不切换抑制，不代表装配级切除、动态或采购验收。"""
    from .configuration_fit import capture

    return capture(svc(), request)


@mcp.tool(annotations=RO)
@safe
def cad_check_ecn_configurations(request: ConfigurationStudy) -> dict[str, Any]:
    """逐构型核对变更单增退数量。单独列临时试算、缺失构型、图号别名与数量差异。
    输入为同一装配版本的读数及同一范围的变更前数量。不会推断换装、入库或生效状态。"""
    from ..ecn_configurations import reconcile

    try:
        return dict(ok=True, **reconcile(request))
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_ecn_drawings(notice: ChangeNotice, templates: list[DrawingJob],
                          parts: list[ChangeModel] | None = None) -> dict[str, Any]:
    """按工程设计变更通知单的 A 至 J 列区分新增自制、外购及取消或入库行，离线预检 SW 试画任务。
    rows 逐行传 [原行号, 十列值]，含项目编号、两段表头和明细。可先传空模板查看缺项。
    parts 可传有独立项目、版次及依据的模型，自动生成试画图，数量取变更单。不得与模板重复。
    自制件图号、名称、类别、项目、版次及数量须一致，全部匹配后才返回试画队列。未验证审批或供货状态。"""
    from .sw_preflight import preflight

    try:
        report = plan_changes(notice, [(t.part, t.drawing) for t in templates], parts or ())
        report["jobs"] = report.pop("trials")
        if report["jobs"]:
            trial = [DrawingJob.model_validate(job) for job in report["jobs"]]
            check = report["preflight"] = preflight(svc(), trial, None, None, 25.)
            if check["errors"]:
                report["issues"].append(dict(reason="preflight_errors"))
        if report["issues"]:
            report["jobs"] = []
        return dict(ok=True, **report)
    except (ValueError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_compile_project_brief(brief: ProjectBrief, templates: list[DrawingJob],
                              assembly_template: AssemblyTemplate | None = None) -> dict[str, Any]:
    """按项目功能清单和有来源的长度输入驱动零件及可选单层装配模板，生成试画任务。只读。
    核对模型名、图号和装配用量，返回依据摘要、待核项及参数变化。未检查静态图注或实物。"""
    try:
        if assembly_template is not None:
            assembly_template = assembly_template.model_copy(update={"drawing": assembly_template.drawing.for_ai()})
        return {"ok": True, **compile_brief(brief, [(job.part, job.drawing.for_ai()) for job in templates],
                                           assembly_template)}
    except (ValueError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_support(request: SupportRequest) -> dict[str, Any]:
    """从沿 Y 贯通的空间和总高规划双板四柱支架，单位 mm、mm²。只读，不需要预制模板。
    两板各四个直通孔。由同一基准的最坏偏差、支承、装拆和外形要求生成或核对固定孔距。
    比较两板面积费用及四根隔套总价，再比制造、安装排名。无解时返回各项 rejected，jobs 为空。
    仅试装，未包含紧固件或强度计算。交付前须复核实物、装拆和安全条件。"""
    try:
        return {"ok": True, **plan_support(request)}
    except (ValueError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_measure_support(request: SupportRequest, request_sha256: str, plan_sha256: str) -> dict[str, Any]:
    """复开当前工作区内由 cad_plan_support 生成的 SW 支架，读取三件实体和六个实例。只读。
    用原需求与选型摘要检查孔轴、间距、贴合和总高。仅适用无额外装配切除的试装。
    返回实测记录及文件哈希，实体尺寸符合不代表强度、夹紧或实物验收通过。"""
    try:
        return svc().measure_support(request, request_sha256, plan_sha256)
    except (ValueError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_support(request: SupportRequest, request_sha256: str, plan_sha256: str,
                      bottom: dict[str, Any], top: dict[str, Any], spacer: dict[str, Any],
                      occurrences: list[dict[str, Any]]) -> dict[str, Any]:
    """按原始需求重算四柱支架，核对选型摘要和独立 SW 复开测量记录。只读。
    输入 cad_plan_support 的两个摘要、三份单体测量和六个装配实例。只检查传入数据，
    不打开文件或认证来源。passed 为名义几何结果，不能证明实物接触或承载。"""
    try:
        return {"ok": True, **check_support(request, request_sha256, plan_sha256,
                                           bottom, top, spacer, occurrences)}
    except (ValueError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_spacer(request: SpacerRequest) -> dict[str, Any]:
    """按轴向尺寸链和同轴圆形支承条件筛选直通隔套，生成名义试画任务。只读。
    长度用 mm，面积用 mm²，偏差为对称单侧值。候选单价须同口径，制造和安装排名越小越优。
    先核最坏间隙、壁厚、退让、支承面积和高度，再依次比较成本、制造和安装。无解时 jobs 为空。
    不判断承载、变形、真实接触或工艺能力。改变输入后须重算。"""
    try:
        return {"ok": True, **plan_spacer(request)}
    except (ValueError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_process_order(route: ProcessRoute, points: dict[str, list[float]]) -> dict[str, Any]:
    """按独立工艺顺序和三维流向核对直线设备各站工作点，单位 mm。只读。
    points 为同一坐标系下按工位标识索引的工作点。只判断投影顺序，不验证节拍、干涉或可达性。"""
    try:
        return {"ok": True, **check_process_order(route, points)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_annular_support(request: LipContact) -> dict[str, Any]:
    """按同一接触平面坐标，筛查未变形圆环与平面带宽和凹槽的几何关系，单位 mm。只读。
    strip_y_mm 是包住平面的两条平行线。每条 recesses 只含同一条连续凹陷内路径的实测点。
    返回共面面积上限、居中余量和贯穿内外缘的证据。不能判断泄漏、实际密封力或安全载荷。"""
    try:
        return {"ok": True, **check_annular_support(request)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_port_seat(request: PortSeat) -> dict[str, Any]:
    """以装配姿态复核接头肩面与宿主安装平面。center_mm 为孔轴与该平面交点，outward 指向外侧。
    从公称杆径圆柱的邻接面测轴向肩隙及实际共面面积。仅适用于直圆柱接平肩。投影面积和公称区交叠都不能证明贴合。
    neighbors 可筛查在特定转角、所有插入深度均受固定邻件阻挡的情况。找不到证据也不能判为可安装。"""
    from .step_change import _load
    from ..learn.port_seat import port_contact

    policy = svc().policy
    try:
        return dict(ok=True, **port_contact(request, _load(policy, request.host), _load(policy, request.fitting),
                                            lambda ref: _load(policy, ref)))
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_port_spacing(request: PortSpacing) -> dict[str, Any]:
    """按同向平行接头的整圈转动包络、已装件朝向及净距反求安装顺序和充分孔距。
    一次只转动一件，已装件保持登记朝向。仅比较接头之间，未覆盖宿主、连通性、密封、软管与工具。
    无序列不等于必撞。候选坐标供新布局试算，不得直接移孔。"""
    from .step_change import _load
    from ..learn.port_spacing import inspect_spacing

    policy = svc().policy
    try:
        return dict(ok=True, **inspect_spacing(request, lambda ref: _load(policy, ref)))
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_port_order(request: PortOrder) -> dict[str, Any]:
    """按多个面上的实际接头、堵头及固定障碍试排装入顺序，逐件覆盖整圈转动及从保存位向外的全部轴向位置。
    offsets_mm 逐件试移。另查固定件接触，可指定 passages 从宿主截取局部空腔、跟随锚点试移检查串孔。
    fitting_status 只表示接头间及对固定件的回转净距，unresolved 不证明必撞。宿主整体、软管及工具需另验。"""
    from .step_change import _load
    from ..learn.port_order import inspect_order

    policy = svc().policy
    try:
        return dict(ok=True, **inspect_order(request, lambda ref: _load(policy, ref)))
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_saddle_joint(request: SaddleJoint) -> dict[str, Any]:
    """按夹片通孔、接收件直底孔和安装姿态，核算螺钉头靠近折弯处的支承、干涉和伸入量。
    outward 从接收件指向螺钉头。按外包圆柱试算，候选横移同时改变两件孔位。可输出单孔对新毛坯试件。
    collars 在原孔位核对阶梯垫圈、装反风险和间隙闭合后的孔深，输出试件规格及 STEP。
    不能确认螺纹、预紧力、变形或整机安全。"""
    from .step_change import _load
    from ..learn.saddle_joint import inspect_joint

    policy = svc().policy
    try:
        return dict(ok=True, **inspect_joint(request, lambda ref: _load(policy, ref)))
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_radial_seat(request: RadialSeat) -> dict[str, Any]:
    """圆杆径向接头的居中环形肩面。axis_center_mm 为孔轴与杆轴交点，outward 沿孔轴指向外侧。
    按给定尺寸筛选平面宽度、刀径和剩余名义深度，尝试在原始 STEP 上重放最浅候选。
    未测量原杆参数。需另验实际座面、刀具路径、螺纹、强度与密封。"""
    from .step_change import review_radial_seat

    return review_radial_seat(svc().policy, request)


@mcp.tool(annotations=RO)
@safe
def cad_check_screw_motion(request: ScrewMotion) -> dict[str, Any]:
    """按装配位姿复核整圈旋拧中随动点是否穿入固定实体。点来自独立 STEP 顶点或 SW 保存显示记录。
    给 solid_clearance_mm 则对一对完整 STEP 按螺旋弦长与进给上界细分。clear 仅说明这对实体的给定路径满足净距。
    points_only 未发现所选点穿入，unresolved 仍有未证区间。须另验其他障碍、管路和工具。"""
    try:
        from .station_input import check_screw_motion

        return dict(ok=True, **check_screw_motion(svc().policy, request))
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "screw motion requires offline geometry support") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_pusher_changeover(request: PusherChangeover) -> dict[str, Any]:
    """复核浮动工件换型时的双端接近、滑移障碍和共用行程。按同一坐标系输入实物与自由态软垫。
    仅在有压缩包络、阻力和误差依据时试算轴向档位。卡住时单独限力。导出仅为接触前的评审件。
    不核密封、变形后包络、支承稳定或动作安全。"""
    try:
        from ..learn.pusher_changeover import review_changeover
        from ..learn.step_pair import _read
        from .station_input import _part_export

        policy = svc().policy
        return dict(ok=True, **review_changeover(request, lambda src: _read(_part_export(policy, src))))
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "changeover requires offline geometry support") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_indexed_transfer(request: IndexRoute, landing: IndexedLanding | None = None,
                              pickup: IndexedPickup | None = None) -> dict[str, Any]:
    """在同一世界坐标系下按工序传播产品功能端方向，比较分度转台各来料的转向需求。只读。
    每次按绕 Z 的有符号 90° 整数倍分度，再加入该站来料。各件 marker 指向组合的同一端。
    saved 是历史姿态，required 才是有独立依据的硬约束。返回缺失方向、冲突、转角与各步证据摘要。
    landing 可选。按同一功能轴心和两站实测位姿，核无转腕提取、等高横移、落座及可选侧移触挡。
    landing.section 在侧移前的局部坐标测剖面跨度，导出试件时跟随工件复测；不推定圆度或密封。
    landing.pusher 由自由态接近、假设同步侧移至挡块、挡后越程三段检查推件与工装或工件的干涉。
    pusher.thread 按杆端、锁母和接头盲孔反算保持气口方向的整圈退让试装，分查工件原位与随动。
    pickup 配合 landing，保持两头位置不变，按上游来料与分度方向重算双杯落点和触挡后再取偏载。共同孔距按两头同一载荷假设复核。
    触挡后没有共用座时，pickup.offset_increment_mm 可按指定步距试移第二头新制座板的两孔和凸台。必须另核装配和后续落点。
    pickup.discharge 将触挡后的产品随同一横移行程送至下一站，按竖直定姿投影估算旁通、接料范围与名义初触。不验证下滑、弹跳或分箱。
    可追加 bins 量取直边出口，试算两箱口的定姿穿越包络、切向离板速度及抬箱范围，开区间端点不计入。须另核实实物运动。
    仅核所列刚性工件和工装，不证明密封、工具避障、实际分度顺序或动作安全，始终保留 hold。"""
    try:
        plan = plan_indexed_transfer(request)
        if pickup:
            from ..indexed_pickup import bind_pickup
            offsets = bind_pickup(pickup, landing)
        if landing:
            from .station_input import _part_export
            from ..learn.indexed_landing import check_landing
            from ..learn.step_pair import _read

            policy = svc().policy
            def load(part):
                return _read(_part_export(policy, part))

            from .station_input import check_screw_motion
            plan["landing"] = check_landing(landing, plan, load,
                                            turn_check=lambda q: check_screw_motion(policy, q))
            if pickup:
                from ..learn.indexed_pickup import review_pickup

                plan["pickup"] = review_pickup(pickup, landing, offsets, plan, load)
        return {"ok": True, **plan}
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "landing checks require offline geometry support") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_audit_assembly_identities(records: list[NamedTree | SavedInventory]) -> dict[str, Any]:
    """跨项目筛查同名异构装配。2 至 128 个不同 source，全用一种证据。STEP 用文件 sha256 和含根的 rows，
    按产品名比较各层子树。原生用 cad_read_balloon_children 的 scope_part_no、scope_configuration、
    scope_sha256、inventory，按图号比较启用叶件摘要与引用配置的用量，不比较安装位置。
    beyond_common 为超出各版本共同数量的直接子项或叶件。同名差异待审，不验证原件或认定互换。"""
    try:
        return audit_assembly_identities(records)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_read_balloon_children(file: str, occurrence: str | None = None) -> dict[str, Any]:
    """只读当前工作区已保存 SW 装配。可用 occurrence 指定顶层子装配的原生实例名，省略则以文件为根。
    按当前配置排除压缩项及明细排除项，返回相对叶件路径到 [SHA256, 引用配置] 的 inventory。
    各换型版本分别读一次，将清单列表传给 DrawingSpec.balloon_children 对应的规划实例 ID。
    仅供引线选点，不证明可见性、几何互换或工艺合格。"""
    return svc().read_balloon_children(file, occurrence)


@mcp.tool(annotations=WR)
@safe
def cad_capture_assembly_trial(file: str, solid_bounds: bool = False, include_records: bool = False) -> dict[str, Any]:
    """只读打开一次已保存的 SW 装配。干涉检测前后核对启用树和位姿，要求全部解析且无压缩。
    将完整结构与干涉记录保存到会话输出，readback 给出路径和摘要。include_records 可一并返回原始记录。
    保留全部疑似干涉和确认干涉。两份记录来自同一次打开，不能用于要求两次独立复开的检查。"""
    return svc().capture_assembly_trial(file, solid_bounds=solid_bounds, include_records=include_records)


@mcp.tool(annotations=RO)
@safe
def cad_compare_step_change(request: StepChange, revised: RingFile | None = None, export_expected: bool = False) -> dict[str, Any]:
    """按同一零件坐标比较两个单实体 STEP。change 为相对变长后基体的实际增减料，无变长时相对原件。residual 定位不符合预期的增减料。
    resizes 先按指定轴平移两端，在等截面段缩短或延长。再按 edits 增减料，两个列表都空要求不变。
    仅有原件时可省略 revised 并设 export_expected=true 生成及复开试件，此时未比对新版，matched 为 false。
    matched 只核实体几何，孔壁清单只含完整轴向圆柱，不能验证螺纹、材料、工艺或装配。"""
    from .step_change import compare_files

    return compare_files(svc().policy, request, revised, export_expected)


@mcp.tool(annotations=RO)
@safe
def cad_review_return_panel(request: ReturnPanel) -> dict[str, Any]:
    """从成形 STEP 试展四边各两道同半径 90° 内回边，正面在最低 Z，边沿 X/Y。核对独立切割清单。
    按长短边比较，差值为试算减记录。轮廓采样仅供审图，不能用于下料或证明折弯工艺。"""
    from .step_change import review_panel

    return review_panel(svc().policy, request)


@mcp.tool(annotations=RO)
@safe
def cad_learn_span_driver(request: SpanFamily) -> dict[str, Any]:
    """按同坐标 STEP 验证同族件只在选定轴变长或缩短，再交叉筛选总长驱动尺寸。
    至少三个不同跨度且共同候选唯一才建议名称。原生摘要与尺寸值由调用者登记，尚未核实驱动关系。"""
    from .native_resize import learn_driver

    return learn_driver(svc().policy, request)


@mcp.tool(annotations=RO)
@safe
def cad_balance_span_pair(request: PairedSpan) -> dict[str, Any]:
    """同一多实体 STEP 内固定两外端，按低端件目标总长和中缝反算高端件。比较原装、单边改型及联动改型。
    逐对报告近距、接触和实体重叠。可选择独立去料和复开试件。仅检查登记实体的静态位置，不能验证装配或运动。"""
    from .step_change import balance_pair

    return balance_pair(svc().policy, request)


@mcp.tool(annotations=RO)
@safe
def cad_plan_tube_shift(request: TubeShift) -> dict[str, Any]:
    """对已重建的矩形管孔组搜索满足弯角、端部和孔间净距的最小横移量，复核材料变更。
    可固定装配其余实体检查候选干涉。仅供新制试算，即使无干涉仍需核对配合、载荷和工艺。"""
    from .step_change import plan_tube_shift

    return plan_tube_shift(svc().policy, request)


@mcp.tool(annotations=RO)
@safe
def cad_rebuild_tube_member(request: TubeMember) -> dict[str, Any]:
    """从局部 STEP 重建等壁圆角矩形管，按开孔侧生成试件和图纸规格并核对双向实体差。
    同轴双壁孔分两壁表达。材料、孔用途与公差待核，不能据此放行生产。"""
    from .step_change import rebuild_tube_member

    return rebuild_tube_member(svc().policy, request)


@mcp.tool(annotations=RO)
@safe
def cad_plan_adjuster_travel(request: AdjusterTravel) -> dict[str, Any]:
    """按锁紧排孔、螺钉头部浮动、首末完整牙及端部禁入位置求调节行程。按单个排孔方案核对目标行程。"""
    try:
        return plan_adjuster_travel(request)
    except (ValueError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_trial_adjuster_relief(request: AdjusterRelief) -> dict[str, Any]:
    """从螺钉和背板 STEP 试算开放端避空槽，逐刀径复查保留壁及轴向浮动包络。仅返回试件和重放规格。"""
    from .step_change import _load

    policy = svc().policy
    try:
        from ..learn.adjuster_relief import trial_relief

        return dict(ok=True, **trial_relief(request, lambda ref: _load(policy, ref)))
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_axial_restraint(request: AxialRestraint) -> dict[str, Any]:
    """在已登记的装配 STEP 中固定其余实体，试移单个实体，复核名义扫掠和端点接触变化。
    每个试移量相对原位。只做刚体几何检查，不能确认螺纹、摩擦、预紧力、原生配合或真实保持能力。"""
    from .step_change import check_axial_restraint

    return check_axial_restraint(svc().policy, request)


@mcp.tool(annotations=RO)
@safe
def cad_compare_assembly_change(request: AssemblyChange) -> dict[str, Any]:
    """在共同装配坐标下，逐实例、逐实体比较两份已登记 STEP，核对位姿、来源、构型和局部改动。
    targets 以旧版登记键指定预期实例位姿和局部变长、增减料。未声明的成员要求保持不变。
    diagnose_bores 可反推局部平移和新直圆孔，逐孔筛查配套圆柱的名义径向间隙，保留未授权变更。
    登记来自独立记录，不能从 STEP 顺序推断。matched 仅针对所给记录和实体，不验证配合、干涉或原生特征。"""
    from .step_change import compare_assembly

    return compare_assembly(svc().policy, request)


@mcp.tool(annotations=RO)
@safe
def cad_check_panel_insert(request: PanelInsert) -> dict[str, Any]:
    """在同一装配 STEP 中分开检查穿板件在指定板厚内的净距、法兰贴合面积和背件间隔。
    仅适用于安装基面平行坐标平面、已确认局部板厚和安装方向的实体。不验证装入路径、夹紧及承载。"""
    from .step_change import check_panel_insert

    return check_panel_insert(svc().policy, request)


@mcp.tool(annotations=RO)
@safe
def cad_fit_end_clearance(request: EndClearance) -> dict[str, Any]:
    """按固定两端面、净距预算和加工步长反算最小对称内收量。保持中段，分别缩短两段等截面区域并移动端部附件。
    复开试件核对中段、端隙和静态重叠。仍须另查随动依据、装配、支承强度和全行程。"""
    from .step_change import fit_end_clearance

    return fit_end_clearance(svc().policy, request)


@mcp.tool(annotations=RO)
@safe
def cad_read_sw_part_bounds(request: SavedPartBounds) -> dict[str, Any]:
    """对照 SLDPRT 保存构型和模型头，读局部包围盒并按实例位姿换算世界外框。
    仅支持已验证的 17000 版 Config-0 记录布局，结果用于外围包络初筛，不能证明实体或装配状态。"""
    from .step_change import read_sw_part_bounds

    return read_sw_part_bounds(svc().policy, request)


@mcp.tool(annotations=RO)
@safe
def cad_plan_socket_group(request: SocketGroup, export_step: bool = False) -> dict[str, Any]:
    """从正交板件的装配位姿配对直通孔和贯穿螺纹孔，反算共用头下长度。按偏差、送入方向和工具包络推算顺序。
    未装紧固件的装配只建一份，copies 用于整批计量。给出 trial_code 与试装材料可生成 cad_build_checked 步骤。
    reviews 可按编码绑定 STEP 和安全成本证据。export_step 复开简板试件，核对全体相交和螺钉位置。
    工具包络仅作筛查，不能证明承载、防松或真实安装。"""
    from .socket_trials import review

    service = svc()
    try:
        samples = {k: review(service, r.source, k) for k, r in request.reviews.items() if r.source}
        result = plan_socket_group(request, service.library, samples)
        if export_step and result["trial_steps"]:
            from ..learn.socket_group import export_group

            result["trial_step"] = export_group(request, result, service.library)
        return dict(ok=True, **result)
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED

        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_beam_hook(request: BeamHook, export_step: bool = False) -> dict[str, Any]:
    """从接架和实测梁背位置试排可拆止挡。按板件、孔位和安装行程筛查，计算单向拉出时的名义弯曲及螺栓剪力。
    可选 fastener 试排库件和正面送入顺序。export_step 返回复开过的试装 STEP，底孔与光杆重叠单列待核。未验证防脱、机架承载或实机安装。"""
    try:
        library = _svc.library if _svc is not None else None
        report = plan_beam_hook(request, library)
        if export_step and report["trial_steps"]:
            from ..learn.beam_hook import export_trial

            report["trial_step"] = export_trial(request, report["trial_steps"], library)
        return dict(ok=True, **report)
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED

        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, ArithmeticError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_landing_stand(request: LandingStand) -> dict[str, Any]:
    """按等高交接矩形生成两侧立板式接架，逐工况初筛板厚、滑移与倾覆。
    输出试装零件、装配与出图步骤。未核连接或动态，不能据此放行。"""
    return dict(ok=True, **plan_landing_stand(request))


@mcp.tool(annotations=RO)
@safe
def cad_check_slide_support(request: SlideSupport) -> dict[str, Any]:
    """在共面直线滑移全过程核对等高接触凸包与各载荷的重心投影范围，报告首次失去余量的行程。
    只计重力，不代替稳定性、承载、定位及动态复核。"""
    return dict(ok=True, **check_slide_support(request))


@mcp.tool(annotations=RO)
@safe
def cad_check_pivot_withdrawal(request: PivotWithdrawal) -> dict[str, Any]:
    """各组停门后，逐段核对分块载荷包络沿世界坐标轴移出时与局部件、外围件及其他包络的净距。
    输出初位、全段和终位。包络命中须追查实物，须另验开门过程、接托和抓取条件。"""
    from .step_change import check_pivot_withdrawal

    return check_pivot_withdrawal(svc().policy, request)


@mcp.tool(annotations=RO)
@safe
def cad_check_pivot_context(request: PivotContext) -> dict[str, Any]:
    """将原版局部实体逐一匹配到总装 STEP，再核对新版与剩余固定件的静态及旋转净距。
    额外包络命中仅提示需补实体。局部内部各对另用 cad_check_pivot_sweep，不能据此放行。"""
    from .step_change import check_pivot_context

    return check_pivot_context(svc().policy, request)


@mcp.tool(annotations=RO)
@safe
def cad_check_pivot_sweep(request: PivotSweep) -> dict[str, Any]:
    """核对同一 STEP 中各刚性组绕平行轴独立转动时的组间和对固定件的净距。未分组实体视为固定。
    用全角度包围盒与角区间细分求净距下界，返回实测冲突姿态。接触、间隙不足或超预算保留待核。
    inspect_seats 可检查零位平面接触面积、开启后的分离区间和潜在滑擦。不能自动认定贴合合理。
    不检查组内静态干涉，也不证明所给轴线、载荷或原生配合正确。"""
    from .step_change import check_pivot_sweep

    return check_pivot_sweep(svc().policy, request)


@mcp.tool(annotations=RO)
@safe
def cad_trial_pin_relief(request: PinRelief) -> dict[str, Any]:
    """在同一 STEP 内核实销、导向孔和相邻支承壁。按给定直径试切单壁，复开核对剩余间隙和静态干涉。
    仅用于分件加工方案评审，不定义销配合、公差、强度或运动安全。"""
    from .step_change import trial_pin_relief

    return trial_pin_relief(svc().policy, request)


@mcp.tool(annotations=WR)
@safe
def cad_trial_native_resize(request: NativeResize) -> dict[str, Any]:
    """从等截面变长方案计算各轴总长，调用 SolidWorks 核对独立母件和驱动尺寸，另存改型并复开重测。
    默认 dry_run 仅预检。执行后核对实体增减料、体积、外框和尺寸。失败回退工作区，不写源件。
    独立零件可按总长和局部毫米尺寸试改。局部尺寸须声明预期去料，按尺寸重建后复核实际去料位置。
    仅改局部时 resizes 和 drives 都传空列表。可选回边板试展只用于复核，不验证装配和工艺。"""
    from .native_resize import trial_resize

    return trial_resize(svc(), request)


@mcp.tool(annotations=RO)
@safe
def cad_verify_assembly_step(request: AssemblyStep) -> dict[str, Any]:
    """按装配规格和独立单件 STEP 核对多实体导出，区分缺件、额外实体、位置偏移和几何歧义。
    matched 仅表示实体匹配。可选 sweep 在匹配后独立复核两组间的刚性直线行程、越程和净距。
    carriage 复核主行程与独立直线轴的全部位置组合，可在实测底孔增设分段外形和保存位装拆包络。"""
    from .native_step import review_export

    return review_export(svc().policy, request)


@mcp.tool(annotations=RO)
@safe
def cad_check_native_step(request: NativeStepCheck) -> dict[str, Any]:
    """在空闲 SW 实例中逐件复开当前变更内的 SLDPRT，按指定活动构型重导 STEP，原位双向比较单实体。
    preflight_only=true 时只查文件摘要和单件 STEP 导入，不操作 SW。默认先预检，异常则整批暂缓。
    file、sha256、configuration 为工作区原生文件、摘要和构型。step、step_sha256 为毫米 STEP 绝对路径和摘要。
    可给 assembly 同时核对指定装配活动构型中每个所选零件的所有启用实例。仅核几何和引用，不证明材料、版次或投产资格。"""
    from .native_step import check

    return check(svc(), request)


@mcp.tool(annotations=RO)
@safe
def cad_read_assembly_structure(file: str, solid_bounds: bool = False) -> dict[str, Any]:
    """只读会话工作区的已保存 SolidWorks 装配，返回活动配置的完整启用树、位姿和文件哈希。
    native 含根，locations 不含根。压缩项另列，无法解析或引用不符时停止。solid_bounds 可附每个实体的装配坐标包围盒。"""
    if solid_bounds:
        return svc().read_assembly_structure(file, solid_bounds=True)
    return svc().read_assembly_structure(file)


@mcp.tool(annotations=RO)
@safe
def cad_compare_structures(request: StructureCheck) -> dict[str, Any]:
    """按完整名称逐层核对原生启用树与外发装配树，定位上级用量和随之变化的子项。
    两侧均含 path=[] 根，definition 在各自来源内唯一标识文件与配置或产品定义。
    aliases 只填已核实的外发全名到原生全名。仅读取传入记录，不核实来源、姿态或供货范围。"""
    try:
        return compare_structures(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_assembly_support(request: AssemblySupport) -> dict[str, Any]:
    """按装配学习记录 record、预期 configuration 和必需的顶层承重实例名 required_supports 审核自重计算条件。
    installation 提供同一源文件摘要、完整启用清单、文档坐标接触点、到地面坐标的刚体变换与重力加速度。
    地面为 Z=0，+Z 向上。缺项只返回 blockers。仅核对所给记录和静态竖向自重，不能验证实物或放行。"""
    try:
        return check_assembly_support(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_support_envelope(request: SupportCheck) -> dict[str, Any]:
    """给定水平面内的接触点、竖直向下合力及其作用线，按工况检查支承多边形与各点非负静反力上下界。
    inactive 指定离地支点。各点极值独立，不能叠加。仅适用于共面竖向点支承，无水平载荷、附加力偶或锚固拉力。
    不预测实际刚度分配、动态稳定性或许用载荷。"""
    try:
        return support_envelope(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_supply_boundaries(request: SupplyCheck) -> dict[str, Any]:
    """核对单份总装 master 与明确指定的采购边界 lines。每行绑定来源摘要、工作表、行号、图号、名称、版本、
    单位、数量、定义与完整安装路径。每条路径按一单位计，核对祖孙重复、数量差和未覆盖叶项。
    仅检查所给映射，不验证物料身份、供货条款或备件，不减少审图任务。"""
    try:
        return check_supply(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_definition_review(request: DefinitionTree) -> dict[str, Any]:
    """在单份装配树内按定义拆分审图任务，隔离同名异定义。传 STEP 文件 sha256 与含根的 rows，每行 path、name、definition。
    返回各定义的安装路径、每父项用量、重名组和受影响上级。同定义异构时停止拆分。
    collision_evidence 按直接子项定义和单台用量分组，列出不同子项及直接使用位置。缺项按本次导出中零次计。
    number_candidates 提示名称不同但前缀疑似同图号的定义。可选 geometry 接收同摘要 step-leaf-solids 输出，
    按定义号和原名核对末级实体，报告覆盖率、局部尺寸与体积差值，未测项不作零值处理。
    使用 --members 保留杆件位置、截面、完整侧壁圆柱段及体积残差。cylinder_fragments 为未配对内圆柱面，不能推断孔深或螺纹。
    仅核对文件内结构，不认定物料身份，不检查位姿，不直接用于生产或采购。"""
    try:
        return plan_definition_review(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_assembly_breakdown(request: LocatedTree) -> dict[str, Any]:
    """从单份含根的 STEP 位姿树按定义拆分审图任务。传 sha256 和 rows，每行 path、name、definition、matrix_mm。
    level 从叶项 0 起，per_parent 为每个父实例的直属用量，paths 保留全部安装路径。
    同定义异构时停止归并，重复装配相对位姿异常会标记本项及上级。须另核几何、配置、供货范围与出图要求。"""
    try:
        return plan_breakdown(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_subassembly_exports(request: SplitCheck) -> dict[str, Any]:
    """核对总装 master 与独立导出的顶层子装配 modules。各文件传 sha256 和含根的 rows，
    每行含 path、name、definition 及在本文件坐标系中的 4×4 刚体 matrix_mm。本地 learn step-structure --poses 返回 sha256.step、root 和 locations，按 [root, *locations] 组装 rows。
    同名模块只传一份，重复安装逐处检查。返回模块到总装的矩阵、层级及位姿差异、单列的直属零件。
    只核对所传结构与位姿，不核实源文件、实体外形、接触或采购范围。"""
    try:
        return check_split(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_occurrence_poses(request: PoseCheck) -> dict[str, Any]:
    """标出同一产品同位姿的所有路径。提供 native 时，在共同基准下核对唯一对应关系。
    不含根，matrix_mm 为到共同坐标系的 4×4 行主序刚体变换，平移在末列。两侧应采用相同范围。
    不比较实体形状，不推断干涉或自动扣减采购数。"""
    try:
        return check_occurrence_poses(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_saved_learning(request: SavedLearning) -> dict[str, Any]:
    """按调用方提供的 SW 保存索引分字段学习。先用 cad_plan_file_learning 核对文件，按摘要绑定读取的字段。
    completed 仅放已核字段，candidates 放待学字段。完整保留 properties、material、text_fields、truncated_fields。
    只在逐项核实编号、数值和拼接列后忽略同一行内的参数排列。装配组件文本保留重复次数。
    单份同类对照或 compare_to 指定已核来源时返回变化字段。带 delta_from 的任务按 captures.field_deltas
    核对行增减、编号尺寸、显示精度及未覆盖内容。只代表索引文本，不证明几何、引用、数量或可互换性。
    """
    try:
        return dict(ok=True, **plan_saved(request))
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_file_learning(request: FileLearning) -> dict[str, Any]:
    """只读计算本批 CAD 文件内容摘要，跨目录和名称复用已学问题。每批最多 4096 项。
    candidates 按 source 分单元，items 给文件绝对路径 file、method、configuration、可选 sha256 和 depends_on。
    每项须完整声明输入及引用。含外部引用的装配布局另用 cad_plan_assembly_learning。
    completed 给已核学习记录的 JSON 绝对路径 file 和 sha256。合计最多 32 MiB。
    记录格式为 format=cadmcp-file-learning-v1 和 records 数组，每条含 source、item、fingerprint、
    status=learned 和单行 finding。只存核实的成果，禁止将计划当成果。冲突和缺少依赖成果时重新排队。
    只执行 study_batches，await_result 等首例成功。相同文件不能证明设计安全或几何可用。
    """
    from .station_input import file_learning
    return dict(ok=True, **file_learning(svc().policy, request))


@mcp.tool(annotations=RO)
@safe
def cad_plan_pair_learning(request: PairLearning) -> dict[str, Any]:
    """跨工位按已学基准件与配套件的相对位姿去重。只比较调用方选定的同父零件，不读取磁盘。
    reference 给已学实例组，anchor 指定基准，candidates 给一个或多个总装的实例。摘要或构型不符、
    同组配对不唯一、未经确认的根层散件须复核。仅 study 需要新学，重复位置不能证明工序状态或免除整机干涉检查。"""
    return dict(ok=True, **plan_pair_learning(request))


@mcp.tool(annotations=RO)
@safe
def cad_plan_assembly_learning(request: AssemblyLearning) -> dict[str, Any]:
    """从 SW 原生装配快照自动提取差异学习任务。只读核对快照和引用摘要。
    completed 仅放已学布局，candidates 放待学布局。datum 指定基准实例全路径。
    relative_to 可逐项指定随动单元内的局部基准，键值均为斜杠分隔的原生实例路径，默认相对 datum。
    roles 可把已确认的路径映射到稳定角色。保留重复实例和层级。一个已学布局时另列角色差异。
    grouping_proposals 按共同刚体位移给出分组建议，核实后才可把两侧映射合入 relative_to，不能推断机械连接。
    可选 screen_distance_mm 以两份静态快照的实体包围盒筛选相邻件，changes.neighbors 单列跨组复查项。
    neighbor_exports 复算变化对的实体最小距离和最大单体对重叠体积。缺少对应导出的一侧不作判断。
    包围盒相交不证明干涉，未入列也不能豁免间隙、运动路径或安装检查。
    位置按 1e-6 mm、旋转矩阵元素按 1e-9 分格。仅复用文件身份及相对姿态，需独立验证实际设计和干涉。"""
    from .station_input import assembly_learning
    return dict(ok=True, **assembly_learning(svc().policy, request))


@mcp.tool(annotations=RO)
@safe
def cad_plan_learning_delta(completed: list[StudyUnit], candidates: list[StudyUnit]) -> dict[str, Any]:
    """历史学习先按单元拆分，只为差异排队。completed 只放已完成学习的记录，candidates 放本批待学单元。
    每个 source 唯一。items 按独立问题分项，method 包括方法版本，configuration 给适用构型，
    sha256 给该项完整证据摘要，缺证据传 null。depends_on 从接口角色或实例位号映射到本单元项名。
    只学 study，reuse 引用旧成果，await_result 等首例成功，verify_input 先补证。仍需独立设计验证。
    只调度 study_batches 中的任务，按批次推进，每项的 requires 摘要全部成功后方能运行。"""
    try:
        return dict(ok=True, **plan_delta(completed, candidates))
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_prepare_review_copy(structure: ReviewFile, interference: ReviewFile,
                            drawings: DrawingSet | None = None) -> dict[str, Any]:
    """为单层 SW 试装生成待审副本清单。给同版结构与精确干涉记录，含图纸时另给完整 DrawingSet。
    仅返回数据。按 files 复制到独立目录，把 manifest 对象单独存为同目录 JSON，另行记录其 SHA-256。
    清单含源路径用于重绑。同名不同构型或端位分目录传递。此流程不代替发布交付。"""
    from .review_copy import prepare_copy

    return dict(ok=True, **prepare_copy(svc().policy, structure, interference, drawings))


@mcp.tool(annotations=RO)
@safe
def cad_check_review_copy(manifest: ReviewFile, verify_loaded: bool = False,
                          reprint: ReviewFile | None = None) -> dict[str, Any]:
    """按独立核实的清单摘要核对同目录审图副本。第一步返回 cad_change_begin 所需 sources 与 reference_map。
    在空闲 SW 导入新会话后传 verify_loaded=true，有图册时同时提供 cad_prepare_review 生成的 reprint 证据。
    复开检查本地引用、构型、位姿、干涉区域、视图与重印结果。原有干涉和签审要求保留。"""
    from .review_copy import check_copy

    return dict(ok=True, **check_copy(svc(), manifest, verify_loaded, reprint))


@mcp.tool(annotations=RO)
@safe
def cad_plan_drawing_reuse(request: DrawingReuse) -> dict[str, Any]:
    """按单层或多级装配的已核实明细，从指定审图记录中查找可复用的自制件图。
    scope 同 cad_check_drawing_set 或 cad_check_drawing_tree，未选图时 parts 传空数组，勿传 reprint。
    reviews 各给审图证据 JSON 绝对路径 file 和 sha256。仅合并模型、图纸、PDF 摘要和字段一致的副本。
    check_request 非空时送回原配套检查工具，再复核视图构型、签审和交付范围。不会登记图纸或放行。"""
    from .drawing_set import check_drawing_set
    return dict(ok=True, **check_drawing_set(svc().policy, request))


@mcp.tool(annotations=RO)
@safe
def cad_check_drawing_set(request: DrawingSet) -> dict[str, Any]:
    """跨批次复核单层 SW 装配的配套零件图。assembly 和 parts 各给 cad_prepare_review 的证据 JSON
    绝对路径、摘要和图名。导入图按记录中的完整文件名查找，保留原规划待核。structure 给同版 cad_read_assembly_structure 的完整 JSON 路径和摘要。
    requirements 按图号给用途、依据及可选要求版次。仅 make 统计配套。核对明细、序号指向的原生实例、
    原生件摘要、图号、名称、材料和印字。linked 仅指文件与字段匹配，另核 pending、视图构型和独立交付基线。"""
    from .drawing_set import check_drawing_set

    return dict(ok=True, **check_drawing_set(svc().policy, request))


@mcp.tool(annotations=RO)
@safe
def cad_check_drawing_tree(request: DrawingTree) -> dict[str, Any]:
    """逐层核对刚性 SW 总装、子装配和零件的配套图。root 和 modules 各给 assembly 审图记录、
    structure 完整回读记录和要求版次 revision。每个装配文件及构型提供一项。parts 和按零件图号列的
    requirements 同 cad_check_drawing_set。按完整路径核对各级子件、相对位姿和明细，totals 只计末级件。
    若跨批次装配引用重绑，另传 reprint.review 整套复印证据和 reprint.structures 各装配文件名对应的复读记录。
    仅供核对，不替代独立交付清单、零件视图构型或采购和生产审核。"""
    from .drawing_set import check_drawing_set

    return dict(ok=True, **check_drawing_set(svc().policy, request))


@mcp.tool(annotations=RO)
@safe
def cad_check_balloon_clearance(review: ReviewFile, drawing: str, clearance_mm: float,
                                before: ReviewFile | None = None) -> dict[str, Any]:
    """单页 SW 平面装配图的圆圈序号与尺寸线复核。review 给 cad_prepare_review 的证据 JSON 绝对路径和摘要，
    drawing 按证据中的图名，clearance_mm 是纸面试排要求。只识别成对封闭箭头与平行界线的水平、竖直尺寸。
    simulation_only 时仅提出位置，先用 cad_edit_existing 预检。重印后 before 给同会话原证据，核对移动结果。
    仅检查已识别几何，需另审文字、轮廓、工艺和安全。"""
    from .balloon_clearance import check_balloon_clearance

    return dict(ok=True, **check_balloon_clearance(svc().policy, review, drawing, clearance_mm, before))


@mcp.tool(annotations=RO)
@safe
def cad_check_drawing_views(request: DrawingSet) -> dict[str, Any]:
    """在空闲 SW 会话只读复开单层装配图和所有已配套自制件图，逐视图核对模型和构型。
    request 同 cad_check_drawing_set。先把装配、所有零件与选中图纸的同名副本放入同一工作区根目录。
    将重载的装配实例、构型和位姿与结构记录比对，核查剖视等派生视图。范围外项目仍待审，不授权生产。"""
    from .drawing_views import check_drawing_views

    return dict(ok=True, **check_drawing_views(svc(), request))


@mcp.tool(annotations=RO)
@safe
def cad_check_drawing_tree_views(request: DrawingTree) -> dict[str, Any]:
    """在当前空闲 SW 工作区逐张复开已重绑的多级装配图册。request 同 cad_check_drawing_tree，必填 reprint。
    检查原生视图构型及加载时的各级零件位姿。仍需检查保存标记、配套范围和工程要求。"""
    from .drawing_views import check_drawing_views

    return dict(ok=True, **check_drawing_views(svc(), request))


@mcp.tool(annotations=RO)
@safe
def cad_check_rebound_prints(request: DrawingSet, views: ReviewFile, reprint: ReviewFile) -> dict[str, Any]:
    """只读核对 SW 重绑后的单层装配图册。request 与 cad_check_drawing_views 相同。
    views 指向该工具重绑后的完整结果 JSON，reprint 指向同一会话 cad_prepare_review 的 evidence 文件。
    两项均给绝对路径 file 和 sha256。逐张核对新文件、打印实际引用图谱与前版 PDF，保留待审项。"""
    from .drawing_views import check_rebound_prints

    return dict(ok=True, **check_rebound_prints(svc().policy, request, views, reprint))


@mcp.tool(annotations=RO)
@safe
def cad_check_assembly_revision(request: RevisionReadback) -> dict[str, Any]:
    """按单件替换计划复核两版单层 SW 总装。plan 用 cad_plan_assembly_revision 的输入。
    before 和 after 各给 cad_check_drawing_set 输入、带位姿的精确干涉报告路径和摘要、总装版次、
    替换件图号、原生摘要和构型。按来源文件名和设计位姿认定实例，仅支持原点定位。
    列出未选图、未决项和干涉变化，保留原有干涉。仅审阅，不授权采购、生产或豁免。"""
    from .drawing_set import check_revision

    return dict(ok=True, **check_revision(svc().policy, request))


@mcp.tool(annotations=RO)
@safe
def cad_check_bom_scope(request: SheetScope) -> dict[str, Any]:
    """逐项对照独立清单、装配实例、SW 序号、原生明细和 PDF 印字。只读，不访问文件。
    review 取 cad_prepare_review 证据中的单个 drawings 条目。expected 以来源为键，observed 把实测
    实例路径映射到来源。单张平铺表按本图计数，外购量按整机唯一实例路径核对，试件不计采购。
    返回未决项和采购差量，不验证调用方提供的清单来源，不签发采购单或制造许可。"""
    try:
        return {"ok": True, **check_bom_scope(request)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_review_pad_support(request: PadRing, file: str, table: TableOccurrence,
                           stack: PadStack | None = None) -> dict[str, Any]:
    """按实际单实体转盘 STEP 底面裁剪辅助件背面，逐个检查通孔对盲孔及转盘贯通孔遮挡。
    file 为允许读取的绝对路径，table 包含 id、文件名、sha256 和世界坐标 3×4 刚体 pose。需 OCP。
    可选 stack 用同一载具 STEP 的各实例位姿，按贴合、通牙和平端销假设复核遮挡孔的轴向余量。
    stack.locator_review 可查一圆孔一短槽的完整直壁、槽向及固定姿态下的销距和横向误差。
    同时提供 limits 和 bolt_fit 可联合检查销、螺杆和头部在逐件微调与固定工装下的平移余量。
    补充 stack.driver_access 可查头部下沉量及批头、夹持器沿 +Z 进出各载具的空间。
    stack.driver_obstacles 可登记与载具 STEP 同目录的周边零件及当前位姿。
    也可用 stack.driver_catalog 替代单把工具，筛选覆盖全部螺钉的最低增量成本组合。"""
    from ..errors import CAPABILITY_UNSUPPORTED, DOC_NOT_FOUND
    from ..learn.pad_support import review_support
    from .thread_review import _source

    try:
        if Path(file).name != table.file:
            raise ValueError("table filename mismatch")
        data = _source(svc().policy, file, (".step", ".stp"), table.sha256)
        if stack:
            from ..learn.pad_stack import review_stack

            carrier = stack.carriers[0]
            if Path(stack.carrier_file).name != carrier.file:
                raise ValueError("carrier filename mismatch")
            source = _source(svc().policy, stack.carrier_file, (".step", ".stp"), carrier.sha256)
            obstacles = {}
            for item in stack.driver_obstacles:
                key = (item.file, item.sha256)
                if key in obstacles:
                    continue
                path = Path(stack.carrier_file).with_name(item.file)
                obstacles[key] = _source(svc().policy, str(path), (".step", ".stp"), item.sha256)
                if sum(map(len, obstacles.values())) > 48*1024**2:
                    raise ValueError("split oversized driver obstacle sources")
        report = review_support(request, table, data)
        if stack:
            review_stack(report, table, data, stack, source, obstacles)
        return {"ok": True, **report}
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline STEP geometry support") from exc
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read table STEP") from exc
    except (ValueError, OverflowError, IndexError, KeyError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_pad_ring(request: PadRing) -> dict[str, Any]:
    """绕世界 Z 轴整圈复核径向安装的双斜面辅助件。局部 X 径向向外，Y 向上，Z 沿负切向。
    按毛坯包络求固定障碍净距下界，单独计算固定冠顶点在平面内避开孔口的投影角段。
    不证明实际滚轮接触、载荷、支承开孔或其他未列入的障碍。"""
    try:
        return {"ok": True, **plan_pad_ring(request)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_rotary_clearance(request: RotarySweep) -> dict[str, Any]:
    """按右手角度连续筛查绕 X、Y 或 Z 转动的矩形包络。输入零度时的六界，依次为每轴最小、最大值。
    stationary 为固定障碍，可沿一个坐标方向试移一项。mirrored_mate 仅适用于镜像反向等幅双开。
    access 联查零位开门、停门误差、沿轴直提、可选横移及越过指定平面抽出。返回角度沿开门顺序列出，端点不计入。闭门贴合仅作条件分析。
    角区间沿实际转动顺序，净距不足或相等均需复核。仅查给定包络，不代表实体、实际限位或安全放行。"""
    try:
        return {"ok": True, **plan_rotary_clearance(request)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_linear_clearance(request: LinearSweep) -> dict[str, Any]:
    """沿世界单轴平移时，按零位包围盒连续筛出接触区间与漏检位置，单位 mm。只读。
    zero_boxes_mm 以实例路径为键，顺序 xmin,xmax,ymin,ymax,zmin,zmax。moving 与 stationary 必须
    刚好覆盖全部路径。limits_mm 给出零位起算的两端偏移，sampled_mm 为已测偏移。padding_mm 为
    每个包围盒每面外扩量，默认 0，实测时按误差指定。只采到区间端点也需补测。可选 relocation
    在指定方向按步长寻找一个固定件的最小合格移量，同时核对其他固定件和移动组全程包络。
    只按提供的刚体包络计算。不能确认实体干涉、旋转或实际装拆，保留 hold。"""
    try:
        return {"ok": True, **plan_linear_clearance(request)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_compare_transfer_rests(variants: dict[str, TranslationCycle], options: FingerImprint) -> dict[str, Any]:
    """为 2 至 4 个产品姿态复算同一双点承托试板。需 receiver 和唯一一档仿形量。
    逐项检查每种产品的承压面、背厚、空间和固定挡板干涉。先最大化跨工况最小几何余量，
    向下取整到微米后并列则依输入顺序。只生成共同试件，不证明载荷、失气保持或交接安全。"""
    from ..finger_support import compare_rests
    from .station_input import translation_cycle

    if options.fixed_handoff:
        raise CadError(SPEC_INVALID, "check each fixed handoff separately with cad_plan_finger_imprint")
    if (not 2 <= len(variants) <= 4 or any(not k.strip() for k in variants)
            or options.receiver is None or len(options.closures_mm) != 1):
        raise CadError(SPEC_INVALID, "provide 2–4 named variants, a receiver and one closure")
    review = options.model_copy(update={"export_mm": None})
    reports = {name: translation_cycle(svc().policy, q, imprint=review) for name, q in variants.items()}
    try:
        return {"ok": True, **compare_rests(options, reports)}
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_finger_imprint(request: TranslationCycle, options: FingerImprint) -> dict[str, Any]:
    """从首段起点的 gripper_trial 反算两指仿形试件。需先核对双孔安装面。
    分开统计夹紧方向的平面投影与横向挡面，逐档扣除产品相交区，限制在滑块前方。
    复开 STEP 核对体积、接触、安装和阶段终点。可按指定档返回两件局部坐标 STEP 的 Base64。
    axial_cases 按离座方向试算楔面静摩擦极限。receiver 试排随产品运动的对侧双点承托板，另查固定板干涉。
    fixed_handoff 按单一仿形量和中心距，反向复核固定接料的七实体同步直线扫掠和周边实体包络。
    fixed_handoff.coupling.try_midpoint 可按伸入区间中点仅调整活塞杆并重新扫掠。锁母和接头保持贴合。
    fixed_handoff.tool_access 用同一装配核对取料及指定阶段末端的锁母、反扭工具和握持空间。缺实体时用边界框保守筛查。
    用 withdrawals 比较整组装入路线，export_pose 可回读一组台外检具试装 STEP。外框不可代替随组实体参与导出。
    仅供设计对照。未证明夹力、余壁、可加工性和连续运动，不得下发动作或投产。"""
    from .station_input import translation_cycle

    return {"ok": True, **translation_cycle(svc().policy, request, imprint=options)}


@mcp.tool(annotations=RO)
@safe
def cad_plan_translation_cycle(request: TranslationCycle) -> dict[str, Any]:
    """从 cad_read_assembly_structure(solid_bounds=True) 保存的完整快照复核多组分段直线平移。
    groups 包括全部活动零件，按刚性随动关系分组。每段给各组相对保存位的累计位移，不旋转。
    比较同步进度与各组独立进度，检查逐实体外包盒，并给出可复核的串并行动作批次或分轴绕行。
    trial 指定单层装配的阶段和疑点序号，可生成疑点及绕行转折位的装配和图纸规格。
    solids 可按原生摘要和构型匹配两实例的局部 STEP，测量逐实体最小间距和重叠体积，细分所选阶段。
    默认独立推进，只有明确联动时选择 synchronized。separated_tail 仅指该对实例从所列进度起的连续净距下界合格。
    solids.pair_trial 按两件的装配位姿生成采样点、终点和已确认净距区间起点的局部复核规格。
    单组移动可改选 sweep，按要求净距加误差搜索全装配邻件。先留空 exports 获取缺少的零件定义。
    补齐后返回各对最近点及共同达标尾段 common_tail，sweep.trial 可带全部随动件及候选邻件生成复装规格。
    sweep.sections 生成起末位最近点剖面，配合 sweep.trial 可取得 section_sheets 的 A3 SVG 复核草稿。
    split_parts 按快照 part_bounds_mm 顺序指定同一零件的实体随动组与依据。body_check 指定阶段列表，
    先留空 exports 筛查所需定义，再按安装包络唯一绑定 STEP 实体，含同一实例中分动实体之间的复核。
    body_indices 是快照从零起算的序号，step_body_ids 是导入后从一起算的序号。分动件不能当作刚性整体出试装图。
    body_check.section 用同一装配剖切平面输出候选件各实体的起末变换、剖面线和 A3 SVG 复核图。
    gripper_trial 以三体平行气爪的局部开合轴核对各阶段位移、样本行程单位和闭合余程试探，
    另查指定姿态的六实体关系。seat_mode=align_outward 按两孔安装面修正滑块起点并用于本次包络与实体复核。
    无 pose_blockers 时可用 cad_prepare_gripper_pose 制作 SW 复核副本，实物开限位与夹力另核。
    预算耗尽、误差带内或求交矛盾均保留待核。STEP 不复现装配级切除和机构变形。
    保留初末接触。未检查组内及静止件之间的干涉，包围盒疑点须回到原生实体复验。禁止直接控制设备。"""
    from .station_input import translation_cycle

    return dict(ok=True, **translation_cycle(svc().policy, request))


@mcp.tool(annotations=RO)
@safe
def cad_plan_cylinder_poses(request: CylinderPoses) -> dict[str, Any]:
    """根据直连气缸的缩回杆尖、锁母接触面与导向轴，计算联动试装的分体位移。只读，单位 mm。
    可选 trial_projection_mm 改变杆端伸入量。translation_mm 对应活塞杆，锁母另用 locknut_translation_mm。
    bodies 记录已核实的原档摘要、配置、轴向基准、杆、锁母和全部固定实体名。alignment 表示局部正轴
    与装配轴正向相同或相反。offsets_mm 须含工作两端。只用于生成试算姿态，不证明连续运动或采购合格。"""
    try:
        return {"ok": True, **plan_cylinder_poses(request)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_cylinder_poses(request: CylinderPoses, joint: CylinderDatum,
                             samples: list[CylinderSample]) -> dict[str, Any]:
    """按逐姿态实测值复核缸座、杆端、锁母与接头。只读。轴线穿过气缸局部原点，平移量单位 mm。
    samples 给出原生复开后两零件到装配的刚体矩阵和该姿态杆尖、锁母面在缸内的轴向坐标。
    joint 为接头局部端面中心和外向单位向量。只复核所给几何数据，不鉴别文件，不批准制造。"""
    try:
        return {"ok": True, **check_cylinder_poses(request, joint, samples)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_hex_key(request: HexKeyFastening) -> dict[str, Any]:
    """从装配快照复核沉孔盲孔组的 L 形直端内六角扳手。单位 mm、度。
    逐一检查插入方向、螺钉退出、弯头、横臂和握持球的连续转动空间。
    区分可整周转动、需六角换位和待复核，目录价仅供参考。不授权施力、采购或投产。"""
    from .station_input import hex_key

    return {"ok": True, **hex_key(svc().policy, request)}


@mcp.tool(annotations=RO)
@safe
def cad_plan_blind_fastening(request: BlindFastening) -> dict[str, Any]:
    """配对装配实位的沉孔与盲底孔，筛选同组螺钉与可直抽的工具长度。单位 mm。
    须提供螺纹深度和候选极限尺寸。缺少邻件 STEP 时用包围盒保守检查，档案底孔只供试算。
    不证明螺纹、强度或现场安装条件，不授权采购、运动或投产。"""
    from .station_input import blind_fastening

    return {"ok": True, **blind_fastening(svc().policy, request)}


@mcp.tool(annotations=RO)
@safe
def cad_check_fork_drive(request: ForkDrive, stop_study: InstalledStop | None = None) -> dict[str, Any]:
    """只读联查开口叉、通孔双挡肩接头、缩回气缸与锁母。叉件沿用座板邻件输入，接头 STEP 已在基板坐标系。
    量取杆尖到入口的距离与贴合所需伸出量，计入两向空程，联算接头及锁母直壁重合和行程余量。
    guide 可选，按顶层装配实位复核单轨多滑块与一侧止挡。另查 guide.issues 和最迟止挡位置，杆端中点不代表导轨通过。
    stop_study 将总装 STEP 的工作越程计入原驱动和导轨复核，按止挡可调区间试移螺栓，复验随动组和最迟止挡。
    需使用原位止挡、基板系装配及相同工作行程。试件仅用于评审，保留原位和试调各自的冲突。
    stop_study.guide_patterns 按试调后的最迟止挡、原滑块孔排和轨座底孔筛查候选轨长与孔列。仅供改型评审。
      无止挡调整区间时可给 stop_study.rail_recovery，检查原孔移轨，必要时保孔试加长并复验试调。轨条与总装试件分开。
    可选 guide_patterns.duty 从随动实体复算双滑块反力和偏载，仅按双向力相加、50 km 基准的滚珠导轨反算额定需求。
      duty.secondary_axes 按各工况指定随动组相对位移及加速度，只核离散载荷，不验证分轴运动净距。
      stop_study.secondary_sweep 可对平行分轴的独立行程组合做组间扫掠，仅限随动组内注册实体，不含附件和固定机架。
      stop_study.load_revision 按试调后装配逐件核对换型范围，扣旧附件、按实孔分段计重，复算同一候选的主轴、导轨及分轴惯性与重力。沿用原产品工况，只供比较。
    滚转静矩单独筛查，缺报价不排名，不验证组合寿命或放行采购。
    零位重叠时可给 guide.profile_check，查看 reference_pairs 各自的 profile 中截面调位证据和轨孔影响。保留干涉，不授权运动。
    guide.shoulder_trial 沿现有滑块实际接触侧试算一体新制板侧肩，复核孔系、止挡和新增材料扫掠。min_bore_gap_mm 限制到孔壁的间距，design 按原板 PartSpec 生成参数板和工程图规格并独立复核实体。可选导出试验 STEP。
    guide.twin_refit 在原支承和移动板间试排双滑块、替代轨和两片转接件。原方案与试验件各自保留问题和限制。
    twin_refit.spacer_fit 按孔边损失反算垫片宽度，按两侧间隙分别试扩贯通槽，区分旧板返修与新制先开槽。只输出试件。
    查 flank_contacts 的原滑块侧面接触及换型后的变化。仅反映同平面接触，定位和传力功能须另核。
    twin_refit.loads 可按随动件实位、质量区间和驱动线复核偏载，按项目分量限值排除超限中心距。未核组合额定值、寿命和冲击。
    loads.accessories 按外购件总重试算未知配重。固定姿态下选各均质实体几何质心或原件局部质心范围，后者只核原件摘要。
    travel_mm 以当前叉位为零，沿缸伸出方向为正。shared_projection 仅为待复算范围，不授权调机、采购或生产。"""
    from .station_input import fork_drive

    try:
        return {"ok": True, **fork_drive(svc().policy, request, stop_study=stop_study)}
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "fork drive requires offline geometry support") from exc
    except OSError as exc:
        from ..errors import DOC_NOT_FOUND
        raise CadError(DOC_NOT_FOUND, "cannot read fork drive source") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_rod_coupling(request: RodCoupling) -> dict[str, Any]:
    """从装配快照与原生关联 STEP 复核直驱气缸、杆端锁母和通孔接头。单位 mm。
    识别缩回杆与锁母，核对随动组、轴向及接合面。扣除实测倒角、扁位和各工况损失，
    交集计算两侧直壁重合与缸端预留允许的伸入量。仅供试算，不证明完整牙、承载、锁紧或真实运动。"""
    from .station_input import rod_coupling

    return {"ok": True, **rod_coupling(svc().policy, request)}


@mcp.tool(annotations=RO)
@safe
def cad_plan_guided_handoff(request: GuidedHandoff) -> dict[str, Any]:
    """固定接料、取料头退开时，求多工况可共用的接料位调整范围。单位 mm。
    各轴统一正方向，required_offsets_mm 改以接料点为零，包含退开全程。allowed_shift_mm 限制接料位相对存档位的调整。
    每站计入导轨、气缸和止挡预算。保留原位冲突，不推断能从原位移动，不核碰撞、力或允许开机。"""
    try:
        return {"ok": True, **plan_guided_handoff(request)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_coupled_axis(request: CoupledAxis) -> dict[str, Any]:
    """按共用缩回气缸、锁母与单实体通孔接头 STEP 联算各站杆端伸入量及刚性止挡退让量。只读，单位 mm。
    接头须按贴合面 X=0、孔轴沿 +X 定位。settings 各站的驱动误差已含设定误差。保留原始范围并按实测直壁收窄。
    查顶层 trial 与 issues，另核紧固、实际牙形、装配位姿、制停和整机路径。不得据此调机或生产。"""
    from .station_input import coupled_axis

    try:
        return {"ok": True, **coupled_axis(svc().policy, request)}
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "coupled axis requires offline geometry support") from exc
    except OSError as exc:
        from ..errors import DOC_NOT_FOUND
        raise CadError(DOC_NOT_FOUND, "cannot read coupled axis source") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_axis_setting(request: AxisSetting) -> dict[str, Any]:
    """在各站工作点不变时，联选直连缸杆尖伸入量和单个刚性止挡的退让量，单位 mm。只读。
    各站 drive 使用移动组实际安装位置。projections_mm 为绝对越面长度，setbacks_mm 正值使止挡远离移动组。
    budget.drive_error_mm 应含杆端设定误差。按最早接触核工作间隙，最晚接触加越程核导轨与气缸。
    保留原位、单调及共用组合的失败依据。不核验螺纹、实体、制停能力或安装路径，不准生产或运行。"""
    try:
        return {"ok": True, **plan_axis_setting(request)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_guided_axis(request: GuidedAxis, budget: AxisBudget | None = None) -> dict[str, Any]:
    """计算直连气缸的闭合伸出量和滑块全长在轨内的名义位移交集。只读。输入同一装配坐标轴下的 mm。
    rail_mm、carriage_mm 是两端坐标，retracted_tip_mm 是缩回时杆端坐标，mating_face_mm 是当前接合面坐标。
    projection_mm 为闭合时杆尖沿伸出方向越过接合面的长度。required_offsets_mm 相对当前滑块，按坐标递增。
    stops 仅填写已核实横向重叠的刚性止挡，toward 指靠近止挡时的运动方向。basis 记录来源和假设。
    datum_study 反算固定组整体轴向平移区间和单挡块接触试算，保留零位和目标区间，不改变原判定。
    可选 budget 给出导轨及驱动的相对误差上界、两端预留量和逐挡块误差。budget_study 分开核算整体调整及只移动缸体的可行范围。
    未知行程需求时保持 hold。不判断实际螺纹、缓冲压缩、载荷或其他碰撞，不批准制造。"""
    try:
        return {"ok": True, **plan_guided_axis(request, budget=budget)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_axial_access(required: list[MountingSite], diameter_mm: float, reach_mm: float,
                          start_mm: float = 0., neighbors: AxialNeighbors | None = None) -> dict[str, Any]:
    """按沉孔轴线生成直线装入空间的圆柱探规规格及放置实例。只读，尚未检查干涉。
    可选 neighbors 逐孔筛查直线探规，支持斜向孔及带实例位姿的局部外廓盒，接触也需复核。
    从孔底肩面沿与 inward 相反的方向量取 start_mm 和 reach_mm，须明确实际工具包络依据。
    仅在隔离试装中构建 probe 零件并追加 components，核对原始装配和加入探规后的精确干涉。
    每个实例为一条独立路径，探规之间的干涉不代表工具碰到产品。探规不得进入生产图或采购清单。"""
    from ..counterbore import plan_access

    try:
        return {"ok": True, **plan_access(required, diameter_mm, reach_mm, start_mm, neighbors=neighbors)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_screen_pneumatic_duties(active: Active, duties: list[Duty]) -> dict[str, Any]:
    """按声明的启用清单逐实例核对双作用气缸的推力、拉力和行程。只读，不选型。
    active 为非空的实例名到型号映射。duties 每个实例最多一项，occurrence、model 必须与清单一致。
    使用整只执行器有效面积 mm²、工况下两腔表压 MPa、损失和需求 N、行程 mm，并提供几何和工况来源。
    缺工况、缺输入或负余量返回 hold。全部满足仅返回 review_only，仍需工程师审核。
    清单由调用方提供，不读取装配，不把同型号气缸的载荷自动均分。"""
    try:
        return {"ok": True, **screen_duties(active, duties)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc), hint="核对启用清单、实例名、型号、工况数值及单位。") from exc


@mcp.tool(annotations=WR)
@safe
def cad_calc(kind: Literal["cylinder", "screw_drive", "belt_drive", "bolt", "slot_travel", "directed_slot_travel",
                           "seat_fit", "insert_fit", "groove_fit", "blind_screw"], params: dict[str, Any],
             parameter_bindings: dict[str, CalculationParameterBinding] | None = None) -> dict[str, Any]:
    """工程初算，返回公式和计算书（有变更会话时计算书存入工作区并随版本发布）。
    cylinder: load_kg 或 force_N, orientation horizontal|vertical, stroke_mm, pressure_MPa=0.5, direction push|pull
    screw_drive: load_kg, stroke_mm, speed_mm_s, accel_time_s=0.2, orientation, lead_mm(可选), screw_diameter_mm=16
    belt_drive: load_kg, stroke_mm, speed_mm_s, accel_time_s=0.2, pulley_pd_mm=30
    bolt: size(M6), count, grade 8.8|10.9|12.9, tension_N, shear_N。均载初筛，不给出扭矩。
    预紧离散、组合工况与防松依据另用 cad_screen_joint_preload 核对。
    blind_screw: 盲螺孔头下长度 length、头下支承面至攻牙件入口距离 grip、螺纹深 thread_depth、
    底钻直段深 pilot_depth 各填 *_mm。核极限时四项均加 *_lower_mm、*_upper_mm 带符号偏差。
    可填 min_projection_mm、min_thread_margin_mm。仅核轴向几何，冲突阻止计算书发布。
    给出最小伸入后，length_window 和 grip_window 分别反算单独改变头下长或夹持厚度的名义区间，
    保持偏差不变，min_inclusive、max_inclusive 标明端点能否取到。实际规格须复算。
    slot_travel: slots 数组，每项填 width_mm、center_distance_mm（两端圆心距）、rod_diameter_mm、
    axial_offset_mm、transverse_offset_mm。偏移为杆心减槽中点，求平行槽中杆相对槽的共同位移区间，仅限几何。
    可选 plate_probe_margin_mm 生成固定杆、移动槽板的五个虚拟干涉试验姿态，包含两处故意越界。
    可选 plate_sweep 提供槽板位移 lower_mm、upper_mm、等截面贯穿厚度 engagement_mm、径向预留 reserve_mm，
    返回预留后的槽板区间、两端名义穿入体积及各槽正负端最小加长量。仅适用于互不连通的平行直通槽和定径杆。
    directed_slot_travel: axis 取 x 或 y，moving 取 plate 或 rods。slots 每项填槽向 axis、
    width_mm、center_distance_mm、rod_diameter_mm、dx_mm 和 dy_mm（杆心减槽中点）。求正交槽共同位移。
    seat_fit: 气缸座开口槽 channel_width_mm、root_radius_mm、孔心至端壁 end_distance_mm、
    shoulder_diameter_mm、across_flats_mm、bore_diameter_mm、pilot_diameter_mm，可选平移量上界 offset_bound_mm、绕导向轴对称转角上界 rotation_bound_deg（0～90°）。
    可成对填写成品孔径下限 bore_min_mm 和导向外径上限 pilot_max_mm，均为表面处理后的绝对直径。
    可另传完整成品轮廓极限组 channel_width_min_mm、end_distance_min_mm、root_radius_max_mm、
    shoulder_diameter_max_mm、across_flats_max_mm。以上均为绝对尺寸，未给的组按名义值处理。
    可给正数 required_gap_mm，按安装后间隙反算成品槽宽下限和当前槽宽下的总转角上限 max_total_angle_deg（含姿态偏角，零度不满足时为 null）。导向或端壁不足时返回阻碍项，不能仅靠加宽解决。
    可选 pose 含 seat_transform_mm、bore_mouth_mm、bore_axis、wall_normal 和 part_transform_mm、pilot_shoulder_mm、pilot_axis、flat_normal。
    两个 4×4 矩阵从各自局部系到同一装配系，点和单位方向用局部坐标。给出姿态时两个上界均为附加偏差。
    可选轴向检查须同传槽深 channel_depth_mm、从肩部起的削平段长 flat_length_mm、孔段厚度 bore_length_mm、导向长 pilot_length_mm。
    孔轴从槽底指向槽口。可加肩至锁母承压面跨度 nut_span_mm 和轴向附加偏移上界 axial_offset_bound_mm。
    groove_fit: 平行直壁槽和立柱 groove、post 各填 *_mm、*_lower_mm、*_upper_mm（带符号偏差），
    另填 offset_bound_mm、min_side_gap_mm、max_total_gap_mm，反推同一验收工序的槽宽范围。
    insert_fit: 圆柱嵌件自由态极限配合。孔径 bore、外径 insert、孔深 depth、长度 length 各填
    *_mm、*_lower_mm、*_upper_mm（后两项为带符号偏差），可选轴线平移上界 offset_bound_mm。
    明确要求极限下仍凸出或留正间隙时，分别启用 require_positive_projection、require_positive_clearance。
    同心 U 口封板可追加 mouth_width_mm、mouth_inset_mm、lip_radius_mm、cover_thickness_mm、back_round_mm、
    end_round_mm 六项，计算自由态重叠体积和名义形心。仅适用直壁范围、零偏心、封板贴座，不能推断压紧力或密封。
    parameter_bindings 可按数值输入名指定登记模型和参数名，例如 stroke_mm 对应 {"model":"Lift", "parameter":"Stroke"}。
    groove_fit 可绑定两张工程图的尺寸计划。model 为图名，parameter 为 @dim:PressSeat.width:nominal
    或 @dim:overall_y:nominal，槽与柱各需同时绑定 nominal、lower、upper。另查原生复开证据。
    绑定可在建模前指定。cad_prepare_review 复算工作区计算书，并显示关联参数的本版值及差异。
    默认工况仅用于初算。selection 仅供查询候选件，双作用气缸需用 cad_screen_pneumatic_duties 逐实例核对，选型由工程师确认。"""
    return svc().calc(kind, params, parameter_bindings=parameter_bindings)


@mcp.tool(annotations=RO)
@safe
def cad_get_interface(full: bool = False) -> dict[str, Any]:
    """返回 CAD-MCP 标准接口的版本（语义化版本，稳定元素同一主版本内只加不删）、稳定性分级、单位、错误码、能力项及含义。
    full=true 另附全部工具的入参 JSON Schema、PartSpec/AssemblySpec/DrawingSpec 的 JSON Schema 与统一原语的返回模型。"""
    from ..interface import describe

    d = describe()
    if not full:
        d = {k: v for k, v in d.items() if k not in ("schemas", "envelope", "models")}
        d["tools"] = [t["name"] for t in d["tools"]]
    return {"ok": True, **d}


@mcp.tool(annotations=RO)
@safe
def cad_get_conventions(category: Literal["drawing", "sheet", "notes", "title_block", "properties", "design", "library"]
                        | None = None) -> dict[str, Any]:
    """读取从公司现有 SolidWorks/Creo 项目学到、并经人工确认的习惯：出图（未注公差、常用 Ra、配合、比例、各尺寸段图幅）、
    常用技术要求原文、标题栏固定值、设计惯例（材料、热处理、倒角圆角、编号格式）、学到的标准件/外购件。
    drawing_defaults 中的未注公差和标题栏字段在 cad_build_drawing 时自动套用（spec 写了的以 spec 为准）。"""
    return svc().get_conventions(category)


@mcp.tool(annotations=RO)
@safe
def cad_check_seated_rotation(file: str, request: SeatedRotation) -> dict[str, Any]:
    """核对毫米装配 STEP 中绕固定轴的落座转角。只读。按摘要、实体总数及各实体两角点绑定。
    shaft 与 seat 在 shoulder_mm 处名义贴合，axis 从导向段指向肩部。分查导向和肩部，
    attachments 和 shaft 同转，neighbors 和 seat 固定。对正负半角间的整个区间核查净距。
    未选实体列入 ignored。重叠量只对应实测姿态，间隙不足不一定干涉，不验轴向窜动和受力。"""
    return svc().check_seated_rotation(file, request)


def _trial_part_plan(job):
    from ..adapters.solidworks.compile import compile_model_drawing, compile_part
    from ..detailing import check_drawing, plan_part_drawing
    from ..ir import DrawingSpec, PartSpec
    from ..ir.resolve import resolve_part

    part = PartSpec.model_validate(job["part"])
    resolved = resolve_part(part)
    spec = DrawingSpec.model_validate(job["drawing"]).for_ai()
    plan = plan_part_drawing(spec, resolved)
    plan.name = spec.name or part.name+"_Review"
    if not part.part_no or not plan.name.strip():
        raise ValueError("missing trial drawing identity")
    drawing = compile_model_drawing(plan, part.name+".SLDPRT", resolved, {}, "cut")
    if [op.args for op in drawing if op.op == "save_as"] != [dict(name=plan.name, ext=".SLDDRW")]:
        raise ValueError("unexpected trial drawing target")
    return dict(status="offline_planned", executed=False, production_release=False,
                drawing_checks=check_drawing(plan), save_target=plan.name+".SLDDRW",
                part=[op.to_dict() for op in compile_part(part, resolved)],
                drawing=[op.to_dict() for op in drawing])


@mcp.tool(annotations=WR)
@safe
def cad_compare_pin_stages(file: str, sha256: HandoffDigest) -> dict[str, Any]:
    """用 StageStudy JSON 和摘要比较多组送销纠偏方案。每种偏心和行程重算夹持与孔口，带载校核双轴、弹簧和节拍。结果仅供筛查。"""
    from .pin_stage import compare

    return compare(svc(), file, sha256)


@mcp.tool(annotations=RO)
@safe
def cad_read_pin_stage(file: str, sha256: HandoffDigest, option: str) -> dict[str, Any]:
    """按比较报告和候选名读取轴向负载、弹簧与行程证据。保留整机待核项。"""
    from .pin_stage import detail

    return detail(svc(), file, sha256, option)


@mcp.tool(annotations=RO)
@safe
def cad_plan_round_sleeve(file: str, sha256: HandoffDigest,
                          section: Literal["summary", "evidence", "steps"] = "summary") -> dict[str, Any]:
    """直套筒或平垫片 SleeveRequest。整件核形、配合反算和毛坯比较。默认只回摘要，按需取证据或试建步骤。"""
    from .sleeve_design import review

    return review(svc(), file, sha256, section)


@mcp.tool(annotations=WR)
@safe
def cad_build_round_sleeve(file: str, sha256: HandoffDigest, plan_sha256: HandoffDigest,
                           change_id: str, pid: int | None = None, dry_run: bool = True,
                           rehearse: bool = False) -> dict[str, Any]:
    """从原输入重算直套筒试件和轴剖图。默认预检，实建需同一 SW 2024 PID，复核失败回滚。仅供评审。"""
    from .sleeve_design import build

    return build(svc(), file, sha256, plan_sha256, change_id, pid, dry_run, rehearse)


@mcp.tool(annotations=WR)
@safe
def cad_plan_machine_work(file: str, sha256: HandoffDigest) -> dict[str, Any]:
    """读取 MachineWork 快照和目录，核对源文件，按模型构型去重并分批。可附历史审计和上轮报告。只返回摘要和引用，不操作 CAD。
    可传 standard_bom，含采购值快照 file、sha256、book、sheet 和 header_row。按完整型号比对启用数量，不能据此批准采购或免图。"""
    from .machine_work import create

    return create(svc(), file, sha256)


@mcp.tool(annotations=RO)
@safe
def cad_read_machine_work(file: str, sha256: HandoffDigest, job: str | None = None, issue: str | None = None,
                          offset: int = 0, section: Literal["jobs", "versions", "changes", "delta", "urgent", "standard_parts"] = "jobs") -> dict[str, Any]:
    """按问题筛选任务、读取单项、复刻版本或整机变更。delta 查需重核项，urgent 查未决高优先级问题组，standard_parts 查外购标准件候选与数量差异。每页最多十项。"""
    from .machine_work import detail

    return detail(svc(), file, sha256, job, issue, offset, section)


@mcp.tool(annotations=WR)
@safe
def cad_plan_clevis_design(file: str, sha256: HandoffDigest) -> dict[str, Any]:
    """按 ClevisDesign JSON 和摘要改型双耳座，复核拉杆、穿销与 SW 离线计划。finger_search.transport 可按销重心和作用点偏差反算夹力范围。pin_drive 核直装夹指的带载行程、销心偏移与力控选型。pin_entry 复核夹持和交接时三孔共同通道。pin_lead 筛选双槽销导入锥并复算送销。pin_lead.stop 核对定深纠偏、四向限位和夹指扫掠，可按需读 pin_trial 试件步骤。返回阻断项及报告引用。"""
    from .clevis_design import plan

    return plan(svc(), file, sha256)


@mcp.tool(annotations=RO)
@safe
def cad_read_clevis_review(file: str, sha256: HandoffDigest,
                           section: Literal["walls", "fit", "pin_access", "motion", "drawing", "change", "tooling", "retention", "finger", "pin_drive", "pin_entry", "pin_lead", "pin_transition", "pin_trial"]) -> dict[str, Any]:
    """凭 cad_plan_clevis_design 返回的路径和摘要读取单项证据，不重新计算或调用 CAD。"""
    from .clevis_design import detail

    return detail(svc(), file, sha256, section)


@mcp.tool(annotations=WR)
@safe
def cad_build_clevis_trial(file: str, sha256: HandoffDigest, plan_sha256: HandoffDigest,
                           change_id: str, pid: int, rehearse: bool = True) -> dict[str, Any]:
    """用原 ClevisDesign 请求和计划摘要，在已连接的单实例 SW 2024 试建双耳座及评审图。
    默认实建后回退。复开检查全实体、图纸和 PDF，不能放行生产或装机。"""
    from .clevis_trial import build

    return build(svc(), file, sha256, plan_sha256, change_id, pid, rehearse)


@mcp.tool(annotations=WR)
@safe
def cad_build_jaw_finger_trial(file: str, sha256: HandoffDigest, finger_plan_sha256: HandoffDigest,
                               change_id: str, pid: int, rehearse: bool = True) -> dict[str, Any]:
    """按原 ClevisDesign 与夹指计划摘要，在空闲单实例 SW 2024 试建一件阶梯夹指及图纸。
    默认实建后回退。重新比较候选、复开检查实体和图纸，禁止装机或生产放行。"""
    from .finger_trial import build

    return build(svc(), file, sha256, finger_plan_sha256, change_id, pid, rehearse)


@mcp.tool(annotations=WR)
@safe
def cad_build_lead_pin_trial(file: str, sha256: HandoffDigest, pin_plan_sha256: HandoffDigest,
                             change_id: str, pid: int, rehearse: bool = True) -> dict[str, Any]:
    """用通过定深纠偏筛查的原始请求与计划摘要，在已连接的单实例 SW 2024 试建一件双槽导入销和 A3 图。
    核实复开实体、保存引用与 PDF。默认试演后回退，未验证整机及原生尺寸关联。"""
    from .lead_pin_trial import build

    return build(svc(), file, sha256, pin_plan_sha256, change_id, pid, rehearse)


@mcp.tool(annotations=WR)
@safe
def cad_plan_pitch_design(file: str, sha256: HandoffDigest) -> dict[str, Any]:
    """用本地 PitchDesign JSON 与摘要按目标角、固定座孔排反算外牙段延长量和安装通道。
    输入见 slot-adjustment#俯仰调节链反算。新增独立评审目录，保留否决证据、通过初筛的拉杆 STEP
    及固定座接口试片计划。仅试算，未调用 CAD，不允许采购、加工或运行。"""
    from .pitch_design import plan

    return plan(svc(), file, sha256)


@mcp.tool(annotations=WR)
@safe
def cad_build_link_gauge(file: str, sha256: HandoffDigest, plan_sha256: HandoffDigest,
                         change_id: str, pid: int, rehearse: bool = True) -> dict[str, Any]:
    """仅在已连接的单实例 SW 2024 当前变更内按 cad_plan_pitch_design 摘要复算并试建接口试片与图。
    默认实际试建后回退。仅矩形检验试片，未建完整固定座或整机。"""
    from .pitch_design import build

    return build(svc(), file, sha256, plan_sha256, change_id, pid, rehearse)


@mcp.tool(annotations=RO)
@safe
def cad_check_pitch_link(file: str, sha256: HandoffDigest, detail: bool = False) -> dict[str, Any]:
    """按本地 PitchLink JSON 和摘要复核俯仰拉杆销距、死点、候选旋合量及离散碰撞。
    文件引用零位 Trunnion。输入见 slot-adjustment#双销拉杆联动。分开报告登记位置和孔列对齐假设。
    detail=true 返回逐姿态实体交叠。冻结螺母周向相位，不证明连续净隙或允许运行。"""
    from .pitch_link import check

    return check(svc().policy, file, sha256, detail)


@mcp.tool(annotations=RO)
@safe
def cad_check_trunnion(file: str, sha256: HandoffDigest, detail: bool = False) -> dict[str, Any]:
    """用本地 Trunnion JSON 及摘要检查双肋圆弧槽、夹块孔列、外管限位与俯仰中途干涉。
    输入见 slot-adjustment#双肋俯仰与外管限位。默认仅回摘要，detail=true 取逐对证据。
    只读几何筛查，不授权运动或投产。"""
    from .trunnion import check

    return check(svc().policy, file, sha256, detail)


@mcp.tool(annotations=WR)
@safe
def cad_plan_drive_project(file: str, sha256: HandoffDigest) -> dict[str, Any]:
    """从本地 DriveProject JSON 及 SHA-256 校验调节杆、四种装配姿态和工具空间。
    输入结构见 cad_get_workflow 的 slot-adjustment#微调项目联算。成功时仅在工作区新增评审目录，
    保存 STEP、复核证据和两件两图 SW 计划。返回摘要与 plan_sha256。未启动 CAD，禁止投产。"""
    from .drive_project import plan

    return plan(svc(), file, sha256)


@mcp.tool(annotations=WR)
@safe
def cad_build_drive_project(file: str, sha256: HandoffDigest, plan_sha256: HandoffDigest,
                            change_id: str, pid: int, rehearse: bool = True) -> dict[str, Any]:
    """仅在已连接的 SW 2024 当前变更内复算并执行微调项目试件。锁定单一进程。
    用 cad_plan_drive_project 取得计划摘要。默认实际试建并回退，明确 rehearse=false 才保留。
    只建评审零件和图，不发布，不创建整机。"""
    from .drive_project import build

    return build(svc(), file, sha256, plan_sha256, change_id, pid, rehearse)


@mcp.tool(annotations=RO)
@safe
def cad_check_face_drive(request: FaceDrive, solidworks_plan: bool = False,
                         detail: bool = False) -> dict[str, Any]:
    """按装配 STEP 中登记的杆和锁母核对一字槽装卸。比较整片、避空试片和侧向开口工具。
    默认摘要，detail=true、请求 STEP 或 SW 计划时返回详细结果。仅试算空间，不授权施力或投产。"""
    from ..errors import CAPABILITY_UNSUPPORTED
    from ..learn.face_drive import review_face_drive
    from .thread_review import _source

    def load(ref):
        return _source(svc().policy, ref.file, (".step", ".stp"), ref.sha256)

    try:
        result = review_face_drive(request, load)
        if not (detail or request.include_step or solidworks_plan):
            from .drive_summary import face_summary
            return dict(ok=True, **face_summary(result))
        if solidworks_plan and result.get("job"):
            result["solidworks"] = _trial_part_plan(result["job"])
        return dict(ok=True, **result)
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline geometry support") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_register_drive(request: RegisterDrive, solidworks_plan: bool = False,
                             detail: bool = True) -> dict[str, Any]:
    """复核调整螺杆、滑台和锁母的名义交体区域，计入轴向窜动后反算选配垫片。
    试件按登记模型间隙筛选。不同版本按各自肩距复算，不能据此证明螺纹旋合或连续运动。
    detail=false 可仅取摘要。请求 STEP 或 solidworks_plan 时保留详情，SW 仅离线编译。"""
    from ..errors import CAPABILITY_UNSUPPORTED
    from ..learn.register_drive import check_register_drive
    from .thread_review import _source

    def load(ref):
        return _source(svc().policy, ref.file, (".step", ".stp"), ref.sha256)

    try:
        result = check_register_drive(request, load)
        if not (detail or request.include_step or solidworks_plan):
            from .drive_summary import register_summary
            return dict(ok=True, **register_summary(result))
        if solidworks_plan and result.get("job"):
            result["solidworks"] = _trial_part_plan(result["job"])
        return dict(ok=True, **result)
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline geometry support") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_fit_slide_register(request: SlideRegister) -> dict[str, Any]:
    """反算带台肩微调座沿 +Y 的装配偏移、浮动块销端直径和目标转角内的回差上界。
    仅限 Z 轴回转、X 向滑台、Y 向浮动。初筛通过可附销端试件和三姿态局部 STEP。
    不确认实际螺纹、整机行程或强度，不允许据此改原件。"""
    from ..errors import CAPABILITY_UNSUPPORTED
    from ..learn.slide_register import fit_slide_register
    from .thread_review import _source

    def load(ref):
        return _source(svc().policy, ref.file, (".step", ".stp"), ref.sha256)

    try:
        return dict(ok=True, **fit_slide_register(request, load))
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline geometry support") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_pivot_removal(request: PivotRemoval) -> dict[str, Any]:
    """固定配板，检查主板与下层整体下撤、侧移后各沉孔螺钉能否沿轴抽出。核对初始与抽出态 STEP。
    仅适用于允许移开后检修的任务。攻牙重叠、实际解锁、吊装及未登记障碍仍待复核。"""
    from ..errors import CAPABILITY_UNSUPPORTED
    from ..learn.pivot_removal import plan_pivot_removal
    from .thread_review import _source

    def load(ref):
        return _source(svc().policy, ref.file, (".step", ".stp"), ref.sha256)

    try:
        return dict(ok=True, **plan_pivot_removal(request, load))
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline geometry support") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_revise_pivot_access(request: AccessRevision, solidworks_plan: bool = False) -> dict[str, Any]:
    """原位工具被配板挡住时，检查既有螺纹保护区和余壁，另制同轴检修孔试件并复核装配。
    区分驱动端与螺钉头通过。只核指定姿态的直线通道，未验证拆卸、强度和实机安全。
    solidworks_plan 返回 SW 2024 导入副本及切除的离线回放结果，不连接 CAD 或修改源文件。"""
    import base64

    from ..errors import CAPABILITY_UNSUPPORTED
    from ..learn.access_revision import design_access_revision
    from .thread_review import _source

    def load(ref):
        return _source(svc().policy, ref.file, (".step", ".stp"), ref.sha256)

    try:
        result = design_access_revision(request, load)
        if solidworks_plan and result.get("plate"):
            from ..adapters.solidworks.access_review import compile_access_review

            revised = result["plate"]
            result["solidworks"] = compile_access_review(
                load(request.joint.installation.plate.part), base64.b64decode(revised["step_base64"], validate=True),
                source_sha256=result["source_sha256"], expected_sha256=revised["sha256"],
                centers_mm=[s["local_mm"] for s in result["sites"].values()],
                diameter_mm=result["change"]["diameter_mm"], part_no=request.part_no,
                title=request.title, material=request.material, revision=request.revision)
        return dict(ok=True, **result)
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline geometry support") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_design_pivot_joint(request: PivotJoint, solidworks_plan: bool = False) -> dict[str, Any]:
    """从 Z 向主板通孔、上配板止口和精度预算反求定心件外径和下沉孔深度。单列历史螺纹矛盾。
    只试算粗牙全螺纹螺钉，返回定位件与中心接口量规 STEP。未核强度、实际螺纹或整机运动。
    installation 用真实配板和固定邻件比较预装侧送、上方直降与从下方穿销和紧固的通道。
    solidworks_plan 离线回放 SW 2024 零件指令并比对实体，另附待审图纸计划，不连接 CAD。"""
    from ..errors import CAPABILITY_UNSUPPORTED
    from ..learn.pivot_joint import design_pivot_joint
    from .thread_review import _source

    def load(ref):
        return _source(svc().policy, ref.file, (".step", ".stp"), ref.sha256)

    try:
        report, pin = design_pivot_joint(request, load)
        if solidworks_plan and pin is not None:
            from ..adapters.solidworks.pivot_review import compile_pivot_review, pivot_spec, replay_pivot
            from ..learn.step_change import _difference

            d = report["trial"]["dimensions_mm"]
            pm = request.diameter_pm_mm
            spec = pivot_spec(part_no=request.part_no, title="空心定心销", material=request.material,
                              diameter_mm=d["diameter"], length_mm=d["length"], bore_mm=d["bore"],
                              counterbore_mm=d["counterbore"], depth_mm=d["depth"], chamfer_mm=d["chamfer"],
                              diameter_deviations_mm=[-pm, pm])
            tolerances = dict(length=request.length_pm_mm, depth=request.head_depth_pm_mm,
                              holes=request.screw.holes_pm_mm)
            plan = compile_pivot_review(spec, source_sha256=request.source.sha256, revision=request.revision,
                                        drawing_pm_mm=tolerances)
            difference = _difference(pin, replay_pivot(plan))
            if not difference["same_solid"]:
                raise ValueError("pivot replay differs from the independent trial")
            report.update(solidworks=plan, replay_difference=difference, spec=spec.model_dump(mode="json"))
        return dict(ok=True, **report)
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline geometry support") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_design_arc_mate(request: ArcMate, solidworks_plan: bool = False) -> dict[str, Any]:
    """从同一顶面 Z 向贯通弧槽反算随转的上接板与螺纹孔。比较全螺纹试件、下侧垫圈接触与轴向工具通道。
    只核对登记的固定实体。返回待审规格和量规 STEP，未验证实际装配关系、强度、夹紧力或运行安全。
    reference_pattern 独立比较已有孔列与全程配合。handling 核实顶面工具接触区域、随板侧送和原路退出。
    solidworks_plan 另按 SW 2024 指令离线回放试件并比对实体，不能启动或写入 CAD。"""
    from ..errors import CAPABILITY_UNSUPPORTED
    from ..learn.arc_mate import design_arc_mate
    from .thread_review import _source

    def load(ref):
        return _source(svc().policy, ref.file, (".step", ".stp"), ref.sha256)

    try:
        result = dict(ok=True, **design_arc_mate(request, load))
        if solidworks_plan and result.get("trial"):
            from ..adapters.solidworks.arc_mate_review import compile_review

            result["solidworks"] = compile_review(request, result).manifest
        return result
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline geometry support") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_inspect_arc_slots(file: str, expected_sha256: HandoffDigest, axis: Literal["X", "Y", "Z"] = "Z",
                          adjustment: ArcAdjustment | None = None) -> dict[str, Any]:
    """从单实体 STEP 识别轴向贯通、等宽、圆头的圆弧槽，忽略独立附属壳并报告数量。
    按正轴右手平面 X→YZ、Y→ZX、Z→XY 计角。可给同一刚性杆组相对固定槽板的零位和单边误差，
    反算覆盖零位的共同转角。只核对所列杆的平面运动，不推断驱动方向、头部、夹紧与真实行程。"""
    from ..errors import CAPABILITY_UNSUPPORTED
    from ..learn.arc_slot import inspect_arc_slots
    from .thread_review import _source

    data = _source(svc().policy, file, (".step", ".stp"), expected_sha256)
    try:
        report = inspect_arc_slots(data, axis)
        if adjustment:
            report["adjustment"] = screen_adjustment(adjustment, report["slots"])
        return dict(ok=True, sha256=expected_sha256, **report)
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "requires offline geometry support") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_compare_step_slots(before: str, after: str, before_sha256: str, after_sha256: str,
                           frame_basis: str, before_pdf: str | None = None,
                           before_pdf_sha256: str | None = None, mount: SlotMount | None = None,
                           shift_trial: SlotShiftRequest | None = None) -> dict[str, Any]:
    """比对同一坐标系中两份单实体 STEP 的贯穿长圆槽。提供绝对路径、SHA-256 和共同基准依据。
    按成对开口与完整直壁识别。新增和移除槽分别在原实体上回填后，双向检查剩余差异。单位 mm。
    可附 before_pdf 和 before_pdf_sha256，按单页中文采购图独立行的数量、宽度及全长提取候选，须另核引线及图号。
    mount 可按配套件两端圆边、存档位姿及试算杆径筛查两版槽位与共同调节行程，不证明存在实装螺钉。
    调节时仍穿过板上直通圆孔的杆应将 rims[].plate_opening 设为 round，默认 slot。width_loss_mm 同时覆盖孔径与槽宽损失。
    mount.limits 可按给定尺寸和位置偏差上限检查杆相对板的所需行程，分别报告圆边、槽宽与行程不足。
    limits.web_trial 可按步距对称试切并复核槽口到同面轮廓的距离，不能替代全厚度及强度校核。
    shift_trial 可核验配套件 STEP 和原 DrawingJob，重建单折弯件移槽试样并离线预检。无对照件时 after 重用 before。
    批量初筛用 shift_trial.summary_only，仅返回比较摘要、试算结果和预检问题，省略规格、队列及 STEP。
    不自动对齐或放行，不判断哪一版正确。"""
    return svc().compare_step_slots(before, after, before_sha256, after_sha256, frame_basis,
                                    before_pdf, before_pdf_sha256, mount, shift_trial)


@mcp.tool(annotations=RO)
@safe
def cad_compare_step_plate_pdf(file: str, pdf: str, material: str, expected_sha256: str,
                               expected_pdf_sha256: str | None = None,
                               material_density_kg_m3: float | None = None,
                               additional_pairs: list[dict[str, str]] | None = None) -> dict[str, Any]:
    """比对同目录同图号的毫米 STEP 台阶孔板与单页中文工程图 PDF。file、pdf 为绝对路径，material 为原试算牌号，
    expected_sha256 为 STEP 哈希。仅提取可识别的标题栏及孔标注文字候选，保留原值和差异。须目视复核引线、深度和版次。
    additional_pairs 可传同图号副本，每项含 file、pdf 绝对路径和 expected_pdf_sha256，须与主 STEP 哈希一致。
    hold 表示有冲突或待核项。不得凭文字自动改孔、指定材料或放行。"""
    return svc().compare_step_plate_pdf(file, pdf, material, expected_sha256, expected_pdf_sha256,
                                        material_density_kg_m3, additional_pairs)


@mcp.tool(annotations=RO)
@safe
def cad_check_step_plate(file: str, name: str, expected_sha256: str,
                         pdf: str | None = None, additional_pairs: list[dict[str, str]] | None = None) -> dict[str, Any]:
    """按原始 STEP 复核当前变更中已保存并关闭的单构型 SolidWorks 零件。file 为原件绝对路径，name 为登记零件名，
    expected_sha256 为建模前记录的 STEP 哈希。只读重开并检查体积、两端外轮廓、逐孔孔壁和沉孔底面。
    多份原图须用 additional_pairs 重传登记副本，每项含 file、pdf 和 expected_pdf_sha256。
    已绑定 PDF 的复核件须提供原 pdf 路径。显式止口预算自动重算，并核对登记规格与原生文件保存的输入、来源和风险提示。原图差异或几何不符返回 hold。review_only 仅供几何复核，装配方向、螺纹和材料仍需核实。"""
    return svc().check_step_plate(file, name, expected_sha256, pdf, additional_pairs)


@mcp.tool(annotations=RO)
@safe
def cad_review_material_batch(batch: MaterialBatch) -> dict[str, Any]:
    """只读检查同名材料在各材料库和库内的反算密度差异。samples 每项传 code 和原生物性 reading。
    区分样本间冲突、相对项目库差异和缺少同名牌号。即使全部样本一致也要核实库值。
    按 SHA-256 与构型去重。排除质量覆盖、多实体及不一致回读，不推定材料或自动改库。"""
    return review_material_batch(batch)


@mcp.tool(annotations=RO)
@safe
def cad_review_part_mass(file: str, pdf: str, snapshot: str, step_sha256: str, pdf_sha256: str,
                         snapshot_sha256: str, spec: PartSpec) -> dict[str, Any]:
    """只读核对单实体毫米 STEP、同名 A4 采购 PDF、历史物性 JSON 与试算件。须提供绝对路径及各自 SHA-256。
    快照含 code、material、volume(mm³)，可含 mass_kg 和 density(kg/m³)。分解质量偏差，检查图面舍入，
    不由质量推定牌号，不改材料库。需要 OCP。"""
    from .thread_review import review_plate_sources

    return review_plate_sources(svc().policy, file, pdf, snapshot, step_sha256, pdf_sha256, snapshot_sha256,
                                spec, mass_only=True)


@mcp.tool(annotations=RO)
@safe
def cad_review_counterbore_faces(file: str, pdf: str, step_sha256: str, pdf_sha256: str) -> dict[str, Any]:
    """只读复核同名毫米 STEP 和单页 A4 采购 PDF 的反面沉孔。传绝对路径及两份 SHA-256。
    单实体，3 至 128 处沿 Z 贯穿的台阶孔，模型 X 向右。分别从正负 Z 投影，比对孔位、引线和入口方向。
    结果只对应引线落点，不验证整组数量、视向或实际加工面。基准方向需独立确认。禁止据此放行。"""
    from .thread_review import review_seat_faces

    return review_seat_faces(svc().policy, file, pdf, step_sha256, pdf_sha256)


@mcp.tool(annotations=RO)
@safe
def cad_review_blind_plate(file: str, pdf: str, snapshot: str, step_sha256: str, pdf_sha256: str,
                           snapshot_sha256: str, spec: PartSpec) -> dict[str, Any]:
    """只读比对板件盲孔规格、单实体 STEP、同名 A4 采购 PDF 与 SW 孔向导历史 JSON 快照。
    三个文件均需绝对路径与 SHA-256。快照含 code、features，孔向导长度按米读取。枚举正交旋转和位移，
    核对入口、轴向、直径、直段及钻尖。标注数量和孔向导数值仅供复核，不确认攻牙、公差或实际孔位归属。"""
    from .thread_review import review_blind

    return review_blind(svc().policy, file, pdf, snapshot, step_sha256, pdf_sha256, snapshot_sha256, spec)


@mcp.tool(annotations=RO)
@safe
def cad_review_member_threads(file: str, pdf: str, request: MemberThreadRequest) -> dict[str, Any]:
    """只读核对机架 STEP 与单页矢量 PDF 的贯穿螺纹和可选定深孔组。传允许读取的绝对路径和两个文件的 SHA-256。
    definition 为 STEP 末级定义号，part_no 为图号，side 为局部外侧面如 +y。scale 为纸面与实物比例。
    landmark_mm 是独立配准孔组直径，pilot_mm 是贯穿螺纹底孔直径。可选 depth_tail_mm 核对配准孔组标注末段。
    ok 仅表示复核完成。empty_tail_sites 列出环带末段无材料的位置。未验证有效牙长、实物质量或生产放行条件。"""
    from .thread_review import review_member_sources

    return review_member_sources(svc().policy, file, pdf, request)


@mcp.tool(annotations=RO)
@safe
def cad_review_step_threads(file: str, pdf: str, request: TapLocations) -> dict[str, Any]:
    """只读核对 STEP 定深螺纹孔组，提供 STEP 与 PDF 的绝对路径和已转录的孔位、标注及哈希。
    每次对应一个 PDF 和一个实体。仅核对文件哈希，不自动核对标注、版本及坐标。单位 mm。
    drawing_reviews[].change_review 分开报告开口、盲孔及工艺约束。试算值须复核，不改模型。"""
    from .thread_review import review_threads

    return review_threads(svc().policy, file, pdf, request)


@mcp.tool(annotations=RO)
@safe
def cad_check_step_scene(manifest: str, expected_sha256: str, full: bool = False,
                         trial_part: PartSpec | None = None, trial_tap: str | None = None) -> dict[str, Any]:
    """只读复核多件 STEP 实体、安装孔壁、螺纹包络和直线装入范围。传允许读取的绝对 JSON 清单路径和文件 SHA-256。
    kind=through_seat 对全厚攻丝通孔传 parts、joint（同 cad_plan_counterbore_joint 的 request）、
    driver_diameter_mm 和 driver_reach_mm。核对两端孔口、连续孔壁及沉孔台肩，再检查静态头部、头顶向外直工具和最坏突出段。
    可传 protected 包围盒。仅作初筛，突出段无碰撞也不豁免出口退让。螺纹、强度、装配路径、成本及制造难度另核。
    kind=revision_zone 对比 parts 中 id 为 before、after 的两件 STEP。传 basis 和至少一类检查。
    protected 列表每区含 name、装配坐标 low_mm、high_mm 和各面外扩量 expansion_mm。按增减料分体包围盒间距下界初筛。
    neighbor_clearance_mm 将 parts 中其余每个实例 id 映射到非负间隙阈值。分别核对前后整件与同位邻件的交叠体积、
    最短距离及最近点。接触、交叠或未超过阈值均待审。仅核所列静态位置，不证明配合或装配动作。
    kind=driver_access 传 parts、heads 实例名、drivers、outside_mm、basis。平头试件局部原点在头顶中心，
    杆沿正 Z。每种工具传 name、radial_growth_mm 和从头顶向外的 sections（name、diameter_mm、length_mm）。
    沿负 Z 扫至场景外，clear_for_all_heads 列出全组通行方案。未核驱动啮合、扭矩或拆卸顺序。
    可选 gauges 按每个 heads 实例名提供从头顶沿正 Z 排列的实心圆柱段，同 sections 格式。核对实体后联扫至尾端退出。
    clear_for_all_heads 只指工具，joint_clear_drivers 要求工具与试件都无接触。底孔代牙的接触仍待核。
    kind=pin_access 时按 parts 和 pins 检查尾面中心为原点、沿局部正 Z 的平端圆柱。传 component、
    diameter_mm、length_mm 及顶层 outside_mm，双向扫至装配之外。可加 radial_growth_mm 检查径向放大。
    阻挡清单不证明拆卸顺序或工具可达性。
    清单 kind=stack_fit 可从同一坐标系的支脚、过渡板和跨接板孔阵列推算装配候选，按 growth_mm 比较外包围盒。只作初筛，full=true 列出位姿与逐对结果。
    stack_fit 可用 access 与一件 shim 模板，试查垫片就位、上方沉孔和下方工具直线通道，候选装配顺序待审。
    access.shim_entry 可按 drop_mm、outside_mm、support_gap_mm 复核垫片下方与四侧装入，bypass_mm 用于直接路径受阻后的折线试算。
    STEP 与清单同目录，逐件按哈希复核。可选依赖 cadquery-ocp-novtk。默认摘要中 pair_screening 记录包围盒分离数和实体求交数。full=true 列出全部零件对，大装配优先用摘要。
    可在清单 pilot_trials 中按实例指定盲孔新直段深度及余壁要求。只在副本上联合试切，以 pilot_trial_results 逐项复核。
    可用 pilot_readback 提供试验件 STEP 的 id、file、sha256、pose，与同 id 联合试切实体作双向差集检查。
    同传 trial_part 和 trial_tap 可将通过联合试切的全部配对盲孔映射到场景坐标系中的原规格，生成独立 TEST 图号草案。
    多方案用 pilot_comparison 代替 pilot_trials，按最小余量、总成本、装夹次数和安装时间比较。默认仅诊断，缺依据不选优。
    有工艺预算时可用 search 代替手填 options，按同程序孔组、编程步距和直段上限自动生成候选。抽样搜索不选优。
    access_sweeps 按安装孔位从支承面向外扫掠分段圆柱，报告指定行程内的头部、工具杆和手柄等包络与 STEP 实体的干涉。
    late_install_probe 可对后装候选从六侧试算直线装入，计入先装螺钉的假定头部和杆部包络。贴面和包围盒重叠均需复核。
    late_install_probe.spacer_fit 可核对同件双支承的高度极限、镀层总增量与装入间隙，未给依据的分项保留待核。
    recheck_after_withdrawal 保留平移后的实体，按方案名检查前置连接、途中干涉和其余孔位可达性变化。
    withdrawal_search 按方向和行程限制生成候选位移，复测实体并按接触风险、可选成本和距离给出复核顺序。
    access_relief 仅在独立实例副本上试扩未登记用途的同轴通孔，复核工具路径、螺纹及剩余壁厚。
    side_exits 复核普通通孔中螺钉退出、工具分离和侧向平移的分阶段扫掠，单独报告终点投影。
    ok 表示调用成功，status=review 时复核问题。screened 只覆盖已声明的名义几何，不授权投产。不连接 CAD。"""
    from .step_review import review

    if trial_part is None and trial_tap is None:
        return review(svc().policy, manifest, expected_sha256, full)
    if trial_part is None or not trial_tap:
        raise CadError(SPEC_INVALID, "provide both trial_part and trial_tap")
    from ..pilot_draft import draft_pilot_part

    result = review(svc().policy, manifest, expected_sha256, True)
    if result.get("ok"):
        try:
            result["pilot_draft"] = draft_pilot_part(result, trial_part, trial_tap)
            if not full:
                from .step_review import _summary
                return _summary(result)
        except (KeyError, ValueError) as exc:
            raise CadError(SPEC_INVALID, f"cannot draft pilot trial: {exc}") from exc
    return result


@mcp.tool(annotations=RO)
@safe
def cad_check_step_sections(file: str, expected_sha256: str, part: PartSpec, drawing: DrawingSpec,
                            frame_left_mm: float = 25., register_axes: bool = False,
                            rebuilt_file: str | None = None, rebuilt_sha256: str | None = None) -> dict[str, Any]:
    """离线核对毫米单实体 STEP。传允许读取的绝对路径及已登记的 SHA256。默认要求与规格同坐标。
    register_axes 启用时按外包尺寸尝试轴向旋转和平移，禁止镜像，仅唯一匹配时返回从源到零件的 3×4 矩阵。
    可同时传入规格坐标系下的重建 STEP 路径和 SHA256，按交集体积筛查候选。多解时列出组内孔心及法向
    对应关系，不能证明槽向、装配方向或工位可互换。体积比较阈值仅为数值判据。
    按每组至少一个轴剖检查普通贯穿沉孔两侧台阶轮廓，并逐孔核对 STEP 入口、沉孔、孔肩与出口。
    对上下表面有尖底的简单盲孔与盲槽，按组检查纵剖轮廓，逐个采样直壁、尖底和槽脊附近。
    对剖到的上下型腔复核余厚测线两端及中间实体连续性。sample_match 只适用于所列测线和孔组，
    不代表全局最薄处、完整几何、原生剖视、PDF 或生产放行。"""
    return svc().check_step_sections(file, expected_sha256, part, drawing, frame_left_mm, register_axes=register_axes,
                                     rebuilt_file=rebuilt_file, rebuilt_sha256=rebuilt_sha256)


@mcp.tool(annotations=RO)
@safe
def cad_extract_step_counterbores(file: str, expected_sha256: str | None = None) -> dict[str, Any]:
    """离线提取毫米单实体 STEP 的多方向台阶孔。只读，传允许读取的绝对路径和可选原件哈希。
    sites 为源坐标。features 保留 XY，将 Z 减去 source_z_offset_mm，按入口面生成孔组。
    仅对轴向、平面双端完整且出口在所测外界的孔给出通孔候选。完整内锥面与顶点吻合时生成盲孔候选，depth 仅为直壁总深。连续共壁且锥底完整的盲孔按 chains 合并，intermediate 深度从入口起算。局部出口和共用底孔须复核。
    nearest_lower_bound 比较已测孔段及钻尖的外包圆柱。外形和其余加工未恢复，须先核对基体，禁止直接投产。"""
    return svc().extract_step_counterbores(file, expected_sha256)


@mcp.tool(annotations=RO)
@safe
def cad_draft_step_plate(file: str, name: str, material: str,
                         expected_sha256: str | None = None, pdf: str | None = None,
                         expected_pdf_sha256: str | None = None, material_density_kg_m3: float | None = None,
                         additional_pairs: list[dict[str, str]] | None = None,
                         register_budget: RegisterBudget | None = None,
                         reference_layout: PartSpec | None = None, thread_trial: bool = False,
                         edge_trial_allowance_mm: float | None = None) -> dict[str, Any]:
    """从允许读取的 STEP 绝对路径生成待审零件和工程图规格，不启动 CAD。支持毫米单实体、沿 X、Y 或 Z 加工的台阶孔板，包括带同轴止口、贯穿中心孔、五处环形倒角和盘体沉孔的法兰、三处外倒角且沉孔从止口端贯穿全高的实心止口盘、带纵向倒角及局部侧孔的 T 形支臂板、带全宽端部降台和侧向通孔的凸多边形板、窄臂端部带矩形凸台且孔贯穿基板的异形板、正面和一个侧向带台阶通孔的直边板、部分圆角或倒角板，以及单个同轴台阶孔、外圆直段可带端部 45° 倒角的圆盘。bolt_circles 提供止口法兰等分孔组的实测坐标、分布圆、首孔方向和拟合误差。source_from_part_mm 将复核件坐标转回源实体坐标。
    name 为独立复核件名，material 仅供试算。可传 expected_sha256 核对归档哈希。sw_drawing_check 离线编译 SW 零件和工程图指令，检查孔组引线、直径尺寸或孔表。compiled 未验证实机及 PDF。先审查 registration、findings 和材料依据，
    再分别把 part、drawing 传给 cad_build_part、cad_build_drawing。可传同目录 pdf 和 expected_pdf_sha256 将差异绑定到复核件。
    additional_pairs 可传同图号同 STEP 的原图副本，每项含 file、pdf 绝对路径及 expected_pdf_sha256。不同 PDF 保留待核。止口偏差及螺纹孔组仅作候选。register_budget 可传止口直径极限、轴偏移、端缘倒角、各孔组包络直径和孔位径向误差及项目净距要求。未给齐时列出缺项，禁止将参考净距视为公差下界。分行 THRU/DP 沉孔须核对字符位置，图号分离匹配、空白表面处理栏或尺寸冲突均保留待核。
    reference_layout 为独立板件规格，按四个面内转角逐孔比对轮廓、孔位、底孔及沉孔方向和尺寸。
    thread_trial=True 需提供 STEP 与 PDF 两份哈希。对单组贯穿 6H 孔注另建参数化待审副本，保留原草稿。
    可随攻牙试算指定 edge_trial_allowance_mm 额外边距，0 仅用项目预筛值，在孔位不变时比较外形扩展方案。未验证装配与强度。
    未提供参考规格时也可按 STEP 通孔配准 PDF，逐孔检查沉孔外圆及螺纹候选。
    STEP 螺纹仅核底孔。支持的 A4 采购图另核图号、螺纹公称直径、底孔和数量，并尝试按矢量符号和引线定位螺纹孔与沉孔冲突。符号不能证明逐孔攻牙。
    Q235A 等归档材料须显式提供试算密度 material_density_kg_m3。结果禁止直接投产。"""
    return svc().draft_step_plate(file, name, material, expected_sha256, pdf=pdf,
                                  expected_pdf_sha256=expected_pdf_sha256, material_density_kg_m3=material_density_kg_m3,
                                  additional_pairs=additional_pairs, register_budget=register_budget,
                                  reference_layout=reference_layout, thread_trial=thread_trial,
                                  edge_trial_allowance_mm=edge_trial_allowance_mm)


@mcp.tool(annotations=RO)
@safe
def cad_inspect_sw_part_links(files: list[str], assemblies: list[str] | None = None) -> dict[str, Any]:
    """使用空闲 SolidWorks 查询零件文件保存的直接依赖，不打开文档或搜索引用。files 填允许读取的 SLDPRT 绝对路径。
    assemblies 可指定同目录 SLDASM 绝对路径核对保存的反向路径，不能据此确认构型。
    按零件完整路径独立列出学习库历史启用实例 recorded_occurrences，区分保存引用和装配使用。possible_context_cycle 需复核上下文，不自动重绑。未发现直接依赖仍需核实独立性。"""
    return svc().inspect_sw_part_links(files, assemblies)


@mcp.tool(annotations=RO)
@safe
def cad_compare_part_family(files: list[str]) -> dict[str, Any]:
    """比较至少两份已学习的 SolidWorks 零件。files 取 cad_find_similar 返回的完整路径，仅查已配置的语料库。
    按特征树名称、类型计数和尺寸归属分组。differences.values_by_member 与 members 顺序一致，同特征内不推断尺寸对应关系。
    owner_evidence 等于 dimension_record_only 表示未在特征名清单中找到对应的尺寸归属名称。
    occurrences 为装配记录中的未压缩路径引用。version_match 区分同内容、不同内容和仅路径匹配。缺少特征尺寸的已核哈希零件在 rejected 保留来源和引用。仅供选取复核样本，不能据此确定配合或自动换件。"""
    from ..learn.part_family import compare_family

    try:
        return compare_family(svc()._learned().corpus, files)
    except (ValueError, OSError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_read_pdf_deviations(file: str, expected_sha256: str, page: int = 1) -> dict[str, Any]:
    """按 SHA256 核查单页 PDF 中分上下两行的数值偏差，支持横排及直角旋转的独立文字对象。仅作复核。"""
    from ..learn.pdf_deviations import inspect_pdf_deviations

    try:
        path = Path(file)
        if not path.is_absolute() or path.suffix.lower() != ".pdf":
            raise ValueError("expected an absolute PDF path")
        path = path.resolve()
        svc().policy.check_read(path)
        if not path.is_file() or path.suffix.lower() != ".pdf":
            raise ValueError("expected a PDF file")
        return dict(ok=True, **inspect_pdf_deviations(path, expected_sha256, page))
    except (OSError, ValueError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_read_pdf_bom(file: str, expected_sha256: str, page: int = 1,
                     assembly: str | None = None, trace_subassemblies: bool = False,
                     native_drawing: str | None = None, step: str | None = None,
                     expected_step_sha256: str | None = None, step_configuration: str | None = None) -> dict[str, Any]:
    """按哈希只读核对单页 PDF 中有边框、表头在下的五列 SW 文件名称明细表。页码从 1 开始。
    assembly 可填当前学习清单中的 SW 装配绝对路径，按组件文件名比对历史实例，未核实配置或装配绑定。
    trace_subassemblies 按清单中的完整路径逐实例展开，记录父级压缩状态、配置及版本疑点。数量仅供复查。
    另可同时传 native_drawing 学习记录路径、step 文件绝对路径和 expected_step_sha256，按原生表、组件及 STEP 对照。
    此模式由原生图确定装配，PDF 与原生图须同名。step_configuration 指定允许匹配的下划线后配置名。
    分行保留文件名、材料、数量和备注。文件名前缀仅为图号线索，重复号不合并。不能确认整表完整或投产。"""
    from ..learn.pdf_bom import compare_occurrences, inspect_pdf_bom

    try:
        path = Path(file)
        if not path.is_absolute() or path.suffix.lower() != ".pdf":
            raise ValueError("expected an absolute PDF path")
        path = path.resolve()
        svc().policy.check_read(path)
        if not path.is_file() or path.suffix.lower() != ".pdf":
            raise ValueError("expected a PDF file")
        report = inspect_pdf_bom(path, expected_sha256, page)
        if any(v is not None for v in (native_drawing, step, expected_step_sha256, step_configuration)):
            from ..learn.bom_sources import reconcile

            if assembly is not None or trace_subassemblies or not (native_drawing and step and expected_step_sha256):
                raise ValueError("supply native_drawing, step and expected_step_sha256 without assembly options")
            if Path(native_drawing).stem.casefold() != path.stem.casefold():
                raise ValueError("expected the PDF and recorded drawing to have the same stem")
            source = Path(step)
            if not source.is_absolute() or source.suffix.lower() not in {".step", ".stp"}:
                raise ValueError("expected an absolute STEP path")
            source = source.resolve()
            svc().policy.check_read(source)
            if not source.is_file() or source.suffix.lower() not in {".step", ".stp"}:
                raise ValueError("expected a STEP file")
            report["comparison"] = reconcile(report, svc()._learned().corpus / "records.jsonl",
                                             native_drawing, source, expected_step_sha256, step_configuration)
        elif assembly is not None:
            compare_occurrences(report, svc()._learned().corpus, assembly, trace_subassemblies=trace_subassemblies)
        elif trace_subassemblies:
            raise ValueError("assembly is required for trace_subassemblies")
        return dict(ok=True, **report)
    except (OSError, ValueError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_review_model_numbers(numbers: list[str], check_names: bool = False, limit: int = 5) -> dict[str, Any]:
    """按 1 至 128 个图号查本地 SolidWorks 和 Creo 零件、装配属性差异。每号最多显示 20 个路径。
    仅在文件名以图号加空格或独立图号命名时开启 check_names。文件名线索不参与声明图号的属性比较。
    差异可能来自项目或版次。禁止自动改号、归并物料或放行。"""
    from ..learn.model_numbers import review_numbers

    try:
        return dict(ok=True, **review_numbers(svc()._learned().corpus, numbers, check_names, limit))
    except (ValueError, OSError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_trace_creo_drawing(drawing: str, limit: int = 5) -> dict[str, Any]:
    """按文件名查本地 Creo 工程图保存的模型引用和同目录候选属性。可带迭代号，最多返回 10 张。
    跨目录同名只计数，多迭代不代选。未验证实际绑定、配置或几何，不能用于生产放行。"""
    from ..learn.creo_trace import trace_drawing

    try:
        return dict(ok=True, **trace_drawing(svc()._learned().corpus / "creo-metadata.jsonl", drawing, limit))
    except (OSError, ValueError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_find_creo_screws(sizes: list[str], limit: int = 10) -> dict[str, Any]:
    """一次按 1 至 48 个规格检索 Creo 已保存料号与头型。只查已配置的本地清单，不打开 CAD。
    limit 限制每种规格的内容数及每份内容的路径数。缺省 10，最多 50。未核实长度基准、几何或采购分配。"""
    from ..learn.creo_screws import lookup_screws

    corpus = svc()._learned().corpus / "creo-metadata.jsonl"
    try:
        results = lookup_screws(corpus, sizes, limit=limit)
    except (OSError, ValueError) as exc:
        raise CadError(SPEC_INVALID, str(exc), hint="核对规格并用 cadmcp learn creo-metadata 更新本地清单") from exc
    return dict(ok=True, results=results, production_release=False)


@mcp.tool(annotations=RO)
@safe
def cad_find_similar(kind: Literal["part", "assembly", "drawing"] | None = None, bbox_mm: list[float] | None = None,
                     material: str | None = None, text: str = "", limit: int = 10, *,
                     drawing_code: str | None = None, revision: str | None = None,
                     source_dir: str | None = None) -> dict[str, Any]:
    """在学过的现有项目里找相似件：按包围盒尺寸（顺序无关）、材料和名称/编号/特征关键字打分。
    kind="drawing" 用名称、图号或原生工艺说明的片段查图纸。结果含原文件路径、配套工程图及已核对的来源记录。
    drawing_code 严格匹配完整图号。revision 仅匹配经图框或采购 BOM 核对的同条来源证据。source_dir 限制返回文件所在的归档目录，填写绝对路径。
    drawing_note_references 保留原生工艺说明原文、原图路径和实际引用模型，有标注读数时附图页和视图。
    结果中的 production_references 可包含历史装配构型、接口量测与复核项，范围以附带的证据为准。
    复用原生模型可用 cad_change_begin(project, sources=[file])，再调用 cad_inspect_existing 或 cad_edit_existing。"""
    return svc().find_similar(kind, bbox_mm, material, text, limit,
                              drawing_code=drawing_code, revision=revision, source_dir=source_dir)


@mcp.tool(annotations=RO)
@safe
def cad_search_library(query: str = "", category: Literal["purchased", "standard"] | None = None,
                       include_archive: bool = False) -> dict[str, Any]:
    """搜索标准件/外购件库。库模型返回编码、参数和命名基准，装配用 source="lib:<code>?L=600"。
    include_archive=true 时附上历史模型及来源路径。同名多来源查 source_candidates，核对图号、构型和接口后导入工作区，用 file: 引用。"""
    return svc().search_library(query, category, include_archive=include_archive)


@mcp.tool(annotations=RO)
@safe
def cad_open_existing(path: str, write: bool = False, native_readback: bool = False) -> dict[str, Any]:
    """打开已有设计文件，按目标 CAD 版本执行版本保护。
    native_readback=true 时只读检查原生包围盒、零件实体体积、特征或 CAD 实际加载的装配及工程图引用。
    SolidWorks 和配置 TOOLKIT 的 Creo 会一并返回原生工程图的线性尺寸、坐标尺寸和注释。
    Solid Edge 的装配图返回原生明细表和序号气泡，包含引线实际关联的装配实例。有全剖时还返回剖切位置、父视图和组件剖面边界数。
    note_details 记录注释及其引线实际附着的圆边直径（mm）。"""
    return svc().open_existing(path, write, native_readback)


# ---------- 校验与输出 ----------
@mcp.tool(annotations=RO)
@safe
def cad_validate(name: str | None = None) -> dict[str, Any]:
    """运行设计规则与出图检查，返回提交门禁状态。
    已设项目交付清单或含 file: 组件时，drawing_delivery 按整个项目列出实例、来源、图纸及差异。
    pending_part_sources 列需核对的零件来源。缺少独立清单时不得将外部件推定为免出图。"""
    return svc().validate(name)


@mcp.tool(annotations=RO)
@safe
def cad_verify_drawing(name: str) -> dict[str, Any]:
    """只读复核已登记的 SolidWorks 或 Creo 工程图。重开工作区原生图纸，校验引用、纸幅、投影法和视图边界。
    按出图计划核对总体尺寸和轴段长度是否有各自的原生关联尺寸，数值必须与计划一致。
    返回实际原生尺寸身份和 SHA-256；native_binding 表示已按持久标识匹配，其他尺寸按标称值逐个匹配。"""
    return svc().verify_drawing(name)


@mcp.tool(annotations=WR)
@safe
def cad_prepare_review(background: bool = False, compare_to: str | None = None,
                       assemblies: list[str] | None = None, change_note: str | None = None) -> dict[str, Any]:
    """汇总当前变更会话的登记、导入、改版和续用工程图。
    drawing_delivery 核对独立项目清单，不随 assemblies 的局部审图选择缩小。
    change_note：本版改了什么。写进签审包给工程师看，签署后印到图纸更改记录；不传沿用上次，传空串清除。
    在 out/ 输出 HTML 审图清单、PDF 和 JSON。sheet_previews 给出已核验图纸逐页 PNG、PDF、页码及文件摘要，可直接展示。
    登记图按规格核对，现有原生图核对保存引用、图纸页及可读到的标注。
    design_review 按安全第一、成本第二、易于制造、易于安装汇总证据和待确认项。图纸校验通过不等于安全评审通过。
    SolidWorks 装配图的序号越框、圆圈重叠、疑似直引线交叉或穿入其他序号圆、印刷字样差异和无法核实的记录列入待复核，可打开对应 PDF 页。
    明细表的印刷值差异列出原生单元格、预期内容和印刷值。
    compare_to 可传当前换版会话改前审图包返回的 evidence 路径，附上前版 PDF 和尺寸、关联状态、注释及已回读的属性链接对照。
    导入的原生图和实际引用的零件都命中同一条历史采购对照时，审图包列出资料复核结果与可核对的来源 PDF。
    实际引用的模型命中历史生产记录时，一并给出采购与 ECN 行、历史总装使用和版次提示。
    默认审查已登记的顶层装配、已登记工程图对应的装配及改版记录涉及的装配。可确认引用的原生明细图也纳入。
    missing_assembly_drawings 列出选定范围内配套图待确认的登记装配。assemblies 可指定登记装配名或工作区装配路径，空列表只审图。
    装配审查附上干涉结果、BOM 工作簿和图纸明细核对。
    SolidWorks 的仅零件表也会附单独对照，核对展开实例、图示数量及原生序号。
    background=true 时用 cad_job_status 取结果。"""
    if background:
        return _submit_job("cad_prepare_review",
                           {"compare_to": compare_to, "assemblies": assemblies, "change_note": change_note},
                           lambda: svc().prepare_review(compare_to=compare_to, assemblies=assemblies,
                                                        change_note=change_note))
    return svc().prepare_review(compare_to=compare_to, assemblies=assemblies, change_note=change_note)


class InterferenceExemption(BaseModel):
    components: tuple[str, str] = Field(description="原样取检查返回的相交组件")
    reason: str = Field(min_length=1, description="设计依据")


@mcp.tool(annotations=RO)
@safe
def cad_check_interference(name: str | None = None, file: str | None = None, background: bool = False,
                           capture_slot_pose: bool = False,
                           volume_probe: tuple[str, str] | None = None,
                           capture_pair: tuple[str, str] | None = None,
                           exemptions: list[InterferenceExemption] | None = None) -> dict[str, Any]:
    """检查装配干涉，返回测量方式和相交组件。支持包络占位的原生检查会标出参与计算的占位件。
    SolidWorks 和 Creo 调用 CAD 重新测量，并返回实测总装和加载的组件文件路径。
    name 可使用登记装配名或从发布版恢复的原生装配名。也可用 file 指定当前工作区的原生装配文件。两者只传一个。
    使用恢复的原生装配名或 file 时，SolidWorks 和带 Toolkit 的 Creo 返回实际测量文件的 native_sha256。
    capture_slot_pose=true 只用于 file 指定的平层 SolidWorks 装配，要求空闲会话。返回 slot_observation 供 cad_check_slot_readback 使用。
    capture_pair 传两个顶层零件实例名，限空闲 SW 工作区 file，不能与其他探测合用。同次采集干涉和实例极值。
    pair_snapshot 可交 cad_compare_pair_regions。摘要按键排序、无空格的 UTF-8 JSON 计算，报告不含 pair_tree。
    volume_probe 传已确认干涉的两个顶层单实体实例名，限空闲 SW 工作区 file，不能与 capture_slot_pose 合用。
    分别用原尺寸及放大 2、5、10 倍的临时副本求交，按体积比例折回。仅诊断尺度敏感性，不豁免原干涉。
    SolidWorks 和 Solid Edge 在 unconfirmed_interferences 中单列疑似干涉。
    传登记装配名且规格含 mounting_sites 时，另查 mounting，零干涉不能代替孔位匹配。
    含 insert_sites 的登记装配同时返回 insert 贴底检查，正 gap_mm 表示悬空。
    background=true：后台执行，立即返回 job_id，用 cad_job_status 取结果（大装配）。
    发布含装配的变更前须对当前模型做过精确检查，改模型后重查。exemptions 逐项说明设计意图内的重叠
    （螺纹旋合、过盈配合），须工程师在图纸签署中确认后才能发布。"""
    options = {"capture_slot_pose": True} if capture_slot_pose else {}
    if exemptions:
        options["exemptions"] = [row.model_dump(mode="json") for row in exemptions]
    if capture_pair is not None:
        options["capture_pair"] = capture_pair
    if volume_probe is not None:
        options["volume_probe"] = volume_probe
    if background:
        return _submit_job("cad_check_interference", {"name": name, "file": file, **options},
                            lambda: svc().interference(name, file=file, **options))
    return svc().interference(name, file=file, **options)


@mcp.tool(annotations=RO)
@safe
def cad_export_bom(name: str | None = None, profile: str = "default", format: Literal["xlsx", "csv"] = "xlsx",
                   file: str | None = None, drawing: str | None = None, background: bool = False) -> dict[str, Any]:
    """导出装配 BOM：多级 BOM（含子装配展开、铸件毛坯）、汇总 BOM、采购清单（外购/标准件/外协）、
    原材料汇总与下料明细（板材/棒料/型材，按常备规格取整）。
    profile：列映射，内置 default（中文明细表）/ erp（父项编码+子项编码+用量，ERP 导入用），可在 policy.bom_profiles 自定义。
    name 可使用登记装配名或从发布版恢复的原生装配名。file 指定工作区中的原生装配。两者只传一个。
    SolidWorks 和带 Toolkit 的 Creo 支持原生装配 BOM，返回当前构型、实测输入的 SHA-256、多级和汇总数量。
    drawing 为可选的工作区工程图路径。提供时逐项比对原生图纸顶层明细表与装配，并沿用已核对的图纸序号。
    原生来源的采购分类读取 CADMCP_BOM_KIND，下料清单从登记规格生成。
    物料编码按 policy.bom_code_map（ERP 已有编码表）查找，查不到的标记为"新建"（B005）。
    background=true：后台执行，立即返回 job_id，用 cad_job_status 取结果。"""
    if background:
        return _submit_job("cad_export_bom", {"name": name, "profile": profile, "format": format},
                            lambda: svc().export_bom(name, profile, format, file=file, drawing=drawing))
    return svc().export_bom(name, profile, format, file=file, drawing=drawing)


@mcp.tool(annotations=RO)
@safe
def cad_export(name: str, format: Literal["step", "pdf", "dxf", "svg", "json"], background: bool = False) -> dict[str, Any]:
    """导出文件到会话 out/ 目录。background=true：后台执行，立即返回 job_id（大装配导出 STEP 等）。"""
    if background:
        return _submit_job("cad_export", {"name": name, "format": format}, lambda: svc().export(name, format))
    return svc().export(name, format)


@mcp.tool(annotations=RO)
@safe
def cad_get_structure(name: str, path: str = "", depth: int = 1, offset: int = 0, limit: int = 100,
                      query: str = "", kind: Literal["part", "assembly", "standard", "purchased"] | None = None
                      ) -> dict[str, Any]:
    """读装配结构树（大装配分页读，不一次返回全量）：从 path（实例路径，子装配逐级用 / 分隔，空 = 根）向下 depth 层，
    深度优先分页（offset/limit ≤ 500，next_offset 为空表示读完）；query 按实例名/代号/名称包含过滤，kind 按类别过滤。
    返回整棵树汇总（零件总数、种数、各类件数、子装配数）和全量树 JSON 文件路径。"""
    return svc().get_structure(name, path=path, depth=depth, offset=offset, limit=limit, query=query, kind=kind)


@mcp.tool(annotations=RO)
@safe
def cad_job_status(job_id: str | None = None) -> dict[str, Any]:
    """查询后台任务（background=true 提交的调用）：status = queued/running/done/failed/cancelled，
    不传 job_id 列出最近任务。cancel_requested 表示已请求，cancel_effective 表示已确认取消。
    cad_draw_parallel 在安全边界停止后保留已完成工作，先核对 result.error.details，再按原参数设 resume=true 续画。"""
    return _jobs.status(job_id)


@mcp.tool(annotations=WR)
@safe
def cad_job_cancel(job_id: str) -> dict[str, Any]:
    """排队中的任务直接取消。正在执行的 CAD 调用无法中途打断，cad_draw_parallel 在安全边界确认停止后才为 cancelled。
    已完成的工作仍生效，其他运行中的任务可能仍会完成或失败。请用 cad_job_status 查最终状态。"""
    return _jobs.cancel(job_id)


@mcp.tool(annotations=RO)
@safe
def cad_export_release(path: str, format: Literal["step", "pdf", "dxf", "svg", "json"]) -> dict[str, Any]:
    """从已发布的原生文件导出到当前会话，返回源版本、原生文件和导出文件的 SHA-256。
    SolidWorks 和 Creo 从磁盘加载发布文件。若 CAD 已打开这些文件，请关闭后重试。
    有归档配套 PDF 时，先核对其 SHA-256，再逐页比较打印图面。图面一致时返回 pdf_comparison。
    SolidWorks 装配图重出 PDF 时，从归档原生图重新读取圆圈序号。pdf_inspection.balloon_frame_print_checks 返回逐页量测及字样核对。
    pdf_inspection.bom_print_checks 的 content 记录逐格明细比对，确认错值或缺值时拦截重出文件。
    有外部引用快照时，检查共享库文件的 SHA-256，再从磁盘核对 CAD 实际打开的引用。"""
    return svc().export_release(path, format)


@mcp.tool(annotations=WR)
@safe
def cad_pack_release(project: str, revision: str) -> dict[str, Any]:
    """在本会话的输出目录制作并校验 SolidWorks 或 Creo 原生交付包。
    包含发布记录里的原生文件、规格、图纸 PDF、BOM 和 STEP。CAD 从交付目录冷读引用及图纸内容，并逐页核对复导的 PDF。
    工作区选型计算书随版本交付，校验记录见 calculation_files。
    归档包含已核验 BOM 时，重新核对当前副本的原生装配、图纸明细和工作簿。
    归档包含已核验形位公差时，重新核对副本中的原生公差框格，结果写入 drawing_tolerance_verifications。
    先关闭 CAD 中的归档模型。成功时返回目录及 delivery_report.json，记录归档和交付文件的 SHA-256。"""
    return svc().pack_release(project, revision)


@mcp.tool(annotations=WR)
@safe
def cad_receive_delivery(path: str) -> dict[str, Any]:
    """从接收到的 SolidWorks 或 Creo 交付目录生成当地工作副本。path 指向含 delivery_report.json 的目录。
    核对文件 SHA-256 后重绑包内引用，通过当前节点的原生 CAD 冷读模型和图纸，并核对复导的 PDF。成功返回 out/received 内的目录及新报告。
    计算文件按 calculation_files 核对 SHA-256，在接续工作区仍可用于复算和参数比对。
    交付包包含 BOM 核验记录时，在接收副本重新核对原生装配、图纸明细和工作簿。
    交付包包含形位公差核验记录时，在接收副本重新核对原生公差框格，结果写入 drawing_tolerance_verifications。
    接收目录需在已允许的读取路径中。请先关闭 CAD 中的同名项目文档。"""
    return svc().receive_delivery(path)


# ---------- 能力库通用工具 ----------
from . import generic  # noqa: E402

cad_find = mcp.tool(annotations=RO)(safe(generic.cad_find))
cad_describe = mcp.tool(annotations=RO)(safe(generic.cad_describe))
cad_run = mcp.tool(annotations=RO)(safe(generic.cad_run))
cad_apply = mcp.tool(annotations=WR)(safe(generic.cad_apply))
cad_read = mcp.tool(annotations=RO)(safe(generic.cad_read))

# ---------- 设计项目（只读写项目目录；审批只能在命令行） ----------
from . import design  # noqa: E402

cad_project_begin = mcp.tool(annotations=WR)(safe(design.cad_project_begin))
cad_project_get = mcp.tool(annotations=RO)(safe(design.cad_project_get))
cad_project_put = mcp.tool(annotations=WR)(safe(design.cad_project_put))
cad_project_check = mcp.tool(annotations=RO)(safe(design.cad_project_check))
cad_project_expand = mcp.tool(annotations=WR)(safe(design.cad_project_expand))

# ---------- 项目包（单独安装，见 cadmcp.projects）：旧工具只在装了对应包时注册 ----------
register_tools(sys.modules[__name__])
