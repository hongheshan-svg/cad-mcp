"""日志要能还原 AI 做了什么、哪一步失败、SolidWorks 什么时候关的；令牌和授权码不能进诊断包。"""
import asyncio
import json
import logging
import zipfile

import pytest

from cadmcp import licensing
from cadmcp.desktop import app, core, diagnostics
from cadmcp.errors import CadError
from cadmcp.gateway import calllog, http_auth, server
from cadmcp.gateway.tool_profile import core_server


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    calllog._recent.clear()
    calllog._running.clear()
    monkeypatch.setattr(calllog, "_solidworks", None)


def tool(fn):
    return server.safe(fn)


def test_success_is_logged_with_arguments_and_result(caplog):
    caplog.set_level(logging.DEBUG, logger="cadmcp")

    @tool
    def cad_demo(name, size=1):
        assert [c.tool for c in calllog.running()] == ["cad_demo"]
        return {"ok": True, "volume": 42}

    assert cad_demo("底板", size=3) == {"ok": True, "volume": 42}
    assert "cad_demo「底板」 开始" in caplog.text and "用时" in caplog.text
    assert '"size":3' in caplog.text and '"volume":42' in caplog.text
    last = calllog.recent()[0]
    assert (last.tool, last.subject, last.ok) == ("cad_demo", "底板", True) and not calllog.running()


def test_failure_keeps_code_hint_and_details_even_without_debug(caplog):
    caplog.set_level(logging.INFO, logger="cadmcp")

    @tool
    def cad_demo(name):
        raise CadError("TARGET_BUSY", "连不上", hint="换普通权限重开", details={"pid": 12})

    assert cad_demo(name="立柱")["ok"] is False
    assert all(word in caplog.text for word in ("TARGET_BUSY", "连不上", "换普通权限重开", '"pid":12'))
    assert "入参" not in caplog.text
    assert "TARGET_BUSY" in calllog.recent()[0].error


def test_background_job_result_is_logged(caplog):
    caplog.set_level(logging.INFO, logger="cadmcp")
    job = server._submit_job("cad_build_drawing", {"name": "底板"},
                             lambda: CadError("NATIVE_ERROR", "出图失败").to_dict())
    server._jobs.wait(job["job_id"], 20)
    assert "（后台任务）" in caplog.text and "出图失败" in caplog.text


def test_rejected_arguments_and_unknown_tools_are_logged(caplog):
    caplog.set_level(logging.DEBUG, logger="cadmcp")
    focused = core_server()
    calllog.watch_rejected(focused)
    calllog.watch_rejected(focused)
    for name, arguments in (("cad_change_begin", {}), ("cad_nothing", {"a": 1})):
        with pytest.raises(Exception):
            asyncio.run(focused.call_tool(name, arguments))
    assert caplog.text.count("被退回，没有执行") == 2
    assert [c.tool for c in calllog.recent()] == ["cad_nothing", "cad_change_begin"]


def test_long_and_odd_content_never_breaks_a_call():
    assert calllog.text("字" * 100, 10).endswith("已截断）")
    loop = {}
    loop["self"] = loop
    assert "写不出来" in calllog.text(loop, 100)


def test_solidworks_start_and_exit_are_logged_with_the_current_step(caplog):
    caplog.set_level(logging.INFO, logger="cadmcp")
    calllog.note_solidworks({7})
    calllog.note_solidworks({7})
    calllog.record("cad_build_part", {"name": "底板"}, lambda: calllog.note_solidworks(set()))
    calllog.note_solidworks({9})
    text = caplog.text
    assert text.count("正在运行") == 1
    assert "SolidWorks 已退出（进程 7）；当时：#" in text and "cad_build_part" in text
    assert "SolidWorks 已启动（进程 9）；当时：没有 AI 调用" in text


def test_refused_client_is_logged_without_the_token(caplog):
    guard = http_auth.TokenGuard(None, "right")

    async def send(_):
        pass
    asyncio.run(guard({"type": "http", "path": "/mcp/WRONG-SECRET", "headers": []}, None, send))
    asyncio.run(guard({"type": "http", "path": "/mcp", "headers": [(b"authorization", b"Bearer WRONG-SECRET")]}, None, send))
    assert caplog.text.count("拒绝了一次客户端连接") == 2 and "WRONG" not in caplog.text


def test_debug_switch_only_touches_our_own_logger():
    root = logging.getLogger().level
    try:
        app.set_debug_log(True)
        assert logging.getLogger("cadmcp.call").isEnabledFor(logging.DEBUG) and logging.getLogger().level == root
        app.set_debug_log(False)
        assert not logging.getLogger("cadmcp.call").isEnabledFor(logging.DEBUG)
    finally:
        logging.getLogger("cadmcp").setLevel(logging.NOTSET)


def test_bundle_has_everything_but_secrets(tmp_path, monkeypatch):
    token, key = "T" * 43, "CADMCP1.abc_DEF.sig-123"
    monkeypatch.setattr(diagnostics, "log_path", lambda: tmp_path / "logs" / "cadmcp.log")
    monkeypatch.setattr(licensing, "current", lambda: licensing.LicenseStatus(True, "", {"customer": "某公司", "expires": "2030-01-01"}))
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "cadmcp.log").write_text(f"地址 /mcp/{token}\n旧地址 /mcp/{'Q' * 43}\nAuthorization: Bearer {'Z' * 20}\n{key}\n画了底板",
                                                 encoding="utf-8")
    (tmp_path / "logs" / "cadmcp.log.1").write_text("更早的日志", encoding="utf-8")
    node = tmp_path / "node.yaml"
    node.write_text("workers: []\ncreo_password: hunter2\n", encoding="utf-8")
    session = tmp_path / "ws" / "c-20260101-000000-abcd"
    (session / "work").mkdir(parents=True)
    (session / "changeset.jsonl").write_text("{}\n", encoding="utf-8")
    (session / "work" / "底板.oplog.json").write_text("[]", encoding="utf-8")
    (session / "work" / "底板.SLDPRT").write_text("模型", encoding="utf-8")
    settings = core.Settings(token=token, node_config=str(node), workspace=str(tmp_path / "ws"))

    path = diagnostics.export_diagnostics(tmp_path, settings)
    with zipfile.ZipFile(path) as bundle:
        texts = {n: bundle.read(n).decode("utf-8") for n in bundle.namelist()}
    everything = "".join(texts.values())
    assert "画了底板" in texts["日志/cadmcp.log"] and "日志/cadmcp.log.1" in texts
    assert {"操作记录/c-20260101-000000-abcd/changeset.jsonl", "操作记录/c-20260101-000000-abcd/底板.oplog.json"} <= set(texts)
    assert not any(name.endswith("SLDPRT") for name in texts)
    for secret in (token, "Q" * 43, "Z" * 20, "abc_DEF", "hunter2", "某公司"):
        assert secret not in everything
    assert json.loads(texts["环境.json"])["环境"]["cadmcp"]
    assert not list(tmp_path.glob("*.part"))
