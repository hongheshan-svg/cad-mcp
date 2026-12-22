"""停止服务时 COM 引用要在创建它的工作线程上、CoUninitialize 之前释放。"""
import logging
import sys
import threading
from types import SimpleNamespace

import pytest

from cadmcp.adapters.solidworks.adapter import SolidWorksAdapter
from cadmcp.gateway import server


@pytest.fixture
def events(monkeypatch):
    seen = []
    monkeypatch.setitem(sys.modules, "pythoncom", SimpleNamespace(
        CoInitialize=lambda: seen.append(("init", threading.current_thread().name)),
        CoUninitialize=lambda: seen.append(("uninit", threading.current_thread().name))))
    return seen


def _proxy(events, name):
    class Proxy:  # 代替 pywin32 的 COM 代理：记下在哪个线程被销毁
        def ExitApp(self):
            events.append(("exit_app", name))

        def __del__(self):
            events.append((name, threading.current_thread().name))

    return Proxy()


def _solidworks(events):
    adapter = object.__new__(SolidWorksAdapter)  # 构造函数只能在 Windows 上跑
    adapter.sw = _proxy(events, "sw")
    return adapter


def test_com_is_released_on_the_creating_thread_while_the_service_is_still_referenced(events):
    kept = []  # 桌面程序的 ServiceThread.cad / 界面还拿着 service

    def make_service():
        cyclic = SimpleNamespace(proxy=_proxy(events, "cyclic"))
        cyclic.me = cyclic  # 没有 release 的适配器，代理挂在环引用里
        kept.append(SimpleNamespace(targets={"sw": SimpleNamespace(adapter=_solidworks(events)),
                                             "other": SimpleNamespace(adapter=cyclic)}))
        return kept[0]

    with server.serve_on_worker(make_service):
        pass
    worker = events[0][1]
    assert worker.startswith("cadmcp-service")
    assert sorted(events[1:-1]) == [("cyclic", worker), ("sw", worker)]  # 没有 ExitApp
    assert events[-1] == ("uninit", worker)


def test_slow_release_is_logged_and_waited_for(events, monkeypatch, caplog):
    monkeypatch.setattr(server, "_RELEASE_WAIT_S", 0.05, raising=False)
    gate = threading.Event()

    class Slow:
        def release(self):
            assert gate.wait(30)
            events.append(("released", ""))

    timer = threading.Timer(0.5, gate.set)
    with caplog.at_level(logging.WARNING, "cadmcp"):
        with server.serve_on_worker(lambda: SimpleNamespace(targets={"sw": SimpleNamespace(adapter=Slow())})):
            timer.start()
    assert ("released", "") in events and events[-1][0] == "uninit"  # 返回时已经释放完
    assert "仍未释放完" in caplog.text
