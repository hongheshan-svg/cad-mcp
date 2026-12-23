"""文档和运行时提示里点名的工具、方法、模板必须真的存在。"""
import json
import re
from pathlib import Path

import anyio
import pytest

from cadmcp.design_workflow import _ACTIVITIES
from cadmcp.gateway import server
from cadmcp.gateway.tool_profile import core_server
from cadmcp.registry.catalog import catalog

ROOT = Path(__file__).resolve().parents[1]
HISTORY = {"MODULE_AUDIT.md", "SLIM_PLAN.md"}  # 记录过去状态，里面会有已下线的名字
NOT_TOOLS = {"cad_owner", "cad_mcp", "cad_example_pack_tool"}  # 模块名、安装项名和扩展包示例
FILES = sorted({ROOT / "README.md", ROOT / "AGENTS.md", ROOT / "CLAUDE.md",
                ROOT / "src/cadmcp/design_workflow.py",
                *(ROOT / "skills").rglob("*.md"),
                *(ROOT / "src/cadmcp/data").rglob("*.md"), *(ROOT / "src/cadmcp/data").rglob("*.yaml"),
                *(p for p in (ROOT / "docs").glob("*.md") if p.name not in HISTORY)})


@pytest.fixture(scope="module")
def tools():
    return {t.name for t in anyio.run(server.mcp.list_tools)}


def stale(text: str, tools: set[str]) -> list[str]:
    # cad_build_* 这类通配写法按前缀算
    names = {m[0] for m in re.finditer(r"(?<![\w.])cad_[a-z0-9_]*[a-z0-9](?![a-z0-9_*])", text)} - NOT_TOOLS
    prefixes = set(re.findall(r"(?<![\w.])(cad_[a-z0-9_]*)\*", text))
    ids = set(re.findall(r"(?<![\w/.-])(?:method|module)/[a-z0-9]+(?:-[a-z0-9]+)*", text))
    return sorted((names - tools) | (ids - set(catalog().entries))
                  | {p + "*" for p in prefixes if not any(t.startswith(p) for t in tools)})


@pytest.mark.parametrize("path", FILES, ids=lambda p: str(p.relative_to(ROOT)))
def test_file_names_only_existing_entries(path, tools):
    assert stale(path.read_text(encoding="utf-8"), tools) == []


def test_runtime_texts_name_only_existing_entries(tools):
    for app in (server.mcp, core_server()):
        rows = anyio.run(app.list_tools)
        text = app.instructions + json.dumps([t.model_dump(mode="json") for t in rows], ensure_ascii=False)
        assert stale(text, tools) == []
    for key in catalog().entries:
        out = json.dumps([server.cad_describe(key), server.cad_read(key)], ensure_ascii=False)
        assert stale(out, tools) == [], key


def test_every_workflow_topic_names_only_existing_entries(tools):
    topics = server.cad_get_workflow()["available_topics"]
    for topic in topics:
        out = server.cad_get_workflow([topic])
        assert out["ok"], topic
        assert stale(json.dumps(out, ensure_ascii=False), tools) == [], topic


def test_checker_catches_retired_names(tools):
    assert stale("用 cad_plan_spacer 或 method/none，另见 cad_zz_*", tools) == [
        "cad_plan_spacer", "cad_zz_*", "method/none"]
    assert stale("cad_run('method/spacer-select')，cad_build_* 和 data/modules/x", tools) == []


def test_activities_and_links_resolve(tools):
    references = ROOT / "skills/mechanical-drawing/references"
    for name, (topics, items) in _ACTIVITIES.items():
        for topic in topics:
            assert server.cad_get_workflow([topic])["ok"], (name, topic)
        assert {i for i in items if i.startswith("card/")} <= set(catalog().entries), name
        assert {i for i in items if i.startswith("cad_")} <= tools, name
    for path in [ROOT / "skills/mechanical-drawing/SKILL.md", *references.glob("*.md")]:
        for target in re.findall(r"\]\(([^)#\s]+\.md)", path.read_text(encoding="utf-8")):
            if not target.startswith("http"):
                assert (path.parent / target).is_file(), (path.name, target)
    for card in (ROOT / "src/cadmcp/data/knowledge").glob("*.md"):
        for target, _, heading in re.findall(r"(skills/[\w/.-]+\.md)(#([^;\"\n]+))?", card.read_text(encoding="utf-8")):
            lines = (ROOT / target).read_text(encoding="utf-8").splitlines()
            assert not heading or heading.strip() in {x.lstrip("#").strip() for x in lines}, (card.name, target, heading)


def test_skill_activity_names():
    text = (ROOT / "skills/mechanical-drawing/SKILL.md").read_text(encoding="utf-8")
    assert set(re.findall(r"(?:任务选|活动) `([\w-]+)`", text)) <= set(_ACTIVITIES)
