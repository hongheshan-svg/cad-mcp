"""同一台电脑只允许一个进程驱动真实 CAD：先到者持有文件锁，后来者的真实目标标为不可用并提示改连托盘服务。"""
import socket
import subprocess
import sys
import textwrap
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest
import yaml

from cadmcp.adapters.mock import MockAdapter
from cadmcp.desktop import core
from cadmcp.gateway import cad_owner, server, service


def _child(cfg_dir, node, code):
    return subprocess.run([sys.executable, "-X", "utf8", "-c", textwrap.dedent(f"""
        import cadmcp.licensing as L
        from pathlib import Path
        L.config_dir = lambda: Path({str(cfg_dir)!r})
        from cadmcp.gateway.service import CadService
        svc = CadService.from_config({str(node)!r}, owner=("stdio", ""))
        {code}
    """)], capture_output=True, encoding="utf-8", timeout=60)


def test_second_process_loses_real_targets(tmp_path, monkeypatch):
    monkeypatch.setattr("cadmcp.licensing.config_dir", lambda: tmp_path)
    node = tmp_path / "node.yaml"
    node.write_text(yaml.safe_dump({"workers": [
        {"id": "sw", "adapter": "solidworks", "version": "2024"},
        {"id": "mock", "adapter": "mock", "cad": "creo", "version": "10.0"}]}), encoding="utf-8")
    try:
        assert cad_owner.acquire("tray", "http://127.0.0.1:8765/mcp")
        assert cad_owner.acquire("tray", "http://127.0.0.1:8765/mcp")  # 幂等
        r = _child(tmp_path, node, "print(sorted(svc.targets)); print(svc.target_errors['sw'])")
        out = r.stdout.splitlines()
        assert out[0] == "['mock']", r.stderr
        assert "托盘程序" in out[1] and "http://127.0.0.1:8765/mcp/<令牌>" in out[1]
    finally:
        cad_owner.release()
    r = _child(tmp_path, node, "import cadmcp.gateway.cad_owner as o; print(o._held is not None, sorted(svc.target_errors))")
    assert r.stdout.startswith("True"), r.stderr  # 释放后：后来者拿到所有权（目标是否连得上另说）


def test_mock_only_does_not_take_ownership(tmp_path, monkeypatch):
    monkeypatch.setattr("cadmcp.licensing.config_dir", lambda: tmp_path)
    from cadmcp.gateway.service import CadService
    CadService.from_config(None)
    assert cad_owner._held is None and not (tmp_path / "cad-owner.lock").exists()


# ---------- 托盘“停止服务”后释放占用 ----------
@pytest.fixture
def tray(monkeypatch, tmp_path):
    """配了 SolidWorks 的托盘服务。gate 清掉后，连接 CAD 的那次调用会卡住。"""
    monkeypatch.setattr("cadmcp.licensing.config_dir", lambda: tmp_path)
    monkeypatch.setattr(core, "config_dir", lambda: tmp_path)
    state = SimpleNamespace(gate=threading.Event(), entered=threading.Event(), closed=[])
    state.gate.set()

    class Adapter(MockAdapter):
        def close_all(self):
            state.closed.append(True)

    def make(cfg, **kw):
        state.entered.set()
        assert state.gate.wait(30)
        return Adapter("solidworks", "2024")

    monkeypatch.setattr(service, "make_adapter", make)
    node = tmp_path / "node.yaml"
    node.write_text(yaml.safe_dump({"workers": [{"id": "sw", "adapter": "solidworks", "version": "2024"}]}),
                    encoding="utf-8")
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        port = so.getsockname()[1]
    state.settings = core.Settings(port=port, node_config=str(node), workspace=str(tmp_path / "ws"))
    state.service = core.ServiceThread(state.settings)
    yield state
    state.gate.set()
    state.service.stop(30)
    cad_owner.release()


def _run(state):
    state.service.start()
    for _ in range(600):
        if state.service.running or state.service.error:
            break
        time.sleep(0.05)
    assert state.service.running, state.service.error


def _locked():
    """另开一个句柄试锁：拿不到说明 CAD 仍被占用。"""
    with open(cad_owner.lock_path(), "a+", encoding="utf-8") as f:
        return not cad_owner._try_lock(f)


@contextmanager
def _client(state):
    """按 Streamable HTTP 握手好的 MCP 客户端。"""
    url = core.local_url(state.settings)
    with httpx.Client(headers={"Accept": "application/json, text/event-stream"}, timeout=30) as client:
        first = client.post(url, json=dict(jsonrpc="2.0", id=1, method="initialize", params=dict(
            protocolVersion="2025-06-18", capabilities={}, clientInfo=dict(name="t", version="0"))))
        client.headers["mcp-session-id"] = first.headers["mcp-session-id"]
        client.post(url, json=dict(jsonrpc="2.0", method="notifications/initialized"))
        yield client, url


def test_tray_stop_releases_ownership_and_restart_takes_it_again(tray):
    for _ in range(2):
        _run(tray)
        assert cad_owner.held_here() and _locked()
        assert server.cad_change_begin("P")["ok"]  # 已连上 CAD
        tray.service.stop(30)
        assert not cad_owner.held_here() and not _locked()
    assert not tray.closed  # 停止服务不关用户在 CAD 里的文档


def test_tray_stop_during_a_cad_call_releases_only_after_it_returns(tray):
    _run(tray)
    tray.gate.clear()
    replies = []
    with _client(tray) as (client, url):
        def call():
            replies.append(client.post(url, json=dict(jsonrpc="2.0", id=2, method="tools/call", params=dict(
                name="cad_change_begin", arguments={"project": "P"}))).text)

        caller = threading.Thread(target=call, daemon=True)
        caller.start()
        assert tray.entered.wait(30)
        tray.service.stop(4.5)  # 比关长连接的 3 秒长：调用没返回时既不能放占用，也不能掐掉客户端
        assert cad_owner.held_here() and _locked()
        tray.service.start()  # 旧服务没结束前不另起一个
        assert cad_owner.held_here() and caller.is_alive()
        tray.gate.set()
        caller.join(30)
    tray.service.stop(30)
    assert '"result"' in replies[0] and "change_id" in replies[0] and not _locked()


def test_tray_stop_finishes_while_a_client_stream_is_open(tray):
    _run(tray)
    opened = threading.Event()
    with _client(tray) as (client, url):
        def listen():  # 常驻的服务器推送流，Claude Code 等客户端会一直挂着
            try:
                with client.stream("GET", url) as stream:
                    opened.set()
                    for _ in stream.iter_bytes():
                        pass
            except httpx.HTTPError:
                pass

        threading.Thread(target=listen, daemon=True).start()
        assert opened.wait(30)
        tray.service.stop(15)
        assert not tray.service.running and not _locked()


def test_tray_startup_failure_releases_ownership(tray):
    with socket.socket() as busy:  # 端口被占：CadService 已建好（已取得占用），uvicorn 绑定失败退出
        busy.bind(("127.0.0.1", tray.settings.port))
        busy.listen()
        tray.service.start()
        tray.service._thread.join(30)
    assert tray.service.error and not cad_owner.held_here() and not _locked()


def test_tray_stop_releases_com_on_its_thread_before_giving_up_ownership(tray, monkeypatch):
    order = []

    class Proxy:
        def __del__(self):
            order.append(("com", threading.current_thread().name))

    class Adapter(MockAdapter):
        def __init__(self):
            super().__init__("solidworks", "2024")
            self.sw = Proxy()

        def release(self):
            self.sw = None

    release = cad_owner.release
    monkeypatch.setattr(service, "make_adapter", lambda cfg, **kw: Adapter())
    monkeypatch.setattr(cad_owner, "release", lambda: (order.append(("lock", "")), release()))
    _run(tray)
    assert server.cad_change_begin("P")["ok"]
    held = tray.service.cad  # 界面读状态时拿着的引用
    tray.service.stop(30)
    assert held is not None and [o[0] for o in order] == ["com", "lock"]
    assert order[0][1].startswith("cadmcp-service")


@pytest.mark.parametrize("kind", ["call", "job"])
def test_tray_stop_drops_queued_work_but_finishes_the_running_call(tray, kind):
    _run(tray)
    tray.gate.clear()
    replies, ran = {}, []

    def call(client, url, n, project):
        replies[project] = client.post(url, json=dict(jsonrpc="2.0", id=n, method="tools/call", params=dict(
            name="cad_change_begin", arguments={"project": project}))).text

    with _client(tray) as (client, url):
        running = threading.Thread(target=call, args=(client, url, 2, "P"), daemon=True)
        running.start()
        assert tray.entered.wait(30)
        if kind == "call":
            queued = threading.Thread(target=call, args=(client, url, 3, "Q"), daemon=True)
            queued.start()
        else:
            job = server._submit_job("cad_export", {}, lambda: ran.append(True) or {"ok": True})
        for _ in range(600):
            if server._service_thread._work_queue.qsize():
                break
            time.sleep(0.05)
        assert server._service_thread._work_queue.qsize() == 1
        cad = tray.service.cad
        tray.service.stop(0.5)
        assert running.is_alive() and cad_owner.held_here()  # 正在执行的不打断
        tray.gate.set()
        running.join(30)
        if kind == "call":
            queued.join(30)
    tray.service.stop(30)
    assert "change_id" in replies["P"] and [s.project for s in cad.sessions.values()] == ["P"] and not _locked()
    if kind == "call":
        assert "服务已停止" in replies["Q"] and "change_id" not in replies["Q"]
    else:
        result = server._jobs.wait(job["job_id"], 30)
        assert not ran and "服务已停止" in str(result)
