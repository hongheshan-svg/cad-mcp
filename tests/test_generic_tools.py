"""通用工具与 core 目录。"""
import json
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest
from pydantic import BaseModel, ConfigDict

import design_flow as flow
from cadmcp import expr
import retired_entries as retired
from cadmcp.gateway import server
from cadmcp.gateway.service import CadService
from cadmcp.gateway.tool_profile import CORE, DESIGN, GENERIC, core_server
from cadmcp.library import Library
from cadmcp.registry import catalog, methods
from cadmcp.registry.model import Entry, Method

LEGACY = Path(__file__).parent / "data" / "legacy_tool_names.txt"


@pytest.fixture(autouse=True)
def fresh_catalog():
    catalog.use(None)
    yield
    catalog.use(None)


@pytest.fixture
def library_service(monkeypatch):
    """旧 cad_calc 走服务层，只需要标准件库和空会话。"""
    service = CadService.__new__(CadService)
    service.library, service.current, service.sessions = Library.default(), None, {}
    monkeypatch.setattr(server, "_svc", service)
    return service


class _Echo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: int


def fake_source(*specs):
    """(名字, 元数据, effect) → 假来源。"""
    found = []
    for name, meta, effect in specs:
        entry = Entry(id=f"method/{name}", title=meta.pop("title", "回显"), summary="测试方法", source="test", **meta)
        found.append(Method(entry=entry, input_model=_Echo, run=lambda r: {"value": r.value}, effect=effect))
    return SimpleNamespace(entries=lambda: [m.entry for m in found], methods=lambda: found,
                           read=lambda key: {"content": "# 标题\n\n引言\n\n## 甲\n\n" + "甲" * 30 + "\n\n## 乙\n\n乙文\n"})


def old_call(method_id, example):
    """按旧工具的入参方式调用同一组输入。"""
    calc_kind = {"method/calc-cylinder": "cylinder", "method/calc-bolt": "bolt",
                 "method/calc-screw-drive": "screw_drive", "method/calc-belt-drive": "belt_drive"}
    if method_id in calc_kind:
        return "cad_calc", {"kind": calc_kind[method_id], "params": example}
    tool = {"method/spacer-select": "cad_plan_spacer", "method/slot-layout": "cad_plan_slot_layout",
            "method/dovetail-clearance": "cad_screen_dovetail", "method/linear-chain": "cad_plan_linear_chain",
            "method/joint-preload": "cad_screen_joint_preload", "method/thread-fit": "cad_screen_thread_fit",
            "method/mount-play": "cad_screen_mount_play"}
    if method_id in tool:
        return tool[method_id], {"request": example}
    return {"method/pneumatic-duties": "cad_screen_pneumatic_duties",
            "method/station-plan": "cad_plan_station"}[method_id], example


# 工装方法没有旧的专用工具，各自在 test_fixture_modules.py 里手算核对
NEW_METHODS = {"method/two-pin-locating", "method/clamp-force", "method/guided-unit",
               "method/gripper-grip"}


@pytest.mark.parametrize("method", [m for m in methods.METHODS if m.entry.id not in NEW_METHODS],
                         ids=lambda m: m.entry.id)
def test_example_result_equals_legacy_tool(method, library_service):
    name, arguments = old_call(method.entry.id, method.example)
    entry = server if hasattr(server, name) else retired
    old = entry.mcp._tool_manager.get_tool(name)
    validated = old.fn_metadata.validate_arguments(arguments)
    expected = getattr(entry, name)(**validated)
    assert expected.get("ok", True) is True, expected
    result = server.cad_run(method.entry.id, method.example)
    assert result["ok"], result
    assert json.dumps(result["result"], sort_keys=True) == json.dumps(expected, sort_keys=True)
    assert server.cad_run(method.entry.id, method.example, dry_run=True) == {
        "ok": True, "id": method.entry.id, "dry_run": True}


@pytest.mark.parametrize("method_id,change,loc", [
    ("method/calc-bolt", {"count": True}, "count"),
    ("method/calc-bolt", {"typo": 1}, "typo"),
    ("method/calc-cylinder", {"stroke_mm": -1}, "stroke_mm"),
    ("method/calc-cylinder", {"force_N": 100}, ""),
    ("method/slot-layout", {"plate_mm": [96, -1]}, "plate_mm.1"),
])
def test_invalid_input_reports_field_path(method_id, change, loc):
    example = catalog.catalog().methods[method_id].example
    error = server.cad_run(method_id, {**example, **change})["error"]
    assert error["code"] == "SPEC_INVALID" and method_id in error["hint"] and "cad_describe" in error["hint"]
    assert loc in [e["loc"] for e in error["details"]["errors"]]


def test_unknown_id_and_non_executable_entry():
    for call in (server.cad_describe, server.cad_read):
        error = call("method/none")["error"]
        assert error["code"] == "REF_NOT_FOUND" and "cad_find" in error["hint"]
    assert server.cad_run("method/none", {})["error"]["code"] == "REF_NOT_FOUND"
    assert server.cad_run("data/part-spec", {})["error"]["code"] == "SPEC_INVALID"


def test_describe_method_and_spec():
    out = server.cad_describe("method/calc-bolt")
    assert out["effect"] == "read" and out["call"] == "cad_run" and len(out["schema_sha256"]) == 64
    assert out["input_schema"]["additionalProperties"] is False and out["example"]["size"] == "M6"
    spec = server.cad_describe("data/part-spec")
    name = next(iter(spec["input_schema"]["$defs"]))
    assert server.cad_describe("data/part-spec", part=name)["definition"] == spec["input_schema"]["$defs"][name]
    assert server.cad_describe("data/part-spec", part="nope")["error"]["code"] == "SPEC_INVALID"
    module = next(k for k in catalog.catalog().entries if k.startswith("module/"))
    assert server.cad_describe(module)["input_schema"] == catalog.catalog().read(module)["input_schema"]


def test_read_pages_and_sections():
    catalog.use(catalog.Catalog([fake_source(("echo", {}, "read"))]))
    whole = server.cad_read("method/echo", limit=10)
    pages, offset = [], 0
    while offset is not None:
        page = server.cad_read("method/echo", offset=offset, limit=10)
        pages.append(page["content"])
        offset = page["next_offset"]
    assert whole["total"] == len("".join(pages))
    section = server.cad_read("method/echo", section="甲")["content"]
    assert section.startswith("## 甲") and "乙" not in section
    assert server.cad_read("method/echo", section="丙")["error"]["code"] == "SPEC_INVALID"


def test_apply_and_run_enforce_effect():
    catalog.use(catalog.Catalog([fake_source(("look", {}, "read"), ("write", {}, "workspace"),
                                             ("drive", {}, "cad"))]))
    for key in ("method/write", "method/drive"):
        assert server.cad_run(key, {"value": 1})["error"]["code"] == "POLICY_DENIED"
        assert server.cad_apply(key, {"value": 1})["result"] == {"value": 1}
        assert server.cad_apply(key, {"value": "x"})["error"]["details"]["errors"][0]["loc"] == "value"
    assert server.cad_apply("method/look", {"value": 1})["error"]["code"] == "POLICY_DENIED"
    tools = {t.name: t for t in anyio.run(server.mcp.list_tools)}
    assert tools["cad_apply"].annotations.read_only_hint is False
    assert all(tools[n].annotations.read_only_hint for n in GENERIC - {"cad_apply"})


def test_readonly_tools_are_not_blocked_by_background_jobs(monkeypatch):
    catalog.use(catalog.Catalog([fake_source(("look", {}, "read"), ("write", {}, "cad"))]))
    monkeypatch.setattr(server._jobs, "running", lambda: SimpleNamespace(id="j1", tool="cad_build_part"))
    assert server.cad_find()["ok"] and server.cad_describe("method/look")["ok"]
    assert server.cad_read("method/look")["ok"] and server.cad_run("method/look", {"value": 1})["ok"]
    assert server.cad_apply("method/write", {"value": 1})["error"]["code"] == "TARGET_BUSY"


def test_find_ranks_approval_retirement_and_applicability(monkeypatch):
    def evaluate(condition, env):
        key, value = condition.split("==")
        return None if key not in env else str(env[key]) == value

    monkeypatch.setattr(expr, "evaluate_condition", evaluate, raising=False)
    catalog.use(catalog.Catalog([fake_source(
        ("draft", {"applies_when": ["side==x"], "stages": ["detail"], "tags": ["t"]}, "read"),
        ("approved", {"status": "approved", "approved_by": "tester"}, "read"),
        ("old", {"status": "retired"}, "read"),
        ("excluded", {"status": "approved", "approved_by": "tester", "excludes_when": ["axis==y"]}, "read"))]))
    ids = [r["id"] for r in server.cad_find("回显")["items"]]
    assert ids == ["method/approved", "method/excluded", "method/draft"]
    rows = server.cad_find("回显", filters=server.generic.FindFilters(facts={"axis": "y", "side": "x"}))["items"]
    assert [r["id"] for r in rows] == ["method/approved", "method/draft", "method/excluded"]
    assert rows[-1]["applicable"] is False and "axis==y" in rows[-1]["reason"]
    unknown = server.cad_find(filters=server.generic.FindFilters(facts={"other": 1}))["items"]
    assert {r["id"]: r["applicable"] for r in unknown}["method/draft"] is None
    assert [r["id"] for r in server.cad_find(filters=server.generic.FindFilters(status="retired"))["items"]] == [
        "method/old"]
    assert [r["id"] for r in server.cad_find(filters=server.generic.FindFilters(stage="detail", tag="t"))["items"]] \
        == ["method/draft"]
    assert server.cad_run("method/old", {"value": 1})["error"]["code"] == "POLICY_DENIED"


def test_full_catalog_only_grows_through_the_library():
    legacy = set(LEGACY.read_text(encoding="utf-8").split())
    names = {t.name for t in anyio.run(server.mcp.list_tools)}
    assert names - legacy - GENERIC - DESIGN == set(), "新能力请登记到能力库（src/cadmcp/registry），不要新增 MCP 工具"
    assert legacy | GENERIC | DESIGN == names, "旧工具不得删除或改名"


def test_core_catalog_is_small():
    tools = anyio.run(core_server().list_tools)
    assert {t.name for t in tools} == CORE and GENERIC <= CORE and len(tools) <= 40
    size = sum(len(json.dumps(dict(name=t.name, description=t.description, input_schema=t.input_schema),
                              ensure_ascii=False)) for t in tools)
    assert size <= 60_000, size
    by_name = {t.name: t for t in tools}
    for name in ("cad_build_part", "cad_build_assembly", "cad_build_drawing"):
        spec = by_name[name].input_schema["properties"]["spec"]
        assert spec["type"] == "object" and "cad_describe('data/" in spec["description"]
    full = {t.name: t for t in anyio.run(server.mcp.list_tools)}
    assert "properties" not in by_name["cad_build_part"].input_schema["properties"]["spec"]
    assert full["cad_build_part"].input_schema != by_name["cad_build_part"].input_schema


@pytest.mark.parametrize("name,arguments", [
    ("cad_build_part", {"spec": {"name": "x", "typo": 1}}),
    ("cad_build_part", {"spec": "not an object"}),
    ("cad_build_part", {}),
    ("cad_build_assembly", {"spec": {"name": "x", "components": 3}}),
    ("cad_build_drawing", {"spec": {"model": "x", "sheet": "A9"}}),
])
def test_slim_schema_keeps_full_validation(name, arguments):
    def failure(target):
        with pytest.raises(Exception) as caught:
            anyio.run(target.call_tool, name, arguments)
        return type(caught.value).__name__, str(caught.value)

    assert failure(core_server()) == failure(server.mcp)


async def _exercise(session):
    await session.initialize()
    assert {t.name for t in (await session.list_tools()).tools} == CORE
    found = await session.call_tool("cad_find", {"query": "螺栓校核"})
    assert "method/calc-bolt" in found.content[0].text
    ran = await session.call_tool("cad_run", {"id": "method/calc-bolt",
                                              "input": {"size": "M6", "count": 4, "shear_N": 500}})
    assert json.loads(ran.content[0].text)["result"]["result"]["pass"] is True


def test_core_over_stdio(tmp_path):
    import sys

    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    async def main():
        params = StdioServerParameters(command=sys.executable, env=flow.server_env(), args=[
            "-m", "cadmcp.cli", "serve", "--stdio", "--tool-profile", "core", "--workspace", str(tmp_path)])
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await _exercise(session)

    anyio.run(main)


def test_core_over_http_keeps_rest_complete():
    import httpx
    import uvicorn
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    from cadmcp.gateway.http_auth import build_http_app

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    app = build_http_app(core_server(), "127.0.0.1", None, [], rest_server=server.mcp)
    web = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=web.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 30
        while not web.started:
            assert time.monotonic() < deadline and thread.is_alive()
            time.sleep(0.02)

        async def main():
            async with streamable_http_client(f"http://127.0.0.1:{port}/mcp") as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await _exercise(session)

        anyio.run(main)
        listed = httpx.get(f"http://127.0.0.1:{port}/v1/tools", timeout=60, trust_env=False).json()["tools"]
        assert len(listed) == len(LEGACY.read_text(encoding="utf-8").split()) + len(GENERIC | DESIGN)
    finally:
        web.should_exit = True
        thread.join(10)


def test_cli_core_profile_allows_http(monkeypatch, capsys):
    from cadmcp import cli

    with pytest.raises(SystemExit):
        cli.main(["serve", "--tool-profile", "core", "--extra-tool", "cad_calc"])
    assert "--extra-tool requires" in capsys.readouterr().err
    served = {}
    monkeypatch.setattr("uvicorn.run", lambda app, **kw: served.update(app=app))
    monkeypatch.setattr("cadmcp.licensing.require", lambda: None)
    assert cli.main(["serve", "--tool-profile", "core", "--http", "127.0.0.1:8765"]) == 0
    assert served
