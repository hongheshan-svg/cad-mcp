"""托盘程序中与界面无关的部分：设置读写、各客户端接入配置、后台服务线程启停（不需要 PySide6）。"""
import json
import asyncio
import socket
import threading
import time
import tomllib

import httpx
import pytest

from cadmcp import projects
from cadmcp.desktop import core


@pytest.fixture()
def cfgdir(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "config_dir", lambda: tmp_path)
    return tmp_path


def test_settings_roundtrip(cfgdir):
    s = core.Settings.load()
    assert (cfgdir / "settings.json").is_file() and len(s.token) >= 40
    s.port, s.public_host = 9100, "cad.example.com"
    s.save()
    t = core.Settings.load()
    assert (t.port, t.public_host, t.token) == (9100, "cad.example.com", s.token)


def test_client_configs_parse(cfgdir):
    s = core.Settings(node_config="D:/cadmcp/node.yaml", client_mode="stdio")
    c = core.client_configs(s)
    assert "claude mcp remove cad" in c["Claude Code"] and c["Claude Code"].splitlines()[-1].startswith("claude mcp add cad") and "CADMCP_NODE_CONFIG=" in c["Claude Code"]
    codex = tomllib.loads(c["Codex"])["mcp_servers"]["cad"]
    assert codex["args"][-4:] == ["serve", "--stdio", "--tool-profile", "core"] and codex["env"]["CADMCP_NODE_CONFIG"] == "D:/cadmcp/node.yaml"
    anti = json.loads(c["Antigravity"].split("\n", 1)[1])["mcpServers"]["cad"]
    assert anti["timeoutSeconds"] >= 300 and anti["args"][-1] == "core"
    assert "公网 HTTPS" in c["ChatGPT"]
    s.public_host = "cad.example.com"
    assert f"https://cad.example.com/mcp/{s.token}" in core.client_configs(s)["ChatGPT"]


def test_service_thread_start_stop(cfgdir, tmp_path):
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        port = so.getsockname()[1]
    s = core.Settings(port=port, workspace=str(tmp_path / "ws"))
    svc = core.ServiceThread(s)
    wait_running(svc)
    assert httpx.post(f"http://127.0.0.1:{port}/mcp", json={}).status_code == 401
    svc.stop()
    assert not svc.running


def wait_running(svc):
    svc.start()
    for _ in range(600):
        if svc.running or svc.error:
            break
        time.sleep(0.05)
    assert svc.running, svc.error


def list_tools(url):
    """直接收发 JSON-RPC：完整目录的 tools/list 超过 Python MCP 客户端 1 MiB 的单条事件上限。"""
    headers = {"Accept": "application/json, text/event-stream"}

    def reply(response):
        response.raise_for_status()
        if "event-stream" not in response.headers["content-type"]:
            return response.json()
        return next(json.loads(line[5:]) for line in response.text.splitlines()
                    if line.startswith("data:") and '"result"' in line)

    with httpx.Client(headers=headers, timeout=60) as client:
        first = client.post(url, json=dict(jsonrpc="2.0", id=1, method="initialize", params=dict(
            protocolVersion="2025-06-18", capabilities={}, clientInfo=dict(name="t", version="0"))))
        reply(first)
        if session := first.headers.get("mcp-session-id"):
            client.headers["mcp-session-id"] = session
        client.post(url, json=dict(jsonrpc="2.0", method="notifications/initialized"))
        return [t["name"] for t in reply(client.post(url, json=dict(jsonrpc="2.0", id=2, method="tools/list")))["result"]["tools"]]


@pytest.mark.parametrize("profile", ["core", "full"])
def test_tray_service_exposes_the_selected_tool_profile(cfgdir, tmp_path, profile):
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        port = so.getsockname()[1]
    s = core.Settings(port=port, workspace=str(tmp_path / "ws"), tool_profile=profile)
    assert core.Settings().tool_profile == "core"
    projects.mount([])  # 模拟先以 core 运行过，再切换目录
    svc = core.ServiceThread(s)
    try:
        wait_running(svc)
        names = list_tools(core.local_url(s))
        assert projects._mounted == (frozenset() if profile == "core" else None)
    finally:
        svc.stop(30)
    from cadmcp.gateway import server
    assert len(names) == (40 if profile == "core" else len(asyncio.run(server.mcp.list_tools())))
    assert ("cad_select_target" in names) == (profile == "full")

def test_http_client_configs(cfgdir):
    """Windows 默认：各客户端连托盘程序的本机服务（令牌在路径里），共用一个 CAD 会话。"""
    s = core.Settings(port=8765, client_mode="http")
    url = f"http://127.0.0.1:8765/mcp/{s.token}"
    c = core.client_configs(s)
    assert c["Claude Code"].splitlines()[-1] == f"claude mcp add --transport http --scope user cad {url}"
    assert tomllib.loads(c["Codex"])["mcp_servers"]["cad"]["url"] == url
    assert json.loads(c["Antigravity"].split("\n", 1)[1])["mcpServers"]["cad"]["serverUrl"] == url
    assert "公网 HTTPS" in c["ChatGPT"]


def test_default_client_mode_by_platform(cfgdir, monkeypatch):
    import sys
    assert core.Settings().client_mode == ("http" if sys.platform == "win32" else "stdio")


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "gbk"])
def test_settings_saved_by_notepad_keep_the_token(cfgdir, encoding):
    s = core.Settings(port=9100, workspace="D:/设计 图纸")
    s.save()
    path = cfgdir / "settings.json"
    path.write_bytes(path.read_text(encoding="utf-8").encode(encoding))
    assert core.Settings.load() == s


def test_broken_settings_are_kept_and_single_bad_field_is_ignored(cfgdir):
    path = cfgdir / "settings.json"
    path.write_text('{"port": "abc", "token": "keep-me"}', encoding="utf-8")
    s = core.Settings.load()
    assert (s.port, s.token) == (8765, "keep-me")
    path.write_text('{"port": 91', encoding="utf-8")
    core.Settings.load()
    assert (cfgdir / "settings.bad.json").read_text(encoding="utf-8") == '{"port": 91'


@pytest.mark.parametrize("text", ["cad.example.com", " https://cad.example.com/ ", "https://cad.example.com/mcp/x"])
def test_public_host_accepts_a_pasted_address(text):
    assert core.clean_host(text) == "cad.example.com"


def test_occupied_port_is_explained(cfgdir, tmp_path):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        svc = core.ServiceThread(core.Settings(port=port, workspace=str(tmp_path / "ws")))
        svc.start()
        svc._thread.join(60)
    assert f"端口 {port}" in svc.error and "设置" in svc.error


def test_start_while_stopping_waits_for_the_cad_call(cfgdir, tmp_path):
    from cadmcp.gateway import server

    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        port = so.getsockname()[1]
    svc = core.ServiceThread(core.Settings(port=port, workspace=str(tmp_path / "ws")))
    wait_running(svc)
    release = threading.Event()
    call = threading.Thread(target=lambda: server._run_on_service_thread(lambda: release.wait(60)))
    call.start()
    try:
        time.sleep(0.2)
        svc.stop(0.1)
        assert svc.stopping and not svc.running
        svc.start()
        svc.poll()
        assert svc.stopping  # CAD 调用没结束，旧服务还在
        release.set()
        call.join(30)
        svc._thread.join(30)
        svc.poll()
        for _ in range(600):
            if svc.running or svc.error:
                break
            time.sleep(0.05)
        assert svc.running, svc.error
    finally:
        release.set()
        svc.stop(30)


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "gbk"])
def test_node_and_policy_files_saved_by_notepad_are_read(tmp_path, encoding):
    from cadmcp.gateway.service import CadService

    policy, node = tmp_path / "policy.yaml", tmp_path / "node.yaml"
    policy.write_bytes(f"# 策略\nread_allow:\n  - '{tmp_path.as_posix()}/图库'\n".encode(encoding))
    node.write_bytes((f"# 节点\npolicy: '{policy.as_posix()}'\nworkspace_root: '{(tmp_path / 'ws').as_posix()}'\n"
                      "workers:\n  - { id: m, adapter: mock, cad: solidworks, version: '2024' }\n").encode(encoding))
    service = CadService.from_config(str(node))
    assert list(service.workers) == ["m"]
