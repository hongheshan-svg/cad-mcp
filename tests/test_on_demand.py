"""桌面服务开机自启时只登记真实 CAD，首次使用才连接（不随开机打开 SolidWorks）。"""
import threading
import time

import pytest
import yaml

from cadmcp.adapters.mock import MockAdapter
from cadmcp.desktop import core
from cadmcp.errors import CadError, TARGET_BUSY, TARGET_UNAVAILABLE
from cadmcp.gateway import cad_owner, server, service


@pytest.fixture
def station(monkeypatch, tmp_path):
    """一台配了 SolidWorks 的电脑：calls 记下每次真正启动 CAD 时所在的线程。"""
    calls, failures = [], []

    def make(cfg, **kw):
        if cfg["adapter"] == "solidworks":
            calls.append(threading.get_ident())
            if failures:
                raise failures.pop()
        return MockAdapter("solidworks", "2024")

    monkeypatch.setattr(service, "make_adapter", make)
    monkeypatch.setattr(cad_owner, "acquire", lambda *a: True)
    cfg = tmp_path / "node.yaml"
    cfg.write_text(yaml.safe_dump({"node_id": "n1", "workers": [
        {"id": "sw2024", "adapter": "solidworks", "version": "2024", "drawing_frame_left_mm": 20},
        {"id": "preview", "adapter": "mock", "cad": "creo", "version": "10.0"}]}), encoding="utf-8")

    def create(on_demand=True):
        return service.CadService.from_config(str(cfg), None, str(tmp_path / "ws"), on_demand=on_demand)
    return create, calls, failures, cfg


def test_listing_and_selecting_do_not_start_cad(station):
    create, calls, _, _ = station
    svc = create()
    r = svc.list_targets()
    assert r["active"] == "sw2024" and [t["id"] for t in r["targets"]] == ["preview"]
    assert [(t["id"], t["status"]) for t in r["on_demand"]] == [("sw2024", "not_connected")]
    svc.select_target("preview")
    svc.select_target("sw2024")
    assert not calls


def test_first_use_connects_once_with_node_settings(station):
    create, calls, _, _ = station
    svc = create()
    assert svc.change_begin("P")["ok"]
    svc.capabilities()
    assert len(calls) == 1
    t = svc.targets["sw2024"]
    assert (t.node, t.drawing_frame_left_mm, t.part_drawing_frame_left_mm) == ("n1", 20.0, 20.0)
    r = svc.list_targets()
    assert "on_demand" not in r and {t["id"] for t in r["targets"]} == {"sw2024", "preview"}


def test_failed_start_is_reported_and_retried(station, caplog):
    caplog.set_level("INFO", logger="cadmcp")
    create, calls, failures, _ = station
    svc = create()
    failures.append(CadError(TARGET_UNAVAILABLE, "cannot start", hint="确认已授权"))
    with pytest.raises(CadError, match="cannot start"):
        svc.change_begin("P")
    assert not svc.sessions and "确认已授权" in svc.list_targets()["unavailable"]["sw2024"]
    assert svc.change_begin("P")["ok"] and len(calls) == 2
    assert "sw2024" not in svc.list_targets()["unavailable"]
    assert "已连接 sw2024" in caplog.text


def test_handshake_failure_goes_to_reconnect_instead_of_another_start(station, monkeypatch):
    create, calls, failures, _ = station
    svc = create()
    failures.append(CadError(TARGET_BUSY, "waiting", details={"stage": "rot_lookup", "pid": 42, "started": "t0"}))
    with pytest.raises(CadError):
        svc.change_begin("P")
    assert "sw2024" in svc.list_targets()["sw_reconnect"]
    # 原窗口还在：再次使用时去接它，不另启一个
    monkeypatch.setattr("cadmcp.adapters.solidworks.memory.cad_processes", lambda: {42: "sldworks.exe"})
    tried = []

    def still_busy(target):
        tried.append(target)
        raise CadError(TARGET_BUSY, "SolidWorks is still unavailable")

    monkeypatch.setattr(svc, "reconnect_sw", still_busy)
    with pytest.raises(CadError, match="still unavailable"):
        svc.change_begin("P")
    assert tried == ["sw2024"] and len(calls) == 1
    # 用户已把它关掉：按首次使用重新启动
    monkeypatch.setattr("cadmcp.adapters.solidworks.memory.cad_processes", dict)
    assert svc.change_begin("P")["ok"] and len(calls) == 2 and "sw_reconnect" not in svc.list_targets()


def test_default_still_connects_at_startup(station):
    create, calls, _, _ = station
    svc = create(on_demand=False)
    assert len(calls) == 1 and svc.active_target == "sw2024" and "on_demand" not in svc.list_targets()


def test_desktop_service_starts_without_cad_and_connects_on_its_worker(station, monkeypatch, tmp_path):
    import socket

    _, calls, _, cfg = station
    monkeypatch.setattr(core, "config_dir", lambda: tmp_path)
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        port = so.getsockname()[1]
    tray = core.ServiceThread(core.Settings(port=port, node_config=str(cfg), workspace=str(tmp_path / "ws")))
    tray.start()
    for _ in range(600):
        if tray.running or tray.error:
            break
        time.sleep(0.05)
    try:
        assert tray.running, tray.error
        assert server.cad_list_targets()["on_demand"] and not calls
        worker = server._run_on_service_thread(threading.get_ident)
        assert server.cad_change_begin("P")["ok"]
        assert calls == [worker]  # COM 要求连接与之后的调用在同一线程
    finally:
        tray.stop()
