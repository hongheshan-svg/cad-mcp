"""core 目录下的指引只能指向 AI 调得到的东西。"""
import re
from pathlib import Path

import anyio

from cadmcp.design_workflow import _ACTIVITIES, scope_plan
from cadmcp.gateway import server
from cadmcp.gateway.tool_profile import CORE, core_server
from cadmcp.gateway.workflow import load_workflow
from cadmcp.registry.catalog import catalog

SKILL = Path(__file__).resolve().parents[1] / "skills" / "mechanical-drawing"


def test_core_guidance_names_only_reachable_things():
    main = (SKILL / "references" / "main-flow.md").read_text(encoding="utf-8")
    entry = (SKILL / "SKILL.md").read_text(encoding="utf-8").partition("先确认对象")[0]
    for text in (core_server().instructions, main):
        assert set(re.findall(r"cad_[a-z_]+", text)) <= CORE
        assert set(re.findall(r"(?:method|data|module)/[a-z]+(?:-[a-z]+)*", text)) <= set(catalog().entries)
    assert 'topics=["main-flow"]' in core_server().instructions
    # ChatGPT / Codex 优先看前 512 个字：先拆解、不动用户的 SolidWorks 要放在这一段
    head = core_server().instructions[:512]
    assert "先拆解再建模" in head and "不要关闭、重启或结束它的进程" in head
    assert "分步" in head and "output_dir" in head
    assert "references/main-flow.md" in entry and "全部工具" in entry


def test_guidance_asks_for_output_dir_and_step_by_step():
    for text in (core_server().instructions, server.mcp.instructions):
        for phrase in ("拆解完成后分步实现", "编号、每步做什么", "完成标准", "cad_checkpoint", "cad_change_status",
                       'topics=["main-flow#分步实现"]', "必须传 output_dir"):
            assert phrase in text
    section = load_workflow(SKILL / "SKILL.md", ["main-flow#分步实现"], False)["references"]["references/main-flow.md#分步实现"]
    for phrase in ("一次只做一步", "cad_validate", "cad_check_interference", "cad_checkpoint", "cad_change_status",
                   "不必等确认", "单个零件不用分步"):
        assert phrase in section


def test_core_plan_recommends_only_reachable_tools():
    full = {t.name for t in anyio.run(server.mcp.list_tools)}
    every = {t for _, tools in _ACTIVITIES.values() for t in tools}
    methods = {t for t in every if t.startswith(("method/", "card/"))}
    assert methods <= set(catalog().entries) and every - methods <= full
    tools = sorted(every - methods)
    plan = scope_plan({"activities": {"suggested_tools": tools}, "objects": []}, CORE)["activities"]
    assert set(plan["suggested_tools"]) == set(tools) & CORE
    assert plan["full_only"] == sum(t not in CORE for t in tools)


def test_new_design_points_to_main_flow(svc):
    server.init(svc)
    core = core_server()

    async def call(name, **arguments):
        return (await core.call_tool(name, arguments)).structured_content

    async def run():
        plan = await call("cad_plan_workflow", specs=[], activities=["new-design"])
        assert plan["topics"][0] == "main-flow"
        steps = plan["activities"]["suggested_tools"]
        assert set(steps) <= CORE and "cad_project_begin" in steps and "full_only" not in plan["activities"]
        text = await call("cad_get_workflow", topics=plan["topics"])
        assert "references/main-flow.md" in text["references"]
        other = await call("cad_plan_workflow", specs=[], activities=["metering"])
        assert "cad_run" in other["activities"]["suggested_tools"]
        assert other["activities"]["via_library"][0]["id"] == "method/pneumatic-duties"
        assert other["activities"]["full_only"] and other["note"]

    anyio.run(run)
    # 完整目录不过滤
    async def unfiltered():
        out = await server.mcp.call_tool("cad_plan_workflow", {"specs": [], "activities": ["metering"]})
        activities = out.structured_content["activities"]
        assert "cad_plan_metering" in activities["suggested_tools"] and "full_only" not in activities
        assert activities["via_library"][0]["id"] == "method/pneumatic-duties"

    anyio.run(unfiltered)
