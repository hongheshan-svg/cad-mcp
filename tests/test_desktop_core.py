"""托盘程序中与界面无关的部分：设置读写、各客户端接入配置、后台服务线程启停（不需要 PySide6）。"""
import json
import socket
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
    assert c["Claude Code"].startswith("claude mcp add cad") and "CADMCP_NODE_CONFIG=" in c["Claude Code"]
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
    assert len(names) == 40 if profile == "core" else len(names) > 200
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
