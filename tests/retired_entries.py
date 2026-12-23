"""已下线的专用工具入口，仅供测试。

工具从标准目录去掉了，底层函数仍被保留的工具引用；这里按原包装复刻，
让针对底层行为的旧用例照原样运行。底层代码删除时连同条目一起删。
"""
from __future__ import annotations

from typing import Any

from cadmcp.arc_adjustment import ArcAdjustment
from cadmcp.arc_adjustment import screen_adjustment
from cadmcp.assembly_order import Fastening
from cadmcp.assembly_order import Join
from cadmcp.assembly_order import plan_order
from cadmcp.catalogs.fastener import CatalogRequest
from cadmcp.damper_duty import DamperDuty
from cadmcp.damper_duty import screen_damper_duty
from cadmcp.dovetail import DovetailFit
from cadmcp.dovetail import screen_dovetail
from cadmcp.face_drive import FaceDrive
from cadmcp.face_probe import ProbeReadback
from cadmcp.face_probe import probe_delta
from cadmcp.finger_imprint import FingerImprint
from cadmcp.gateway.server import CadError
from cadmcp.gateway.server import DrawingJob
from cadmcp.gateway.server import DrawingSpec
from cadmcp.gateway.server import FaceProbe
from cadmcp.gateway.server import HandoffDigest
from cadmcp.gateway.server import Literal
from cadmcp.gateway.server import PartSpec
from cadmcp.gateway.server import ProcessLine
from cadmcp.gateway.server import RO
from cadmcp.gateway.server import Radius
from cadmcp.gateway.server import ReviewedSheet
from cadmcp.gateway.server import SPEC_INVALID
from cadmcp.gateway.server import SocketAccess
from cadmcp.gateway.server import TapAudit
from cadmcp.gateway.server import TranslationCycle
from cadmcp.gateway.server import WR
from cadmcp.gateway.server import safe
from cadmcp.gateway.server import svc
from cadmcp.grip_drive import GripStudy
from cadmcp.grip_drive import screen_grip
from cadmcp.guided_axis import AxisBudget
from cadmcp.guided_axis import GuidedAxis
from cadmcp.guided_axis import plan_guided_axis
from cadmcp.joint_loads import JointLoadPlan
from cadmcp.joint_loads import plan_joint_loads
from cadmcp.joint_preload import JointPreload
from cadmcp.joint_preload import screen_joint_preload
from cadmcp.landing_stand import LandingStand
from cadmcp.landing_stand import plan_landing_stand
from cadmcp.learn.screw_mixups import MixupReplay
from cadmcp.learn.seated_rotation import SeatedRotation
from cadmcp.linear_chain import LinearChain
from cadmcp.linear_chain import plan_linear_chain
from cadmcp.linear_clearance import LinearSweep
from cadmcp.linear_clearance import plan_linear_clearance
from cadmcp.mate_plate import MateRequest
from cadmcp.mount_play import MountPlay
from cadmcp.mount_play import screen_play
from cadmcp.mount_search import MountSearch
from cadmcp.mount_search import search_mounting_poses
from cadmcp.moving_mass import MovingMass
from cadmcp.moving_mass import prepare_moving_mass
from cadmcp.pass_guide import PassGuide
from cadmcp.pass_guide import plan_pass_guide
from cadmcp.pneumatic_screen import Active
from cadmcp.pneumatic_screen import Duty
from cadmcp.pneumatic_screen import screen_duties
from cadmcp.port_shaft import FittingShaft
from cadmcp.port_shaft import ShaftStep
from cadmcp.process_order import ProcessRoute
from cadmcp.process_order import check_process_order
from cadmcp.project_brief import AssemblyTemplate
from cadmcp.project_brief import ProjectBrief
from cadmcp.project_brief import compile_brief
from cadmcp.register_drive import RegisterDrive
from cadmcp.rotary_clearance import RotarySweep
from cadmcp.rotary_clearance import plan_rotary_clearance
from cadmcp.screw_readback import ScrewReadback
from cadmcp.screw_readback import check_screw_readback
from cadmcp.service_route import ServiceRoute
from cadmcp.service_route import plan_service_route
from cadmcp.slide_support import SlideSupport
from cadmcp.slide_support import check_slide_support
from cadmcp.slot_bridge import SlotBridge
from cadmcp.slot_layout import SlotLayout
from cadmcp.slot_layout import plan_slot_layout
from cadmcp.slot_pattern_motion import SlotPatternMotion
from cadmcp.slot_pattern_motion import plan_slot_pattern_motion
from cadmcp.slot_readback import SlotReadback
from cadmcp.slot_readback import check_slot_readback
from cadmcp.socket_access import plan_socket_access
from cadmcp.socket_measurement import SocketProbe
from cadmcp.socket_sweep import SocketSweep
from cadmcp.socket_sweep import plan_socket_sweep
from cadmcp.spacer import SpacerRequest
from cadmcp.spacer import plan_spacer
from cadmcp.station import StationBrief
from cadmcp.station import StationProposal
from cadmcp.station import plan_station
from cadmcp.station_input import StationInput
from cadmcp.support import SupportRequest
from cadmcp.support import check_support
from cadmcp.support import plan_support
from cadmcp.support_envelope import SupportCheck
from cadmcp.support_envelope import support_envelope
from cadmcp.thread_fit import ThreadFit
from cadmcp.thread_fit import ThreadWall
from cadmcp.thread_fit import screen_thread_fit
from cadmcp.thread_fit import screen_thread_wall
from cadmcp.through_fastening import FastenRequest
from mcp.server.mcpserver import MCPServer
from cadmcp.gateway import server

mcp = MCPServer("retired")


@mcp.tool(annotations=RO)
@safe
def cad_plan_socket_sweep(request: SocketSweep) -> dict[str, Any]:
    try:
        return plan_socket_sweep(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_mate_plate(request: MateRequest) -> dict[str, Any]:
    from cadmcp.gateway.station_input import ring_plate

    return {"ok": True, **ring_plate(svc().policy, request)}


def _trial_part_plan(job):
    from cadmcp.adapters.solidworks.compile import compile_model_drawing, compile_part
    from cadmcp.detailing import check_drawing, plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part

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


@mcp.tool(annotations=RO)
@safe
def cad_check_register_drive(request: RegisterDrive, solidworks_plan: bool = False,
                             detail: bool = True) -> dict[str, Any]:
    from cadmcp.errors import CAPABILITY_UNSUPPORTED
    from cadmcp.learn.register_drive import check_register_drive
    from cadmcp.gateway.thread_review import _source

    def load(ref):
        return _source(svc().policy, ref.file, (".step", ".stp"), ref.sha256)

    try:
        result = check_register_drive(request, load)
        if not (detail or request.include_step or solidworks_plan):
            from cadmcp.gateway.drive_summary import register_summary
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
def cad_screen_joint_preload(request: JointPreload) -> dict[str, Any]:
    return screen_joint_preload(request)


@mcp.tool(annotations=RO)
@safe
def cad_check_process_order(route: ProcessRoute, points: dict[str, list[float]]) -> dict[str, Any]:
    try:
        return {"ok": True, **check_process_order(route, points)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_linear_chain(request: LinearChain) -> dict[str, Any]:
    try:
        return plan_linear_chain(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_catalog_fastening(request: CatalogRequest) -> dict[str, Any]:
    from cadmcp.gateway.station_input import ring_plate

    return {"ok": True, **ring_plate(svc().policy, request)}


@mcp.tool(annotations=RO)
@safe
def cad_check_screw_readback(request: ScrewReadback) -> dict[str, Any]:
    return check_screw_readback(request)


@mcp.tool(annotations=RO)
@safe
def cad_screen_thread_wall(request: ThreadWall) -> dict[str, Any]:
    return screen_thread_wall(request)


@mcp.tool(annotations=RO)
@safe
def cad_prepare_moving_mass(request: MovingMass) -> dict[str, Any]:
    try:
        return prepare_moving_mass(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_screen_thread_fit(request: ThreadFit) -> dict[str, Any]:
    return screen_thread_fit(request)


@mcp.tool(annotations=RO)
@safe
def cad_read_station_inputs(product: str, process: str, snapshot: str, request: StationInput) -> dict[str, Any]:
    from cadmcp.gateway.station_input import intake
    return intake(svc().policy, product, process, snapshot, request)


@mcp.tool(annotations=RO)
@safe
def cad_check_slide_support(request: SlideSupport) -> dict[str, Any]:
    return dict(ok=True, **check_slide_support(request))


@mcp.tool(annotations=RO)
@safe
def cad_plan_slot_pattern_motion(request: SlotPatternMotion) -> dict[str, Any]:
    return plan_slot_pattern_motion(request)


@mcp.tool(annotations=RO)
@safe
def cad_check_face_drive(request: FaceDrive, solidworks_plan: bool = False,
                         detail: bool = False) -> dict[str, Any]:
    from cadmcp.errors import CAPABILITY_UNSUPPORTED
    from cadmcp.learn.face_drive import review_face_drive
    from cadmcp.gateway.thread_review import _source

    def load(ref):
        return _source(svc().policy, ref.file, (".step", ".stp"), ref.sha256)

    try:
        result = review_face_drive(request, load)
        if not (detail or request.include_step or solidworks_plan):
            from cadmcp.gateway.drive_summary import face_summary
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
def cad_check_screw_mixups(request: TapAudit, candidates: list[str],
                           replays: list[MixupReplay] | None = None, sheet: ReviewedSheet | None = None) -> dict[str, Any]:
    from cadmcp.gateway.tap_overlap import tap_overlaps

    return dict(ok=True, **tap_overlaps(svc().policy, request, mixup_candidates=candidates, replays=replays, sheet=sheet))


@mcp.tool(annotations=RO)
@safe
def cad_check_support(request: SupportRequest, request_sha256: str, plan_sha256: str,
                      bottom: dict[str, Any], top: dict[str, Any], spacer: dict[str, Any],
                      occurrences: list[dict[str, Any]]) -> dict[str, Any]:
    try:
        return {"ok": True, **check_support(request, request_sha256, plan_sha256,
                                           bottom, top, spacer, occurrences)}
    except (ValueError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_guided_axis(request: GuidedAxis, budget: AxisBudget | None = None) -> dict[str, Any]:
    try:
        return {"ok": True, **plan_guided_axis(request, budget=budget)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_landing_stand(request: LandingStand) -> dict[str, Any]:
    return dict(ok=True, **plan_landing_stand(request))


@mcp.tool(annotations=WR)
@safe
def cad_plan_drive_project(file: str, sha256: HandoffDigest) -> dict[str, Any]:
    from cadmcp.gateway.drive_project import plan

    return plan(svc(), file, sha256)


@mcp.tool(annotations=RO)
@safe
def cad_plan_joint_loads(request: JointLoadPlan) -> dict[str, Any]:
    try:
        return plan_joint_loads(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_search_mounting_poses(request: MountSearch) -> dict[str, Any]:
    return search_mounting_poses(request)


@mcp.tool(annotations=RO)
@safe
def cad_screen_dovetail(request: DovetailFit) -> dict[str, Any]:
    try:
        return screen_dovetail(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_design_slot_bridge(request: SlotBridge) -> dict[str, Any]:
    from cadmcp.gateway.step_change import _load
    from cadmcp.learn.slot_bridge import design_bridge

    policy = svc().policy
    try:
        return dict(ok=True, **design_bridge(request, lambda ref: _load(policy, ref)))
    except ImportError as exc:
        from cadmcp.errors import CAPABILITY_UNSUPPORTED
        raise CadError(CAPABILITY_UNSUPPORTED, "STEP geometry support required") from exc
    except (ValueError, RuntimeError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_through_fastening(request: FastenRequest) -> dict[str, Any]:
    from cadmcp.gateway.station_input import ring_plate

    return {"ok": True, **ring_plate(svc().policy, request)}


@mcp.tool(annotations=RO)
@safe
def cad_check_support_envelope(request: SupportCheck) -> dict[str, Any]:
    try:
        return support_envelope(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_compare_transfer_rests(variants: dict[str, TranslationCycle], options: FingerImprint) -> dict[str, Any]:
    from cadmcp.finger_support import compare_rests
    from cadmcp.gateway.station_input import translation_cycle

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
    from cadmcp.gateway.station_input import translation_cycle

    return {"ok": True, **translation_cycle(svc().policy, request, imprint=options)}


@mcp.tool(annotations=RO)
@safe
def cad_plan_station(brief: StationBrief, proposal: StationProposal,
                     baseline: StationBrief | None = None) -> dict[str, Any]:
    try:
        return {"ok": True, **plan_station(brief, proposal, baseline)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc), hint="核对工位动作、启用实例、每台执行器的工况和数据来源。") from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_slot_layout(request: SlotLayout) -> dict[str, Any]:
    return plan_slot_layout(request)


@mcp.tool(annotations=RO)
@safe
def cad_screen_grip_drive(request: GripStudy) -> dict[str, Any]:
    return {"ok": True, **screen_grip(request)}


@mcp.tool(annotations=RO)
@safe
def cad_screen_mount_play(request: MountPlay) -> dict[str, Any]:
    return screen_play(request)


@mcp.tool(annotations=RO)
@safe
def cad_plan_service_route(request: ServiceRoute) -> dict[str, Any]:
    return plan_service_route(request)


@mcp.tool(annotations=RO)
@safe
def cad_plan_linear_clearance(request: LinearSweep) -> dict[str, Any]:
    try:
        return {"ok": True, **plan_linear_clearance(request)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_measure_socket(file: str, probe: SocketProbe, configuration: str | None = None,
                       access: SocketAccess | None = None) -> dict[str, Any]:
    return svc().measure_socket(file, probe, configuration, access)


@mcp.tool(annotations=RO)
@safe
def cad_inspect_arc_slots(file: str, expected_sha256: HandoffDigest, axis: Literal["X", "Y", "Z"] = "Z",
                          adjustment: ArcAdjustment | None = None) -> dict[str, Any]:
    from cadmcp.errors import CAPABILITY_UNSUPPORTED
    from cadmcp.learn.arc_slot import inspect_arc_slots
    from cadmcp.gateway.thread_review import _source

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
def cad_compile_project_brief(brief: ProjectBrief, templates: list[DrawingJob],
                              assembly_template: AssemblyTemplate | None = None) -> dict[str, Any]:
    try:
        if assembly_template is not None:
            assembly_template = assembly_template.model_copy(update={"drawing": assembly_template.drawing.for_ai()})
        return {"ok": True, **compile_brief(brief, [(job.part, job.drawing.for_ai()) for job in templates],
                                           assembly_template)}
    except (ValueError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_screen_pneumatic_duties(active: Active, duties: list[Duty]) -> dict[str, Any]:
    try:
        return {"ok": True, **screen_duties(active, duties)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc), hint="核对启用清单、实例名、型号、工况数值及单位。") from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_pass_guide(request: PassGuide) -> dict[str, Any]:
    return {"ok": True, **plan_pass_guide(request)}


@mcp.tool(annotations=RO)
@safe
def cad_screen_damper_duty(request: DamperDuty) -> dict[str, Any]:
    try:
        return {"ok": True, **screen_damper_duty(request)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc), hint="核对输入量级、单位和额定值。") from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_assembly_order(components: dict[str, list[float]], joins: list[Join],
                            fastenings: list[Fastening]) -> dict[str, Any]:
    try:
        return {"ok": True, **plan_order(components, joins, fastenings)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc), hint="核对实例范围、预装分组、装入方向和紧固依据。") from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_slot_readback(request: SlotReadback) -> dict[str, Any]:
    try:
        return check_slot_readback(request)
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_check_seated_rotation(file: str, request: SeatedRotation) -> dict[str, Any]:
    return svc().check_seated_rotation(file, request)


@mcp.tool(annotations=RO)
@safe
def cad_plan_rotary_clearance(request: RotarySweep) -> dict[str, Any]:
    try:
        return {"ok": True, **plan_rotary_clearance(request)}
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_spacer(request: SpacerRequest) -> dict[str, Any]:
    try:
        return {"ok": True, **plan_spacer(request)}
    except (ValueError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_socket_access(request: SocketAccess) -> dict[str, Any]:
    return plan_socket_access(request)


@mcp.tool(annotations=RO)
@safe
def cad_plan_process_line(request: ProcessLine) -> dict[str, Any]:
    from cadmcp.gateway.station_input import process_line

    return {"ok": True, **process_line(svc().policy, request)}


@mcp.tool(annotations=RO)
@safe
def cad_plan_support(request: SupportRequest) -> dict[str, Any]:
    try:
        return {"ok": True, **plan_support(request)}
    except (ValueError, ArithmeticError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc


@mcp.tool(annotations=RO)
@safe
def cad_plan_face_delta(probe: FaceProbe, prior: FaceProbe, readback: ProbeReadback,
                        tolerance_mm: Radius) -> dict[str, Any]:
    return {"ok": True, **probe_delta(probe, prior, readback, tolerance_mm)}

class _Catalog:
    """现行目录加上面的下线入口，按名字分派。"""

    async def call_tool(self, name, arguments):
        own = {t.name for t in await mcp.list_tools()}
        return await (mcp if name in own else server.mcp).call_tool(name, arguments)

    async def list_tools(self):
        return [*await server.mcp.list_tools(), *await mcp.list_tools()]


def init(service):
    server.init(service)
    return _Catalog()


def recommended(section):
    """一段推荐里能做事的入口：专用工具名，加经 cad_run 调用的方法 ID。"""
    methods = [row["id"] for row in section.get("via_library", [])]
    return [t for t in section["suggested_tools"] if not (methods and t in ("cad_run", "cad_read"))] + methods
