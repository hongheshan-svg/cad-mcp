"""设计项目：对象、检查、展开、署名审批和五个 MCP 工具。"""
import copy
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import anyio
import pytest

import design_flow as flow  # noqa: E402

from cadmcp.design import approval  # noqa: E402
from cadmcp.design.store import Project  # noqa: E402
from cadmcp.errors import CadError  # noqa: E402
from cadmcp.gateway import server  # noqa: E402
from cadmcp.gateway.service import CadService  # noqa: E402
from cadmcp.gateway.tool_profile import CORE, DESIGN, core_server  # noqa: E402
from cadmcp.registry import catalog, modules  # noqa: E402

HERE = Path(__file__).parent


@pytest.fixture(autouse=True)
def templates(tmp_path):
    flow.write_module(tmp_path / "templates")
    modules.configure_roots([modules.ModuleRoot(tmp_path / "templates")])
    catalog.use(None)
    yield tmp_path / "templates"
    modules.configure_roots()
    catalog.use(None)


def make_policy(tmp):
    path = tmp / "policy.yaml"
    path.write_text(json.dumps({"read_allow": [str(tmp / "in")]}), encoding="utf-8")
    (tmp / "in").mkdir(exist_ok=True)
    return path


@pytest.fixture
def env(tmp_path, monkeypatch):
    service = CadService.from_config(None, str(make_policy(tmp_path)), str(tmp_path / "ws"))
    monkeypatch.setattr(server, "_svc", service)
    return tmp_path


def call(name, arguments):
    tool = server.mcp._tool_manager.get_tool(name)
    return getattr(server, name)(**tool.fn_metadata.validate_arguments(arguments))


def started(tmp, req=None):
    assert call("cad_project_begin", dict(project="Demo", files=flow.inputs(tmp / "in")))["ok"]
    out = put("requirements", req or flow.requirements())
    assert out["ok"], out


def put(kind, value, base=None):
    return call("cad_project_put", dict(project="Demo", kind=kind, value=value, base_digest=base))


def digest_of(kind):
    return call("cad_project_get", dict(project="Demo", part=kind))["digest"]


def project(tmp):
    return Project.open(tmp / "design", "Demo")


def ready(tmp, concept=None, stations=None):
    started(tmp)
    assert flow.approve(tmp / "ws", "Demo", "requirements") == 0
    assert put("stations", stations or flow.stations())["ok"]
    assert put("concept", concept or flow.concept())["ok"]


def findings(code=None):
    rows = call("cad_project_check", {"project": "Demo"})["findings"]
    return [f for f in rows if code in (None, f["code"])]


def gates():
    return {k: v["status"] for k, v in call("cad_project_get", {"project": "Demo"})["gates"].items()}


def test_end_to_end(env):
    flow.needs_geometry()
    out = flow.run(call, env / "in", env / "ws")
    codes = {f["code"] for f in out["checked"]["findings"]}
    assert {"datum_pose_unchecked", "assembly_pose_unchecked", "takt_assumption"} <= codes
    assert {"assumed_value", "draft_entry", "single_candidate"} <= {f["code"] for f in out["checked"]["exceptions"]}
    for f in out["checked"]["findings"]:
        assert f["level"] in ("error", "warning", "pending") and f["path"] and f["fix"]
    steps = out["expanded"]["requests"][0]["steps"]
    assert "试算" not in json.dumps(steps, ensure_ascii=False)
    assert {s["spec"]["kind"] for s in steps} == {"part", "assembly", "drawing"}
    rows = [row for batch in out["built"] for row in batch["steps"]]
    assert len(rows) == len(steps) and not out["built"][0]["dry_run"]
    assert [p.name for p in (env / "design" / "Demo" / "history").glob("concept-*.json")] == ["concept-00001.json"]


def test_trial_expand_is_marked_and_buildable(env):
    ready(env)
    out = call("cad_project_expand", dict(project="Demo", trial=True, instance="Frame"))
    assert out["ok"] and out["trial"] and [i["id"] for i in out["instances"]] == ["Frame"]
    drawings = [s["spec"] for s in out["requests"][0]["steps"] if s["spec"]["kind"] == "drawing"]
    assert drawings and all("试算，未经审批" in d["notes"] and d["title_block"]["revision"] == "TRIAL"
                            for d in drawings)
    change = call("cad_change_begin", {"project": "Demo"})["change_id"]
    built = call("cad_build_checked", {"request": dict(out["requests"][0], change_id=change, dry_run=False)})
    assert built["ok"], built


def test_custom_instance(env):
    concept = flow.concept()
    plate = dict(name="Cu_Plate", part_no="Cu-01", title="板", material="45#",
                 base=dict(type="extrude", thickness=10, profile=dict(shape="rect", width=80, height=50)))
    concept["instances"][1] = dict(
        id="Locate", template="custom", serves=[dict(process="P2", function="locate")], reason="无合适模板",
        custom=dict(note="异形定位", parts=[plate], drawings=[dict(model="Cu_Plate")],
                    assembly=dict(name="Cu_Asm", part_no="Cu-00", title="组件", components=[dict(id="plate", source="part:Cu_Plate")]),
                    ports=[dict(name="base_face", kind="mounting", ref="plate.MP_Bottom", description="底面")]))
    ready(env, concept)
    assert findings("custom_mechanism") and not [f for f in findings() if f["level"] == "error"]
    out = call("cad_project_expand", dict(project="Demo", trial=True, instance="Locate"))
    notes = [s["spec"] for s in out["requests"][0]["steps"] if s["spec"]["kind"] == "drawing"][0]["notes"]
    assert "本机构未经模板校核" in notes


def drop_instance(concept):
    del concept["instances"][1]
    concept["interfaces"] = []


def inapplicable(concept):
    concept["instances"][1]["inputs"]["pin_pitch_mm"]["value"] = 20


def bad_port(concept):
    concept["interfaces"][0]["a"] = "Frame.nothing"


def bad_reference(concept):
    concept["instances"][0]["references"] = ["card/none"]


def bad_function(concept):
    concept["instances"][0]["serves"][0]["function"] = "push"


@pytest.mark.parametrize("change,code", [
    (drop_instance, "function_uncovered"), (inapplicable, "not_applicable"), (bad_port, "port_missing"),
    (bad_reference, "entry_unavailable"), (bad_function, "function_not_required")])
def test_concept_errors_block_signing(env, change, code, capsys):
    concept = flow.concept()
    change(concept)
    ready(env, concept)
    assert findings(code)
    assert flow.approve(env / "ws", "Demo", "concept") == 1
    assert "CHECKS_NOT_PASSED" in capsys.readouterr().out and gates()["concept"] == "unsigned"


def test_retired_template(env, templates):
    ready(env)
    flow.write_module(templates, status="retired")
    assert findings("entry_unavailable")


def test_unknown_condition_is_pending(env, templates):
    path = templates / "temp-pin-plate" / "module.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace('"pin_pitch_mm >= 30"', '"mass_kg < 5"'),
                    encoding="utf-8")
    ready(env)
    assert [f["level"] for f in findings("applicability_unknown")] == ["pending"]
    assert findings("expand_failed")


def reversed_stations():
    out = flow.stations()
    out["stations"].reverse()
    return out


def over_takt():
    out = flow.stations()
    out["stations"][0]["processes"][0]["time"]["value"] = 31
    return out


def unassigned():
    out = flow.stations()
    del out["stations"][1]
    return out


@pytest.mark.parametrize("make,code", [(reversed_stations, "order_reversed"), (over_takt, "takt_exceeded"),
                                       (unassigned, "process_unassigned")])
def test_station_errors(env, make, code):
    ready(env, stations=make())
    assert [f["level"] for f in findings(code)] == ["error"]


@pytest.mark.parametrize("change,code", [
    (lambda r: r["processes"][0].update(after=["P2"]), "process_cycle"),
    (lambda r: r["processes"][0].update(after=["P9"]), "prerequisite_missing"),
    (lambda r: r["processes"][0].update(anchors=["F2#P99"]), "anchor_missing"),
    (lambda r: r.update(open_items=[dict(id="Q1", question="工件是否带油", affects=["P2"])]), "open_item"),
])
def test_requirement_problems_block_signing(env, change, code, capsys):
    req = flow.requirements()
    change(req)
    started(env, req)
    assert findings(code)
    assert flow.approve(env / "ws", "Demo", "requirements") == 1
    assert gates()["requirements"] == "unsigned"
    capsys.readouterr()


def test_upstream_change_voids_signatures(env):
    ready(env)
    assert flow.approve(env / "ws", "Demo", "concept") == 0
    req = flow.requirements()
    req["takt"]["value"] = 25
    assert put("requirements", req, digest_of("requirements"))["ok"]
    assert gates() == {"requirements": "invalid", "concept": "invalid", "drawings": "unsigned"}
    state = call("cad_project_get", {"project": "Demo"})
    assert state["objects"]["stations"]["stale"] and state["objects"]["concept"]["stale"]
    assert call("cad_project_expand", {"project": "Demo"})["error"]["code"] == "POLICY_DENIED"
    assert put("concept", flow.concept(), digest_of("concept"))["error"]["code"] == "CHECKS_NOT_PASSED"
    assert len(list((env / "design" / "Demo" / "history").glob("requirements-*.json"))) == 2


def test_changed_input_file_and_reread(env):
    ready(env)
    assert flow.approve(env / "ws", "Demo", "concept") == 0
    files = [{"path": str(env / "in" / n)} for n in ("product.step", "process.txt")]
    assert call("cad_project_begin", dict(project="Demo", files=files))["error"]["code"] == "SPEC_INVALID"
    (env / "in" / "process.txt").write_text(flow.PROCESS_TEXT + "新增一行\n", encoding="utf-8")
    assert findings("stale") and gates()["requirements"] == "invalid"
    assert call("cad_project_begin", dict(project="Demo", files=files))["reread"]
    assert call("cad_project_get", {"project": "Demo"})["objects"]["requirements"]["stale"]


def test_template_change_voids_concept_signature(env, templates):
    ready(env)
    assert flow.approve(env / "ws", "Demo", "concept") == 0
    path = templates / "temp-pin-plate" / "plate.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("thickness: 12", "thickness: 14"), encoding="utf-8")
    assert gates() == {"requirements": "valid", "concept": "invalid", "drawings": "unsigned"}


def test_put_is_strict_and_guards_overwrite(env):
    started(env)
    current = digest_of("requirements")
    for base in (None, "0" * 64):
        out = put("requirements", flow.requirements(), base)
        assert out["error"]["details"]["current_digest"] == current
    for extra in ("approved_by", "approval", "status"):
        out = put("requirements", {**flow.requirements(), extra: "张工"}, current)
        assert [e["loc"] for e in out["error"]["details"]["errors"]] == [extra]
    bad = flow.requirements()
    del bad["takt"]["anchor"]
    assert put("requirements", bad, current)["error"]["details"]["errors"][0]["loc"] == "takt"
    with pytest.raises(Exception):
        call("cad_project_put", dict(project="Demo", kind="approval-concept", value={}))


def test_terminal_and_confirmation_are_required(env, monkeypatch, capsys):
    started(env)
    done = subprocess.run([sys.executable, "-m", "cadmcp.cli", "design", "approve", "Demo", "requirements",
                           "--by", "张工", "--workspace", str(env / "ws")],
                          input="x\n", capture_output=True, text=True, encoding="utf-8",
                          env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    assert done.returncode == 1 and "POLICY_DENIED" in done.stdout and "交互终端" in done.stdout
    assert flow.approve(env / "ws", "Demo", "requirements", answer="y") == 1
    assert flow.approve(env / "ws", "Demo", "requirements", by="AI") == 1
    assert flow.approve(env / "ws", "Demo", "drawings") == 1
    assert "还没有图纸签审包" in capsys.readouterr().out
    with pytest.raises(CadError, match="交互终端"):
        approval.sign(project(env), "requirements", "张工")
    assert gates()["requirements"] == "unsigned"


def test_no_signing_tool_or_route(env):
    names = {t.name for t in anyio.run(server.mcp.list_tools)}
    assert not [n for n in names if n.startswith("cad_project") and n not in DESIGN]
    assert DESIGN <= CORE
    tools = {t.name: t for t in anyio.run(core_server().list_tools)}
    assert {n for n in DESIGN if not tools[n].annotations.read_only_hint} == {
        "cad_project_begin", "cad_project_put", "cad_project_expand"}
    assert not any(tools[n].annotations.destructive_hint for n in DESIGN)
    assert tools["cad_project_put"].input_schema["properties"]["value"]["type"] == "object"


@pytest.mark.parametrize("name", ["..", "../x", "a/b", "a\\b", ".hidden", "CON", "x" * 65, ""])
def test_project_name_traversal(env, name):
    out = call("cad_project_begin", dict(project=name, files=flow.inputs(env / "in")))
    assert out["error"]["code"] == "SPEC_INVALID" and not (env / "design").exists()


def test_input_paths_and_formats(env):
    outside = env / "secret.txt"
    outside.write_text("x", encoding="utf-8")
    link = env / "in" / "link.txt"
    link.symlink_to(outside)
    for path, code in ((outside, "POLICY_DENIED"), (link, "POLICY_DENIED"), ("relative.txt", "SPEC_INVALID")):
        assert call("cad_project_begin", dict(project="P", files=[{"path": str(path)}]))["error"]["code"] == code
    (env / "in" / "drawing.sldprt").write_bytes(b"\x00binary")
    (env / "in" / "broken.pptx").write_bytes(b"not a zip")
    out = call("cad_project_begin", dict(project="P", files=[
        {"path": str(env / "in" / "drawing.sldprt"), "role": "product"}, {"path": str(env / "in" / "broken.pptx")}]))
    assert [f["read_status"] for f in out["files"]] == ["unread", "unread"] and all(f["reason"] for f in out["files"])
    assert call("cad_project_begin", dict(project="p", files=flow.inputs(env / "in")))["error"]["code"] == "SPEC_INVALID"


def test_missing_ocp_is_reported(env, monkeypatch):
    files = flow.inputs(env / "in")
    monkeypatch.setitem(sys.modules, "OCP.Bnd", None)
    out = call("cad_project_begin", dict(project="P", files=files))
    assert out["files"][0]["read_status"] == "partial" and "OCP" in out["files"][0]["reason"]
    assert "solids" not in out["files"][0]["facts"]


def test_design_package_has_no_adapter_imports():
    code = ("import sys; import cadmcp.design.check, cadmcp.design.approval, cadmcp.design.suggest;"
            "print([m for m in sys.modules if m.startswith('cadmcp.adapters')])")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


def serve_http():
    import uvicorn

    from cadmcp.gateway.http_auth import build_http_app

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    app = build_http_app(core_server(), "127.0.0.1", None, [], rest_server=server.mcp)
    web = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=web.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not web.started:
        assert time.monotonic() < deadline and thread.is_alive()
        time.sleep(0.02)
    return web, thread, f"http://127.0.0.1:{port}/mcp"


@pytest.mark.parametrize("transport", ["stdio", "http", "stdio-without-packs"])
def test_dumb_client(tmp_path, monkeypatch, transport):
    """只经 MCP 客户端调用 core 目录里的工具；审批由模拟的工程师在命令行完成。"""
    flow.needs_geometry()
    from anyio.from_thread import start_blocking_portal
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client
    from mcp.client.streamable_http import streamable_http_client

    policy, web = make_policy(tmp_path), None
    if transport.startswith("stdio"):
        entry = ["-m", "cadmcp.cli"] if transport == "stdio" else \
            ["-c", flow.NO_PACKS + "from cadmcp.cli import main; main(sys.argv[1:])"]
        connect = stdio_client(StdioServerParameters(command=sys.executable, env=flow.server_env(), args=[
            *entry, "serve", "--stdio", "--tool-profile", "core", "--workspace", str(tmp_path / "ws"),
            "--policy", str(policy)]))
    else:
        monkeypatch.setattr(server, "_svc", CadService.from_config(None, str(policy), str(tmp_path / "ws")))
        web, thread, url = serve_http()
        connect = streamable_http_client(url)
    try:
        with start_blocking_portal() as portal, portal.wrap_async_context_manager(connect) as streams:
            with portal.wrap_async_context_manager(ClientSession(streams[0], streams[1])) as session:
                portal.call(session.initialize)
                listed = {t.name for t in portal.call(session.list_tools).tools}

                def remote(name, arguments):
                    assert name in listed
                    return json.loads(portal.call(session.call_tool, name, arguments).content[0].text)

                second = "module/four-post-support"  # 服务进程看不到临时模板
                out = flow.run(remote, tmp_path / "in", tmp_path / "ws", second=second)
                assert listed == CORE and len(listed) == 40 and out["built"]
    finally:
        if web:
            web.should_exit = True
            thread.join(10)


def test_formal_build_can_be_committed(env):
    flow.needs_geometry()
    out = flow.run(call, env / "in", env / "ws")
    steps = out["expanded"]["requests"][0]["steps"]
    assert all((s["spec"].get("properties") or s["spec"]["title_block"])["CADMCP_DESIGN"].startswith("SIGNED:Demo:")
               for s in steps)
    assemblies = [s["spec"]["name"] for r in out["expanded"]["requests"] for s in r["steps"]
                  if s["spec"]["kind"] == "assembly"]
    assert assemblies and all(call("cad_check_interference", {"name": n})["ok"] for n in assemblies)
    refused = call("cad_change_commit", {"revision": "A"})
    assert not refused["ok"] and "图纸签署门" in refused["error"]["message"], refused
    package, = call("cad_prepare_review", {})["signoff"]
    assert package["project"] == "Demo" and not package["problems"], package
    assert "图纸签署门" in call("cad_change_commit", {"revision": "A"})["error"]["message"]
    assert flow.approve(env / "ws", "Demo", "drawings") == 0
    released = call("cad_change_commit", {"revision": "A"})
    assert released["ok"], released
    assert released["drawing_signoff"]["status"] == "signed"
    assert released["release_warnings"][0].startswith("干涉未检查，须人工确认")


def test_custom_instance_cannot_use_example_library_items():
    from cadmcp.design.expand import expand_instance
    from cadmcp.design.model import Instance
    from cadmcp.errors import CadError

    plate = dict(name="Cu_Plate", part_no="C-01", title="定位板", material="Q235",
                 base=dict(type="extrude", thickness=10, profile=dict(shape="rect", width=80, height=60)))
    custom = dict(note="异形定位", parts=[plate], assembly=dict(
        name="Cu_Asm", part_no="CU-00", title="定位组件", components=[dict(id="Cyl1", source="lib:CYL-SC32x50")],
        bom_extras=[dict(source="lib:SRV-60-400W", qty=1)]))
    instance = Instance.model_validate(dict(id="Locate", template="custom", reason="无合适模板",
                                            serves=[dict(process="P2", function="locate")], custom=custom))
    with pytest.raises(CadError) as err:
        expand_instance(instance)
    message = err.value.message
    assert "组件 Cyl1" in message and "改用 CYL-ISO32x50" in message
    assert "bom_extras[0]" in message and "没有指定替代件" in message


def test_core_descriptions_do_not_point_to_missing_tools():
    import re

    from cadmcp.gateway import server
    from cadmcp.gateway.tool_profile import core_server

    everything = {t.name for t in anyio.run(server.mcp.list_tools)}
    tools = anyio.run(core_server().list_tools)
    listed = {t.name for t in tools}
    for tool in tools:
        for line in (tool.description or "").splitlines():
            if set(re.findall(r"cad_[a-z_]+", line)) & everything - listed:
                assert "完整目录" in line, (tool.name, line)
