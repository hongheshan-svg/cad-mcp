"""已下线的专用工具入口，仅供测试。

工具从标准目录去掉了，底层函数仍被保留的工具引用；这里按原包装复刻，
让针对底层行为的旧用例照原样运行。底层代码删除时连同条目一起删。
"""
from __future__ import annotations

from typing import Any

from cadmcp.assembly_order import Fastening
from cadmcp.assembly_order import Join
from cadmcp.assembly_order import plan_order
from cadmcp.catalogs.fastener import CatalogRequest
from cadmcp.damper_duty import DamperDuty
from cadmcp.damper_duty import screen_damper_duty
from cadmcp.dovetail import DovetailFit
from cadmcp.dovetail import screen_dovetail
from cadmcp.gateway.server import CadError
from cadmcp.gateway.server import RO
from cadmcp.gateway.server import SPEC_INVALID
from cadmcp.gateway.server import SocketAccess
from cadmcp.gateway.server import safe
from cadmcp.gateway.server import svc
from cadmcp.guided_axis import AxisBudget
from cadmcp.guided_axis import GuidedAxis
from cadmcp.guided_axis import plan_guided_axis
from cadmcp.joint_preload import JointPreload
from cadmcp.joint_preload import screen_joint_preload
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
from cadmcp.process_order import ProcessRoute
from cadmcp.process_order import check_process_order
from cadmcp.rotary_clearance import RotarySweep
from cadmcp.rotary_clearance import plan_rotary_clearance
from cadmcp.service_route import ServiceRoute
from cadmcp.service_route import plan_service_route
from cadmcp.slot_layout import SlotLayout
from cadmcp.slot_layout import plan_slot_layout
from cadmcp.slot_pattern_motion import SlotPatternMotion
from cadmcp.slot_pattern_motion import plan_slot_pattern_motion
from cadmcp.socket_access import plan_socket_access
from cadmcp.spacer import SpacerRequest
from cadmcp.spacer import plan_spacer
from cadmcp.station import StationBrief
from cadmcp.station import StationProposal
from cadmcp.station import plan_station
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
def cad_plan_mate_plate(request: MateRequest) -> dict[str, Any]:
    from cadmcp.gateway.station_input import ring_plate

    return {"ok": True, **ring_plate(svc().policy, request)}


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
def cad_plan_slot_pattern_motion(request: SlotPatternMotion) -> dict[str, Any]:
    return plan_slot_pattern_motion(request)


@mcp.tool(annotations=RO)
@safe
def cad_plan_guided_axis(request: GuidedAxis, budget: AxisBudget | None = None) -> dict[str, Any]:
    try:
        return {"ok": True, **plan_guided_axis(request, budget=budget)}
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
