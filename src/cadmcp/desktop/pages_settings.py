"""“设置”页：常用和高级两组，改了没保存有提示。需要 PySide6。"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFileDialog, QLineEdit, QMessageBox, QSpinBox, QVBoxLayout,
                               QWidget)

from . import theme
from .core import Settings, clean_host, set_autostart
from .widgets import button, card, label, page_layout, row

# 这些改了要重启服务才生效
RESTART = ("port", "public_host", "node_config", "workspace", "tool_profile")


class SettingsPage(QWidget):
    dirty_changed = Signal(bool)

    def __init__(self, settings: Settings, service_busy: Callable[[], bool] = lambda: False,
                 on_saved: Callable[[bool], None] = lambda restart: None,
                 autostart: Callable[[bool], None] = set_autostart,
                 confirm: Callable[[str], bool] | None = None):
        super().__init__()
        self.settings, self.service_busy, self.on_saved, self.autostart = settings, service_busy, on_saved, autostart
        self.confirm = confirm or self._confirm
        self.dirty = False
        lay = page_layout(self, "设置", max_width=720)
        outer = self.layout()

        frame, box = card(label("常用", "section"))
        self.f_auto = self._check(box, "开机自动运行", "登录 Windows 后在右下角托盘里运行，不弹窗口。")
        self.f_start = self._check(box, "打开程序时自动启动服务", "不勾选时，要到首页点“启动服务”AI 才能用。")
        self.f_debug = self._check(box, "记录详细日志", "记下 AI 每一步做了什么，排查问题要用；调试阶段请保持打开。")
        lay.addWidget(frame)

        self.b_advanced = button("▸ 高级设置（一般不用改）", "quiet", self.toggle_advanced)
        lay.addWidget(self.b_advanced)
        self.advanced, box = card(spacing=4)
        self.f_port = QSpinBox()
        self.f_port.setRange(1024, 65535)
        self.f_port.setMaximumWidth(140)
        self._field(box, "本机端口", self.f_port, "AI 软件连本程序用的端口。被别的程序占用时才需要换，换了要重新接入。")
        self.f_host = QLineEdit()
        self.f_host.setPlaceholderText("例如 cad.example.com")
        self._field(box, "对外域名", self.f_host, "只有 ChatGPT 网页版经隧道访问时才填，桌面版留空。")
        self.f_node = QLineEdit()
        holder = QWidget()
        line = row(self.f_node, button("选择…", on_click=self.pick_node))
        line.setContentsMargins(0, 0, 0, 0)
        holder.setLayout(line)
        self._field(box, "节点配置文件", holder, "写着本机有哪些设计软件（SolidWorks 版本等）。安装时已自动生成。")
        self.f_ws = QLineEdit()
        self.f_ws.setPlaceholderText("留空 = 默认位置（用户目录下的 cadmcp）")
        self._field(box, "工作区", self.f_ws, "这里只放程序内部记录，图纸不存这里；图纸存到 AI 软件指定的目录。")
        self.f_mode = QComboBox()
        self.f_mode.addItem("连接本程序的服务（推荐）", "http")
        self.f_mode.addItem("客户端各自启动（只出预览）", "stdio")
        self._field(box, "客户端接入方式", self.f_mode, "画 SolidWorks 图必须选第一项。改了要重新接入 AI 软件。")
        self.f_profile = QComboBox()
        self.f_profile.addItem("常用工具（推荐）", "core")
        self.f_profile.addItem("全部工具", "full")
        self._field(box, "给 AI 的工具", self.f_profile, "“全部工具”数量很多，会占掉 AI 大量记忆。")
        self.b_token = button("重新生成访问令牌", on_click=self.regenerate)
        line = row(self.b_token, None)
        box.addLayout(line)
        box.addWidget(label("怀疑地址外泄时才用。生成后已接入的 AI 软件都要重新接入。", "muted"))
        self.advanced.setVisible(False)
        lay.addWidget(self.advanced)
        lay.addStretch(1)

        # 保存栏固定在下面，不随页面滚走
        bar = QWidget()
        self.b_save = button("保存设置", "primary", self.save)
        self.b_discard = button("放弃改动", on_click=self.load)
        self.status = label("")
        line = row(self.b_save, self.b_discard, self.status)
        line.setStretch(2, 1)
        line.setContentsMargins(20, 8, 20, 12)
        bar.setLayout(line)
        outer.addWidget(bar)

        for signal in (self.f_auto.toggled, self.f_start.toggled, self.f_debug.toggled, self.f_port.valueChanged,
                       self.f_host.textChanged, self.f_node.textChanged, self.f_ws.textChanged,
                       self.f_mode.currentIndexChanged, self.f_profile.currentIndexChanged):
            signal.connect(self._changed)
        self.load()

    @staticmethod
    def _check(box: QVBoxLayout, text: str, hint: str) -> QCheckBox:
        check = QCheckBox(text)
        box.addWidget(check)
        note = label(hint, "muted")
        note.setContentsMargins(24, 0, 0, 6)
        box.addWidget(note)
        return check

    @staticmethod
    def _field(box: QVBoxLayout, name: str, widget: QWidget, hint: str) -> None:
        box.addWidget(label(name, "section"))
        box.addWidget(widget)
        note = label(hint, "muted")
        note.setContentsMargins(0, 0, 0, 10)
        box.addWidget(note)

    def toggle_advanced(self) -> None:
        show = self.advanced.isHidden()
        self.advanced.setVisible(show)
        self.b_advanced.setText(("▾" if show else "▸") + " 高级设置（一般不用改）")

    def load(self) -> None:
        s = self.settings
        self.f_port.setValue(s.port)
        self.f_host.setText(s.public_host)
        self.f_node.setText(s.node_config)
        self.f_ws.setText(s.workspace)
        for edit in (self.f_host, self.f_node, self.f_ws):
            edit.setCursorPosition(0)  # 长路径从头显示
        self.f_start.setChecked(s.start_service)
        self.f_auto.setChecked(s.autostart)
        self.f_debug.setChecked(s.debug_log)
        self.f_mode.setCurrentIndex(max(0, self.f_mode.findData(s.client_mode)))
        self.f_profile.setCurrentIndex(max(0, self.f_profile.findData(s.tool_profile)))
        self.status.setText("")
        self._changed()

    def values(self) -> dict[str, Any]:
        return {"port": self.f_port.value(), "public_host": clean_host(self.f_host.text()),
                "node_config": self.f_node.text().strip(), "workspace": self.f_ws.text().strip(),
                "start_service": self.f_start.isChecked(), "autostart": self.f_auto.isChecked(),
                "debug_log": self.f_debug.isChecked(), "client_mode": self.f_mode.currentData(),
                "tool_profile": self.f_profile.currentData()}

    def _changed(self, *_) -> None:
        dirty = any(getattr(self.settings, k) != v for k, v in self.values().items())
        if dirty:
            self.status.setText("有改动还没保存")
            self.status.setStyleSheet(f"color: {theme.WARN}; font-weight: bold;")
        elif self.status.text() == "有改动还没保存":
            self.status.setText("")
        self.b_save.setEnabled(dirty)
        self.b_discard.setEnabled(dirty)
        if dirty != self.dirty:
            self.dirty = dirty
            self.dirty_changed.emit(dirty)

    def save(self) -> None:
        values, s, problem = self.values(), self.settings, ""
        self.f_host.setText(values["public_host"])
        restart = self.service_busy() and any(values[k] != getattr(s, k) for k in RESTART)
        autostart = values.pop("autostart")
        if autostart != s.autostart:
            try:
                self.autostart(autostart)
                s.autostart = autostart
            except OSError as e:
                problem = f"开机自动运行没有设置成功：{e}"
                logging.getLogger("cadmcp").warning(problem)
        for key, value in values.items():
            setattr(s, key, value)
        try:
            s.save()
        except OSError as e:
            self._say(f"没有保存：{e}", theme.BAD)
            return
        self.f_auto.setChecked(s.autostart)
        self._changed()
        self._say(problem or ("已保存，服务正在重启让改动生效。" if restart else "已保存。"), theme.BAD if problem else theme.OK)
        self.on_saved(restart)

    def _say(self, text: str, color: str) -> None:
        self.status.setText(text)
        self.status.setStyleSheet(f"color: {color}; font-weight: bold;")

    def pick_node(self) -> None:
        name, _ = QFileDialog.getOpenFileName(self, "选择节点配置文件", "", "YAML (*.yaml *.yml)")
        if name:
            self.f_node.setText(name)

    def _confirm(self, text: str) -> bool:
        return QMessageBox.question(self, "CadMCP", text) == QMessageBox.StandardButton.Yes

    def regenerate(self) -> None:
        from ..gateway.http_auth import new_token

        if not self.confirm("重新生成后，旧地址马上不能用，已接入的 AI 软件都要按“客户端接入”页重新接入。继续？"):
            return
        self.settings.token = new_token()
        self.settings.save()
        self._say("已生成新令牌。请到“客户端接入”页重新接入。", theme.OK)
        self.on_saved(self.service_busy())
