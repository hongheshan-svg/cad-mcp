"""“状态”页：显示哪些机械设计软件已连接；查看状态不会启动软件。"""
import os

import pytest
import yaml

from cadmcp.adapters.mock import MockAdapter
from cadmcp.desktop import cad_status
from cadmcp.errors import TARGET_UNAVAILABLE, CadError
from cadmcp.gateway import cad_owner, service


@pytest.fixture
def station(monkeypatch, tmp_path):
    calls, failures = [], []

    def make(cfg, **kw):
        if cfg["adapter"] != "mock":
            calls.append(cfg["id"])
            if failures:
                raise failures.pop()
        return MockAdapter("solidworks", "2024")

    monkeypatch.setattr(service, "make_adapter", make)
    monkeypatch.setattr(cad_owner, "acquire", lambda *a: True)
    cfg = tmp_path / "node.yaml"
    cfg.write_text(yaml.safe_dump({"workers": [
        {"id": "sw2024", "adapter": "solidworks", "version": "2024"},
        {"id": "creo", "adapter": "creo", "version": "10.0"},
        {"id": "preview", "adapter": "mock", "cad": "creo", "version": "10.0"}]}), encoding="utf-8")
    return service.CadService.from_config(str(cfg), None, str(tmp_path / "ws"), on_demand=True), calls, failures


def states(svc, processes=None, installed=()):
    return [(r.name, r.state) for r in cad_status.cad_rows(svc, list(installed), processes)]


def test_waits_for_first_use_without_starting_cad(station):
    svc, calls, _ = station
    assert states(svc) == [("SolidWorks 2024", "waiting"), ("Creo 10.0", "waiting"), ("Creo 10.0", "simulated")]
    assert not calls
    opened = cad_status.cad_rows(svc, [], {"sldworks.exe"})
    assert "软件已打开" in opened[0].detail and "自动打开" in opened[1].detail


def test_connected_then_closed(station):
    svc, _, _ = station
    svc._target("sw2024")
    assert states(svc, {"sldworks.exe"})[0] == ("SolidWorks 2024", "connected")
    assert cad_status.summary(cad_status.cad_rows(svc, [], None)) == "已连接 SolidWorks 2024"
    assert states(svc, {"explorer.exe"})[0] == ("SolidWorks 2024", "closed")
    assert cad_status.summary(cad_status.cad_rows(svc, [], set())) == "未连接设计软件"


def test_failure_shows_reason_and_recovers(station):
    svc, _, failures = station
    failures.append(CadError(TARGET_UNAVAILABLE, "没有响应", hint="先打开 Creo"))
    with pytest.raises(CadError):
        svc._target("creo")
    row = cad_status.cad_rows(svc, [], None)[1]
    assert row.state == "failed" and "没有响应" in row.detail and "先打开 Creo" in row.detail
    svc._target("creo")
    assert states(svc)[1] == ("Creo 10.0", "connected")


def test_installed_but_not_enabled_or_service_stopped(station):
    svc, _, _ = station
    assert states(svc, installed=["2026", "2024"])[-1] == ("SolidWorks 2026", "off")
    assert states(None, installed=["2024"]) == [("SolidWorks 2024", "off")]
    assert states(None) == []


def test_table_shows_rows(station):
    pytest.importorskip("PySide6")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from cadmcp.desktop.ui import CadStatusTable
    app = QApplication.instance() or QApplication([])
    svc, _, _ = station
    svc._target("sw2024")
    table = CadStatusTable(probe=lambda: (["2024"], {"sldworks.exe"}))
    table.scan()
    for _ in range(200):
        app.processEvents()
        if not table.background.active:
            break
        table.thread().msleep(10)
    assert table.show_status(svc) == "已连接 SolidWorks 2024"
    assert [table.item(0, j).text() for j in range(2)] == ["SolidWorks 2024", "已连接"]
    assert table.show_status(None) == "未连接设计软件" and table.item(0, 1).text() == "未连接"
