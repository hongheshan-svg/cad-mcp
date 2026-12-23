"""Smaller tool catalogs. Keep the canonical tools and their validation intact."""
from __future__ import annotations

import anyio
from mcp.server.mcpserver import MCPServer

from ..design_workflow import scope_plan


DRAWING = frozenset("""
cad_get_workflow cad_plan_workflow cad_get_conventions cad_find_similar
cad_list_targets cad_get_capabilities cad_reconnect_sw cad_change_begin cad_change_status
cad_build_part cad_build_checked cad_build_assembly cad_build_drawing
cad_drawing_capacity cad_preflight_sw_queue cad_draw_parallel
cad_plan_machine_work cad_read_machine_work
cad_calc cad_search_library cad_get_structure cad_get_model
cad_run cad_describe
cad_set_parameters cad_set_project_parameters cad_move_plate_holes
cad_validate cad_check_interference cad_export_bom cad_verify_drawing
cad_check_native_step cad_compare_step_slots cad_prepare_review cad_export
cad_doc_read cad_doc_set cad_doc_export cad_doc_structure cad_checkpoint
cad_change_commit cad_change_rollback cad_pack_release cad_receive_delivery
cad_job_status cad_job_cancel
""".split())


GENERIC = frozenset("cad_find cad_describe cad_run cad_apply cad_read".split())

DESIGN = frozenset("cad_project_begin cad_project_get cad_project_put cad_project_check cad_project_expand".split())

CORE = GENERIC | DESIGN | frozenset("""
cad_get_workflow cad_plan_workflow cad_get_conventions cad_list_targets cad_get_capabilities
cad_change_begin cad_change_status cad_change_commit cad_change_rollback cad_checkpoint
cad_build_part cad_build_checked cad_build_assembly cad_build_drawing cad_calc cad_search_library
cad_get_model cad_get_structure cad_set_parameters
cad_validate cad_check_interference cad_export_bom cad_verify_drawing cad_prepare_review cad_export
cad_doc_read cad_doc_set cad_doc_export cad_job_status cad_job_cancel
""".split())

# 会附成品缩略图的工具只返回文字和图片，不带结构化结果：ChatGPT 桌面版（Codex）收到结构化结果时会丢掉图片
PICTURED = frozenset("cad_build_part cad_build_checked cad_build_assembly cad_change_commit cad_job_status".split())

# 大入参只声明 object，完整定义放在能力库；服务端校验仍用原模型。
_SPEC_ENTRY = {"cad_build_part": "data/part-spec", "cad_build_assembly": "data/assembly-spec",
               "cad_build_drawing": "data/drawing-spec"}

_CORE_INSTRUCTIONS = """CAD-MCP 根据设计规格 (spec) 驱动目标 CAD 生成原生模型和工程图。单位 mm/deg/kg。
cad_change_begin 必须传 output_dir，图纸保存到那里：填 AI 软件当前项目文件夹的绝对路径，没有就问用户。
先拆解再建模：把拆解表填进 cad_change_begin 的 breakdown（需求怎么实现、零件表、分步计划、四项原则、假定值；单个零件也要），返回的 show_user 原样发给用户看，然后才开始画。四项原则按先后：安全第一、成本第二、易于制造、易于安装，写清本设计怎么做到，后项不抵前项。分步计划写编号、每步做什么、完成标准，一般一个子装配一步，最后总装。拆解完成后分步实现，不必等确认（用户要求先看方案的除外）。
SolidWorks 是用户正在用的软件：不要关闭、重启或结束它的进程，也不要另写脚本操作它（没保存的图会丢）；连不上时把 error.hint 告诉用户，由用户处理。
分步实现一次只做一步：建本步零件 → 本步装配 → cad_validate 和 cad_check_interference → cad_checkpoint → 向用户报告（完成了什么、检查结果、遗留问题、下一步），接着做下一步（用户要求逐步确认时才停）。本步有 error 先修好。新对话或中断后先用 cad_change_status 看未完成的会话，用 cad_change_begin(existing="continue") 接着原来的画，不要另起重画。单个零件不用分步。细则见 cad_get_workflow(topics=["main-flow#分步实现"])。
专用计算、模板、知识和数据在能力库：cad_find 检索 → cad_describe 取输入 schema 和示例 → cad_run 执行只读计算
（写工作区或驱动 CAD 的用 cad_apply），正文用 cad_read 分页读。
从产品和工艺文件做设计是主流程，开始前先读 cad_get_workflow(topics=["main-flow"])：cad_project_begin → cad_project_get →
cad_project_put 需求、工位、方案、布置（layout）→ cad_project_check → cad_project_expand → cad_change_begin →
cad_build_checked → 校验和 cad_check_interference → cad_prepare_review → 工程师签图纸门 → cad_change_commit。
需求门、方案门、图纸门只能由工程师签（桌面程序“设计审核”页），不要代签。
单独建模出图：先按上面列出拆解 → cad_get_conventions、cad_list_targets、cad_get_capabilities → cad_change_begin(output_dir=…, breakdown=…) →
cad_build_part / cad_build_assembly / cad_build_drawing（spec 字段先用 cad_describe('data/part-spec') 等读取）→
cad_validate、cad_check_interference、cad_verify_drawing → cad_change_commit。
每个自制零件建完要用 cad_calc(kind="part_strength") 核算强度（写清最不利受力，拿不准就按会伤人算）；没算或没通过不能发布，没通过就改设计，不要改小载荷来凑。
外购件要写 selection：气缸、丝杠、同步带、螺栓先用 cad_calc 算再选，其他方法用 cad_find 查；型号参数以厂家样本为准，没查到就写未核，不要编型号。
装配图必须填 assembly_steps（按先后写每步装哪几件、怎么定位和固定）和 acceptance（整体验收：活动件灵活、间隙、承载值和依据、外观），需要就地说明的用 place_notes 引线指到件上（焊接、涂油、攻牙等），替代材料、参考件写进 bom_remarks，关键安装位置用 location_dims 标尺寸，明细表和序号不要关；每个自制零件都要出零件图，缺一张就不能发布。
图上的安装位置、凹槽坐标和槽尺寸是按规格写的文字，不随模型变：用户要改尺寸时改规格或参数后重建并重新出图；用户说在 CAD 里手动改过，先问清改了什么，写进规格再重出。
任何结果里有 show_user（拆解表、进度、成品图）就原样贴进回复，每一步都要贴，不要攒到最后：用户靠它看过程。耗时调用传 background=true，用 cad_job_status 取结果。不要覆盖原始文件，出错先读 error.hint。
工具说明里提到但本目录没有的工具，用 cad_find 查对应方法，或以 --tool-profile full 启动。
"""


# 旧工具说明里提到了本目录没有的工具：只在 core 层改写，full 目录原文不动。(旧片段, core 内的说法)
_CORE_WORDING = {
    "cad_change_begin": [
        ("当地 cad_receive_delivery 返回的目录", "当地接收交付包得到的目录（完整目录的 cad_receive_delivery）"),
        ("用 cad_edit_existing 修改零件或装配。", "用 cad_doc_set 按参数改零件或装配。")],
    "cad_build_part": [("可用 cad_restore_part 恢复。", "恢复工具 cad_restore_part 只在完整目录。")],
    "cad_doc_set": [("之后与 cad_edit_existing 相同：", "之后按已有模型改型处理：")],
    "cad_check_interference": [
        ("pair_snapshot 可交 cad_compare_pair_regions。", "pair_snapshot 可交完整目录的 cad_compare_pair_regions。")],
    "cad_job_status": [("cad_draw_parallel 在安全边界", "并行出图任务（完整目录的 cad_draw_parallel）在安全边界")],
    "cad_job_cancel": [("cad_draw_parallel 在安全边界", "并行出图任务（完整目录的 cad_draw_parallel）在安全边界")],
}


def _focus(names: frozenset[str], instructions: str, pictured: frozenset[str] = frozenset()) -> MCPServer:
    """Register the same @safe callables on an isolated server."""
    from . import server

    source = server.mcp
    tools = {t.name: t for t in anyio.run(source.list_tools) if t.name in names}
    if missing := names.difference(tools):
        raise ValueError("unknown tools: " + ", ".join(sorted(missing)))
    focused = MCPServer(source.name, version=source.version, instructions=instructions)
    for name, tool in tools.items():
        focused.add_tool(getattr(server, name), name=name, annotations=tool.annotations,
                         title=tool.title, description=tool.description, icons=tool.icons, meta=tool.meta,
                         structured_output=False if name in pictured else None)
    if "cad_plan_workflow" in names:
        planner = focused._tool_manager.get_tool("cad_plan_workflow")
        full = planner.fn

        def plan(**arguments):
            out = full(**arguments)
            return scope_plan(out, names) if out.get("ok") else out

        planner.fn = plan
    return focused


def drawing_server(extra: list[str]) -> MCPServer:
    from . import server

    return _focus(DRAWING.union(extra),
                  "当前为出图模式。专题工具可在启动时用 --extra-tool 添加，完整目录用 --tool-profile full。\n"
                  + (server.mcp.instructions or ""))


def _slim(schema: dict, entry: str) -> dict:
    properties = {**schema["properties"], "spec": {
        "type": "object", "description": f"完整字段定义用 cad_describe('{entry}') 读取，服务端按该定义校验"}}
    out = {**schema, "properties": properties}
    defs, used, todo = out.pop("$defs", {}), {}, [properties]
    while todo:
        node = todo.pop()
        if isinstance(node, dict):
            ref = node.get("$ref", "").rsplit("/", 1)[-1]
            if ref in defs and ref not in used:
                used[ref] = defs[ref]
                todo.append(defs[ref])
            todo.extend(node.values())
        elif isinstance(node, list):
            todo.extend(node)
    return out | ({"$defs": used} if used else {})


def core_server() -> MCPServer:
    """通用工具加常用平台、建模、出图和审图工具。"""
    focused = _focus(CORE, _CORE_INSTRUCTIONS, PICTURED)
    for name, entry in _SPEC_ENTRY.items():
        tool = focused._tool_manager.get_tool(name)
        tool.parameters = _slim(tool.parameters, entry)
    for name, changes in _CORE_WORDING.items():
        tool = focused._tool_manager.get_tool(name)
        for old, new in changes:
            if old not in tool.description:
                raise ValueError(f"core 说明改写已失效：{name} 里没有 {old!r}")
            tool.description = tool.description.replace(old, new)
    return focused
