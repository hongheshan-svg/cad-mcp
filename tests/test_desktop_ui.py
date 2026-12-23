"""桌面界面：首页的总状态和下一步、导航、设置的保存与提示、令牌打码、图纸缩略图。界面部分没装 PySide6 时跳过。"""
import json
import os
import time

import pytest

from cadmcp import output_areas
from cadmcp.desktop import core, overview
from cadmcp.desktop.cad_status import CadRow
from cadmcp.gateway import calllog

SW = "SolidWorks 2024"


def situation(**kw):
    kw.setdefault("service", "running")
    kw.setdefault("cad", (CadRow(SW, "connected", "已连接"),))
    return overview.Situation(**kw)


@pytest.mark.parametrize("kw,title,first", [
    (dict(licensed=False, license_reason="未激活", service="stopped"), "还没有激活授权", "license"),
    (dict(service="stopped"), "服务没有启动", "start"),
    (dict(service="stopped", error="端口被占用"), "服务启动失败", "start"),
    (dict(service="starting"), "服务正在启动…", None),
    (dict(service="stopping"), "正在停止服务…", None),
    (dict(cad=(CadRow(SW, "failed", "连接失败", "超时"),)), f"{SW} 连接失败", "restart"),
    (dict(busy=True), "AI 正在画图", None),
    (dict(called=True), "一切就绪，AI 可以画图了", None),
    (dict(), "一切就绪，AI 可以画图了", "clients"),
    (dict(cad=(CadRow(SW, "waiting", "未连接"),), called=True), "一切就绪，AI 可以画图了", None),
    (dict(cad=(CadRow(SW, "closed", "软件已关闭"),)), f"{SW} 没有打开", "restart"),
    (dict(cad=(), unsupported_sw=True), "本机的 SolidWorks 版本不支持", None),
    (dict(cad=()), "没有接上 SolidWorks", "settings"),
])
def test_headline_says_what_to_do_next(kw, title, first):
    state = overview.status(situation(**kw))
    assert state.title == title
    assert (state.actions[0][0] if state.actions else None) == first


def test_tool_names_and_durations():
    assert overview.tool_name("cad_build_part") == "建零件" and overview.tool_name("cad_unknown") == "cad_unknown"
    assert [overview.duration(s) for s in (4.2, 47, 125, 3700)] == ["4.2 秒", "47 秒", "2 分 5 秒", "1 小时 1 分"]


def test_pending_count_skips_optional_and_signed():
    gate = dict(status="unsigned", signable=True)
    rows = [{"gates": {"requirements": gate, "concept": dict(gate, signable=False),
                       "drawings": dict(gate, optional=True)}},
            {"gates": {"drawings": dict(status="valid", signable=False)}}]
    assert overview.pending_count(rows) == 1


def project(tmp_path, name, images, ws):
    """images: {模型名: (kind, 相对时间)}"""
    models, exports = tmp_path / "out" / name / "模型图纸", tmp_path / "out" / name / "导出"
    models.mkdir(parents=True)
    exports.mkdir()
    output_areas.register(ws, sessions=(models, exports))
    now = time.time()
    for model, (kind, age) in images.items():
        image = models / f"{model}.thumbnail.png"
        image.write_bytes(b"not an image")
        os.utime(image, (now - age, now - age))
        (models / f"{model}.spec.json").write_text(json.dumps({"kind": kind}), encoding="utf-8")
    return models


def test_recent_folders_put_assembly_thumbnail_first(tmp_path):
    ws = tmp_path / "ws"
    project(tmp_path, "示例-甲", {"件": ("part", 10), "总装": ("assembly", 100), "旧总装": ("assembly", 500)}, ws)
    project(tmp_path, "示例-乙", {}, ws)
    found = {f.name: f for f in overview.recent_folders(workspace=str(ws))}
    assert [p.name.split(".")[0] for p, _ in found["示例-甲"].thumbnails] == ["总装", "旧总装", "件"]
    assert found["示例-乙"].thumbnails == ()
    assert overview.recent_folders(workspace=str(tmp_path / "empty")) == []


# ---------------- 界面 ----------------


@pytest.fixture()
def cfg(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "config_dir", lambda: tmp_path)
    s = core.Settings(token="SECRET-TOKEN-1234567890abcdef", client_mode="http", autostart=False,
                      workspace=str(tmp_path / "ws"))
    s.save()
    return s


def pump(qapp, *workers):
    deadline = time.time() + 60
    while any(w.active for w in workers) and time.time() < deadline:
        qapp.processEvents()
        time.sleep(0.01)
    qapp.processEvents()


def test_navigation_switches_pages_and_shows_badges(qapp):
    from PySide6.QtWidgets import QWidget

    from cadmcp.desktop.ui import Shell

    shell = Shell([("home", "首页", QWidget()), ("review", "设计审核", QWidget())])
    assert shell.current() == "home"
    shell.buttons["review"].click()
    assert shell.current() == "review" and shell.buttons["review"].isChecked()
    shell.set_badge("review", "2")
    assert shell.buttons["review"].badge == "2"
    shell.go("home")
    assert shell.stack.currentWidget() is shell.pages["home"]


def test_home_shows_next_step_and_running_call(qapp, cfg):
    from cadmcp.desktop.pages_home import HomePage

    now = time.time()
    calls = ([calllog.Call(2, "cad_build_drawing", "挡块", now - 30)],
             [calllog.Call(1, "cad_build_part", "挡块", now - 90, 4.2, False, "BUILD_FAILED 圆角过大")])
    page = HomePage(cfg, probe=lambda: ([], None), calls=lambda: calls, now=lambda: now)
    clicked = []
    page.action.connect(clicked.append)
    page.show_state(overview.Situation(), "开发环境")
    assert page.headline.text() == "服务没有启动"
    page.action_buttons[0].click()
    assert clicked == ["start"] and not page.b_start.isHidden() and page.b_stop.isHidden()
    page.update_activity()
    assert page.busy and "出工程图：挡块" in page.running.text() and "30 秒" in page.running.text()
    assert [page.table.item(0, j).text() for j in (1, 2, 4)] == ["建零件：挡块", "失败", "BUILD_FAILED 圆角过大"]
    page.set_pending(2)
    assert not page.pending.isHidden() and "2 项" in page.pending_text.text()


def test_home_loads_thumbnail_and_skips_broken_ones(qapp, cfg, tmp_path):
    from PySide6.QtGui import QColor, QImage

    from cadmcp.desktop.pages_home import HomePage

    ws = tmp_path / "ws"
    models = project(tmp_path, "示例-甲", {"总装": ("assembly", 5), "件": ("part", 100)}, ws)
    project(tmp_path, "示例-乙", {"坏": ("part", 5)}, ws)
    image = QImage(800, 600, QImage.Format.Format_RGB32)
    image.fill(QColor("white"))
    assert image.save(str(models / "件.thumbnail.png"))  # 总装那张读不了：退到零件
    page = HomePage(cfg, probe=lambda: ([], None), calls=lambda: ([], []))
    page.refresh_folders()
    pump(qapp, page.folder_work)
    assert len(page.folder_buttons) == 2 and [t.picture.model for t in page.thumbnails] == ["件"]
    page.thumbnails[0].click()
    assert page.viewer.isVisible() and "件" in page.viewer.windowTitle()
    page.viewer.grab()
    page.viewer.close()


def test_settings_warns_about_unsaved_changes_and_restarts_only_when_needed(qapp, cfg):
    from cadmcp.desktop.pages_settings import SettingsPage

    saved, autostarts, dirty = [], [], []
    page = SettingsPage(cfg, service_busy=lambda: True, on_saved=saved.append, autostart=autostarts.append,
                        confirm=lambda text: True)
    page.dirty_changed.connect(dirty.append)
    assert page.advanced.isHidden() and not page.b_save.isEnabled()
    page.f_debug.setChecked(False)
    assert page.status.text() == "有改动还没保存" and dirty == [True]
    page.b_discard.click()
    assert page.f_debug.isChecked() and dirty == [True, False] and page.status.text() == ""
    page.f_debug.setChecked(False)
    page.f_auto.setChecked(True)
    page.b_save.click()
    assert saved == [False] and autostarts == [True] and page.status.text() == "已保存。"
    stored = core.Settings.load()
    assert (stored.debug_log, stored.autostart) == (False, True) and dirty[-1] is False
    page.f_port.setValue(9100)
    page.f_host.setText("https://cad.example.com/x")
    page.b_save.click()
    assert saved[-1] is True and core.Settings.load().public_host == "cad.example.com"
    assert "重启" in page.status.text()
    old = cfg.token
    page.b_token.click()
    assert cfg.token != old and core.Settings.load().token == cfg.token


def test_client_page_masks_token_but_copies_it(qapp, cfg, tmp_path):
    from PySide6.QtGui import QGuiApplication

    from cadmcp.desktop.pages_access import ClientsPage

    page = ClientsPage(cfg, home=tmp_path)
    for name, view in page.views.items():
        assert cfg.token not in view.toPlainText(), name
    assert "••••" in page.views["Codex"].toPlainText() and page.others.isHidden()
    page.copy_buttons["Codex"].click()
    assert QGuiApplication.clipboard().text() == core.client_configs(cfg)["Codex"]
    page.show_token.setChecked(True)
    assert cfg.token in page.views["Codex"].toPlainText()
    cfg.client_mode = "stdio"
    page.refresh()
    assert "各自启动" in page.hint.text()


def test_slash_command_is_installed_only_on_request(qapp, cfg, tmp_path):
    from cadmcp.desktop.pages_access import ClientsPage
    from cadmcp.desktop.pages_home import HomePage

    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    foreign = home / ".claude" / "skills" / "cad"
    foreign.mkdir(parents=True)
    (foreign / "SKILL.md").write_text("我自己的命令", encoding="utf-8")
    page = ClientsPage(cfg, home=home)
    start = HomePage(cfg, probe=lambda: ([], None), calls=lambda: ([], []))
    page.command_missing.connect(start.set_command_missing)
    page.upgrade_commands()
    pump(qapp, page.work)
    skill = home / ".agents" / "skills" / "cad" / "SKILL.md"
    assert not skill.exists() and page.missing and not start.b_command.isHidden()  # 启动时不擅自安装
    assert "没有安装" in page.command_state.text() and "有同名的自定义命令" in page.command_state.text()
    page.b_command.click()
    assert skill.is_file() and not page.b_command.isEnabled() and start.b_command.isHidden()
    assert "已安装" in page.command_state.text()
    assert (foreign / "SKILL.md").read_text(encoding="utf-8") == "我自己的命令"


def test_drawing_info_naming_fields_show_an_example_and_are_saved(qapp, tmp_path):
    from cadmcp.drawing_info import DrawingInfo
    from cadmcp.desktop.ui import DrawingInfoPage

    path = tmp_path / "drawing-info.json"
    page = DrawingInfoPage(path)
    assert page.example.isHidden()
    page.project_name.setText(" 示例-料道定位 ")
    page.part_no_format.setText("J9901-##-###")
    page.file_naming.setCurrentIndex(page.file_naming.findData("{图号}_{名称}"))
    assert page.example.text() == "示例：J9901-01-001_安装板" and not page.example.isHidden()
    assert page.file_naming.currentText() == "图号_名称"
    page.b_save.click()
    saved = DrawingInfo.load(path)
    assert (saved.project_name, saved.part_no_format, saved.file_naming) == ("示例-料道定位", "J9901-##-###", "{图号}_{名称}")
    assert DrawingInfoPage(path).read() == saved
    page.part_no_format.setText("固定图号")
    assert page.example.isHidden()
    page.b_save.click()
    assert "没有保存" in page.status.text() and DrawingInfo.load(path) == saved


def test_license_page_collapses_input_once_activated(qapp):
    from cadmcp import licensing
    from cadmcp.desktop.pages_access import LicensePage

    good = licensing.LicenseStatus(True, "有效", {"customer": "示例公司", "expires": "2027-12-31"})
    done = []
    page = LicensePage("AAAA-BBBB", lambda key: good if key == "ok" else licensing.LicenseStatus(False, "授权码格式不正确"),
                       lambda: done.append(True))
    page.show_license(licensing.LicenseStatus(False, "未激活"))
    assert not page.entry_card.isHidden() and not page.form.isHidden()
    page.edit.setPlainText("bad")
    page.b_activate.click()
    assert "激活失败" in page.status.text() and not done
    page.edit.setPlainText("ok")
    page.b_activate.click()
    assert done and page.entry_card.isHidden() and "示例公司" in page.facts.text() and "2027-12-31" in page.facts.text()
    page.b_replace.click()
    page.show_license(good)  # 定时刷新不能把正在填的框收起来
    assert not page.entry_card.isHidden()
