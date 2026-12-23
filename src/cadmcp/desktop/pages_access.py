"""“客户端接入”页和“授权”页。需要 PySide6。接入内容以 core.client_configs 为准，这里只做排版和打码。"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QCheckBox, QPlainTextEdit, QVBoxLayout, QWidget

from . import slash_command, theme
from .core import Settings, client_configs
from .widgets import AutoText, Background, button, card, label, open_path, page_layout, row, soft

MASK = "••••••••"
WEB = "【网页版】"
EXAMPLE = "/cad 画一个带底板和立柱的支架"
_STATES = {"installed": "已安装", "missing": "没有安装", "outdated": "装的是旧版本，点按钮更新",
           "foreign": "有同名的自定义命令，没有改动它"}


class ClientsPage(QWidget):
    command_missing = Signal(bool)  # /cad 命令还有没装的软件

    def __init__(self, settings: Settings, home: Path | None = None):
        super().__init__()
        self.settings = settings
        self.home = home or Path.home()
        self.codex_dir = self.home / ".codex"
        self.missing = False
        self.work = Background(self, "更新 /cad 命令")
        self.configs: dict[str, str] = {}
        self.views: dict[str, AutoText] = {}
        self.copy_buttons: dict[str, Any] = {}
        lay = page_layout(self, "客户端接入", max_width=760)
        self.hint = label("")
        lay.addWidget(self.hint)
        self.show_token = QCheckBox("显示访问令牌（令牌相当于密码，不要发给别人；复制时总是带完整内容）")
        self.show_token.toggled.connect(self.refresh)
        lay.addWidget(self.show_token)

        frame, box = card(label("ChatGPT 桌面版 / Codex（推荐）", "section"), spacing=8)
        box.addWidget(label("第 1 步：复制配置。"))
        self._config(box, "Codex", "复制配置", "primary")
        box.addWidget(label("第 2 步：打开下面这个文件（没有就新建），把配置粘贴进去并保存。"
                            "里面已经有 [mcp_servers.cad] 一段的，整段替换。"))
        box.addWidget(label(soft(str(self.codex_dir / "config.toml")), "muted", select=True))
        self.b_folder = button("打开这个文件夹", on_click=lambda: open_path(self.codex_dir))
        box.addLayout(row(self.b_folder, None))
        box.addWidget(label("第 3 步：重启 ChatGPT 桌面版，在输入框打 /mcp，能看到 cad 就接好了。"))
        box.addWidget(label("第 4 步（建议）：安装 /cad 命令，以后不用每次说明用哪个工具画图。"))
        self.b_command = button("安装 /cad 命令", on_click=self.install_command)
        box.addLayout(row(self.b_command, None))
        self.command_state = label("")
        box.addWidget(self.command_state)
        self.command_error = label("")
        self.command_error.setStyleSheet(f"color: {theme.BAD};")
        self.command_error.setVisible(False)
        box.addWidget(self.command_error)
        box.addWidget(label(f"装好后在 ChatGPT 桌面版或 Claude Code 里输入：{EXAMPLE}。输入后没出现这个命令，就重启该软件。",
                            "muted", select=True))
        lay.addWidget(frame)

        self.b_others = button("▸ 其他客户端（Claude Code、Antigravity、ChatGPT 网页版）", "quiet", self.toggle_others)
        lay.addWidget(self.b_others)
        self.others = QWidget()
        others = QVBoxLayout(self.others)
        others.setContentsMargins(0, 0, 0, 0)
        for name, title in (("Claude Code", "Claude Code"), ("Antigravity", "Antigravity"), ("ChatGPT", "ChatGPT 网页版")):
            frame, box = card(label(title, "section"))
            self._config(box, name, f"复制 {title} 配置")
            others.addWidget(frame)
        self.others.setVisible(False)
        lay.addWidget(self.others)
        lay.addStretch(1)
        self.refresh()
        self.show_commands()

    def show_commands(self) -> None:
        """每个客户端的 /cad 命令装没装。只读。"""
        places = slash_command.status(self.home)
        self.command_state.setText("\n".join(f"{p.client}：{_STATES.get(p.state, p.state)}" for p in places))
        states = {p.state for p in places}
        self.b_command.setEnabled(bool(states & {"missing", "outdated"}))
        self.b_command.setText("更新 /cad 命令" if "outdated" in states and "missing" not in states else
                               "安装 /cad 命令")
        self.missing = "missing" in states
        self.command_missing.emit(self.missing)

    def install_command(self) -> None:
        try:
            slash_command.install(self.home)
        except OSError as exc:
            self.command_error.setText(soft(f"没有装成功：{exc}"))
            self.command_error.setVisible(True)
        else:
            self.command_error.setVisible(False)
        self.show_commands()

    def upgrade_commands(self) -> None:
        """启动时在后台更新已经装过的命令。"""
        self.work.run(lambda: slash_command.refresh(self.home), lambda *_: self.show_commands())

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self.show_commands()

    def _config(self, box: QVBoxLayout, name: str, text: str, kind: str = "") -> None:
        view = AutoText()
        self.views[name] = view
        copy = button(text, kind, lambda: self.copy(name))
        self.copy_buttons[name] = copy
        done = label("", "muted")
        copy.clicked.connect(lambda *_: done.setText("已复制"))
        line = row(copy, done)
        line.setStretch(1, 1)
        box.addLayout(line)
        box.addWidget(view)

    def toggle_others(self) -> None:
        show = self.others.isHidden()
        self.others.setVisible(show)
        self.b_others.setText(("▾" if show else "▸") + self.b_others.text()[1:])

    def refresh(self, *_) -> None:
        self.configs = client_configs(self.settings)
        web = self.configs["ChatGPT"]
        self.configs["ChatGPT"] = web.split(WEB, 1)[-1] if WEB in web else web
        for name, view in self.views.items():
            text = self.configs[name]
            if not self.show_token.isChecked():
                text = text.replace(self.settings.token, MASK)
            text = text.rstrip()
            if view.toPlainText() != text:
                view.setPlainText(text)
        self.b_folder.setVisible(self.codex_dir.is_dir())
        if self.settings.client_mode == "http":
            self.hint.setText("接入一次就行。使用时保持 CadMCP 在运行、服务已启动。")
            self.hint.setStyleSheet("")
        else:
            self.hint.setText("现在的接入方式是“客户端各自启动”，不能画 SolidWorks 图。"
                              "要画图请到“设置”的高级部分改成“连接本程序的服务”，保存后再回来复制配置。")
            self.hint.setStyleSheet(f"color: {theme.WARN};")

    def copy(self, name: str) -> None:
        QGuiApplication.clipboard().setText(self.configs[name])


class LicensePage(QWidget):
    def __init__(self, machine_code: str, activate: Callable[[str], Any], on_activated: Callable[[], None] = lambda: None):
        super().__init__()
        self.machine_code, self.activate_code, self.on_activated = machine_code, activate, on_activated
        self.valid = False
        self.replacing = False
        lay = page_layout(self, "授权", max_width=720)

        self.state_card, box = card(spacing=6)
        self.state = label("", "headline")
        self.facts = label("", select=True)
        box.addWidget(self.state)
        box.addWidget(self.facts)
        lay.addWidget(self.state_card)
        self.status = label("")
        self.status.setVisible(False)
        lay.addWidget(self.status)

        frame, box = card(label("本机机器码", "section"))
        box.addWidget(label(machine_code, "headline", select=True))
        self.b_copy = button("复制机器码", on_click=self.copy_machine_code)
        box.addLayout(row(self.b_copy, None))
        self.machine_card = frame

        self.form, form = card(label("激活步骤", "section"))
        form.addWidget(label("1. 复制下面的机器码，发给我们。\n2. 收到授权码后，整段粘贴到下面的框里。\n3. 点“激活”。"))
        lay.addWidget(self.form)
        lay.addWidget(self.machine_card)
        self.entry_card, box = card(label("授权码", "section"))
        self.edit = QPlainTextEdit()
        self.edit.setPlaceholderText("在此粘贴授权码（CADMCP1. 开头）")
        self.edit.setFixedHeight(110)
        box.addWidget(self.edit)
        self.b_activate = button("激活", "primary", self.activate)
        box.addLayout(row(self.b_activate, None))
        lay.addWidget(self.entry_card)
        self.b_replace = button("更换授权码", "quiet", self.replace)
        lay.addWidget(self.b_replace)
        lay.addStretch(1)

    def copy_machine_code(self) -> None:
        QGuiApplication.clipboard().setText(self.machine_code)
        self.say("机器码已复制。", theme.OK)

    def show_license(self, status: Any) -> None:
        """status 是 licensing.LicenseStatus。"""
        self.valid = status.valid
        data = status.payload or {}
        if status.valid:
            self.state.setText("已激活")
            facts = ([f"客户：{data.get('customer', '')}", f"版本：{data.get('edition', '')}",
                      f"到期日：{data.get('expires') or '永久'}"] if data else [status.reason])
        else:
            self.state.setText("未激活")
            facts = [status.reason]
        self.facts.setText("\n".join(facts))
        self.state.setStyleSheet(f"color: {theme.OK if status.valid else theme.BAD};")
        self.form.setVisible(not status.valid)
        self.entry_card.setVisible(not status.valid or self.replacing)
        self.b_replace.setVisible(status.valid and not self.replacing)

    def replace(self) -> None:
        self.replacing = True
        self.entry_card.setVisible(True)
        self.b_replace.setVisible(False)

    def say(self, text: str, color: str = theme.BAD) -> None:
        self.status.setVisible(True)
        self.status.setText(text)
        self.status.setStyleSheet(f"color: {color}; font-weight: bold;")

    def activate(self) -> None:
        status = self.activate_code(self.edit.toPlainText())
        if not status.valid:
            self.say(f"激活失败：{status.reason}")
            return
        self.edit.clear()
        self.replacing = False
        self.show_license(status)
        self.say(f"激活成功：{status.summary()}", theme.OK)
        self.on_activated()
