"""“首页”：总状态和下一步、状态卡片、AI 正在做什么、图纸保存位置。需要 PySide6。"""
from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QAbstractItemView, QBoxLayout, QGridLayout, QHeaderView, QTableWidget, QTableWidgetItem,
                               QVBoxLayout, QWidget)

from . import cad_status, overview, provision, theme
from .thumbnails import Picture, ThumbnailButton, ThumbnailDialog, ThumbnailLoader
from .widgets import (Background, ElidedLabel, button, card, FitTable, label, message, open_path, page_layout, row,
                      soft)

CAD_TONES = {"connected": "ok", "failed": "bad", "closed": "warn", "waiting": "off", "simulated": "off", "off": "off"}


def _calls() -> tuple[list, list]:
    from ..gateway import calllog  # 用到时才导入：界面启动不带出服务代码

    return calllog.running(), calllog.recent(12)


class StatusCard(QWidget):
    """一张状态卡：标题、带色点的状态、一行说明、可选按钮。"""

    def __init__(self, title: str):
        super().__init__()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        frame, self.body = card(label(title, "muted"), spacing=6)
        outer.addWidget(frame)
        self.value = label("", "section")
        self.detail = label("", "muted")
        self.body.addWidget(self.value)
        self.body.addWidget(self.detail)
        self.buttons = row(None)
        self.body.addStretch(1)
        self.body.addLayout(self.buttons)

    def add_button(self, widget) -> None:
        self.buttons.insertWidget(self.buttons.count() - 1, widget)

    def set(self, tone: str, value: str, detail: str = "") -> None:
        self.value.setText("● " + value)
        self.value.setStyleSheet(f"color: {theme.TONES[tone]};")
        self.detail.setText(soft(detail))
        self.detail.setVisible(bool(detail))


class CadCard(StatusCard):
    """各机械设计软件是否已连接。进程表在后台线程查，不卡界面。"""

    def __init__(self, probe: Callable[[], tuple[list[str], set[str] | None]] | None = None):
        super().__init__("设计软件")
        self.probe = probe or (lambda: (provision.detect_solidworks(), cad_status.running_processes()))
        self.found: tuple[list[str], set[str] | None] = ([], None)
        self.rows: list[cad_status.CadRow] = []
        self.background = Background(self, "查找设计软件")

    def scan(self) -> None:
        """重新查本机装了、开着哪些软件；上一次还没查完就跳过。"""
        if not self.background.active:
            self.background.run(self.probe, self._scanned)

    def _scanned(self, found, error) -> None:
        if error is None:
            self.found = found

    def show_status(self, service: Any) -> str:
        """按服务当前状态刷新，返回一句话摘要（托盘提示用）。"""
        self.rows = cad_status.cad_rows(service, *self.found)
        real = [r for r in self.rows if r.state != "simulated"] or self.rows
        if not real:
            self.set("off", "没有检测到 SolidWorks", "其他软件要在“设置”的高级部分写进节点配置")
        else:
            first = min(real, key=lambda r: ("connected", "failed", "closed", "waiting", "off", "simulated").index(r.state))
            # 失败原因在首页顶部已经写全，这里不重复
            notes = [f"{r.name}：{r.label}" + (f"。{r.detail}" if r.detail and r.state != "failed" else "")
                     for r in real if r is not first]
            lead = "" if first.state == "failed" else first.detail
            self.set(CAD_TONES[first.state], f"{first.name} {first.label}", "\n".join(filter(None, [lead, *notes])))
        return cad_status.summary(self.rows)


class HomePage(QWidget):
    action = Signal(str)  # start | stop | restart | license | logs | settings | clients | review

    def __init__(self, settings: Any, probe: Callable | None = None, calls: Callable[[], tuple[list, list]] = _calls,
                 now: Callable[[], float] = time.time):
        super().__init__()
        self.settings, self.calls, self.now = settings, calls, now
        self.busy = self.called = False
        self.last_call = 0.0
        self.current: overview.Status | None = None
        self.folder_work = Background(self, "读取图纸保存位置")
        self.images = ThumbnailLoader()
        lay = page_layout(self, "")

        # 总状态
        self.banner, banner = card(spacing=6)
        self.headline = label("", "headline")
        self.detail = label("", select=True)
        banner.addWidget(self.headline)
        banner.addWidget(self.detail)
        self.actions = row(None)
        banner.addLayout(self.actions)
        lay.addWidget(self.banner)
        self.action_buttons: list = []

        # 要签的
        self.pending, pending = card()
        self.pending_text = label("", "section")
        self.b_review = button("去审核", "primary", lambda: self.action.emit("review"))
        line = row(self.pending_text, self.b_review)
        line.setStretch(0, 1)
        pending.addLayout(line)
        self.pending.setStyleSheet(f"QFrame#card {{ background: {theme.TINTS['warn']}; border-color: #e8c27a; }}")
        self.pending.setVisible(False)
        lay.addWidget(self.pending)

        # 状态卡片
        grid = QGridLayout()
        grid.setSpacing(12)
        self.service_card = StatusCard("服务")
        self.b_start = button("启动服务", on_click=lambda: self.action.emit("start"))
        self.b_stop = button("停止服务", "quiet", lambda: self.action.emit("stop"))
        self.service_card.add_button(self.b_start)
        self.service_card.add_button(self.b_stop)
        self.cad_card = CadCard(probe)
        self.license_card = StatusCard("授权")
        self.license_card.add_button(button("查看授权", "quiet", lambda: self.action.emit("license")))
        self.client_card = StatusCard("AI 客户端")
        self.client_card.add_button(button("接入方法", "quiet", lambda: self.action.emit("clients")))
        self.command_hint = label("还没装 /cad 命令。", "muted")
        self.b_command = button("去安装", "quiet", lambda: self.action.emit("clients"))
        hint = row(self.command_hint, self.b_command, None)
        self.client_card.body.insertLayout(3, hint)
        self.set_command_missing(False)
        for i, item in enumerate((self.service_card, self.cad_card, self.license_card, self.client_card)):
            grid.addWidget(item, i // 2, i % 2)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        lay.addLayout(grid)

        # AI 正在做什么
        frame, box = card(label("AI 正在做什么", "section"))
        self.running = label("")
        box.addWidget(self.running)
        self.table = FitTable(0, 5)
        self.table.setHorizontalHeaderLabels(["时间", "做了什么", "结果", "用时", "失败原因"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.table.setWordWrap(True)
        header = self.table.horizontalHeader()
        for column in range(4):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(1, 190)
        self.table.setVisible(False)
        box.addWidget(self.table)
        lay.addWidget(frame)
        self._shown_calls: Any = None

        # 拆解和进度
        self.plan_card, box = card(label("拆解和进度", "section"))
        self.plan_work = Background(self, "读取拆解表")
        self.plan: overview.Plan | None = None
        self.plan_text = label("", select=True)
        box.addWidget(self.plan_text)
        self.plan_table = FitTable(0, 6)
        self.plan_table.setHorizontalHeaderLabels(["零件", "作用", "关键尺寸", "材料", "数量", "状态"])
        self.plan_table.verticalHeader().setVisible(False)
        self.plan_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.plan_table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.plan_table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.plan_table.setWordWrap(True)
        for column in range(6):
            self.plan_table.horizontalHeader().setSectionResizeMode(
                column, QHeaderView.ResizeMode.Stretch if column in (1, 2) else QHeaderView.ResizeMode.ResizeToContents)
        box.addWidget(self.plan_table)
        self.plan_steps = label("", select=True)
        box.addWidget(self.plan_steps)
        self.b_plan = button("打开拆解表", on_click=lambda: self.plan and self.plan.file and open_path(self.plan.file))
        box.addLayout(row(self.b_plan, None))
        self.plan_card.setVisible(False)
        lay.addWidget(self.plan_card)

        # 图纸保存位置
        frame, box = card(label("图纸保存在哪里", "section"))
        self.folder_note = label("由 AI 软件指定目录。AI 开始画图后，最近的项目文件夹会列在这里。", "muted")
        box.addWidget(self.folder_note)
        self.folder_box = QVBoxLayout()
        self.folder_box.setSpacing(4)
        box.addLayout(self.folder_box)
        self.folders: list[overview.Folder] = []
        self._folder_key: list = []
        self.folder_buttons: list = []
        self.thumbnails: list[ThumbnailButton] = []
        self.viewer: ThumbnailDialog | None = None
        lay.addWidget(frame)
        lay.addStretch(1)

        self.timer = QTimer(self)
        self.timer.timeout.connect(lambda: self.isVisible() and self.update_activity())
        self.timer.start(1000)

    # ---------- 总状态 ----------
    def show_state(self, situation: overview.Situation, license_text: str, url: str = "") -> str:
        """刷新横幅和卡片，返回设计软件连接摘要。situation.cad 由本页按服务状态自己算。"""
        state = overview.status(situation)
        if state != self.current:
            self.current = state
            self.headline.setText(state.title)
            self.headline.setStyleSheet(f"color: {theme.TONES[state.tone]};")
            self.detail.setText(soft(state.detail))
            self.banner.setStyleSheet(f"QFrame#card {{ background: {theme.TINTS[state.tone]}; border-color: {theme.BORDER}; }}")
            for item in self.action_buttons:
                item.hide()
                item.deleteLater()
            self.action_buttons = []
            for i, (key, text) in enumerate(state.actions):
                item = button(text, "" if i else "primary", lambda k=key: self.action.emit(k))
                self.actions.insertWidget(i, item)
                self.action_buttons.append(item)
        service = {"running": ("ok", "运行中"), "starting": ("busy", "启动中"), "stopping": ("busy", "正在停止"),
                   "stopped": ("bad", "启动失败") if situation.error else ("off", "已停止")}[situation.service]
        self.service_card.set(*service, url if situation.service == "running" else "")
        alive = situation.service in ("running", "starting")
        self.b_start.setVisible(not alive)
        self.b_start.setEnabled(situation.service != "stopping")
        self.b_stop.setVisible(alive)
        self.license_card.set("ok" if situation.licensed else "bad",
                              "已授权" if situation.licensed else "未激活",
                              license_text if situation.licensed else situation.license_reason)
        self._client_card(situation.http)

    def _client_card(self, http: bool) -> None:
        if not http:
            self.client_card.set("off", "各自启动", "AI 软件自己启动 CadMCP，这里看不到它在做什么")
        elif self.called:
            self.client_card.set("ok", "已经在用", f"最近一次调用：{time.strftime('%H:%M', time.localtime(self.last_call))}")
        else:
            self.client_card.set("off", "还没收到调用", "打开 CadMCP 以来，还没有 AI 调用过")

    def set_command_missing(self, missing: bool) -> None:
        self.command_hint.setVisible(missing)
        self.b_command.setVisible(missing)

    def set_pending(self, count: int) -> None:
        self.pending.setVisible(count > 0)
        self.pending_text.setText(f"有 {count} 项设计等你审核签署")

    # ---------- AI 调用 ----------
    def update_activity(self) -> None:
        running, recent = self.calls()
        now = self.now()
        self.busy = bool(running)
        if running or recent:
            self.called = True
            self.last_call = max(c.started for c in [*running, *recent])
        if running:
            lines = [f"▶ {self._what(c)}　已用时 {overview.duration(max(0, now - c.started))}"
                     + ("" if i == 0 else "（排队或同时进行）") for i, c in enumerate(running)]
            self.running.setText("\n".join(lines))
            self.running.setStyleSheet(f"color: {theme.PRIMARY}; font-weight: bold;")
        else:
            self.running.setText("现在没有正在执行的操作。" if recent else "还没有 AI 的操作记录。")
            self.running.setStyleSheet(f"color: {theme.MUTED};")
        if recent != self._shown_calls:
            self._shown_calls = list(recent)
            self.table.setVisible(bool(recent))
            self.table.setRowCount(len(recent))
            for i, call in enumerate(recent):
                cells = (time.strftime("%H:%M:%S", time.localtime(call.started)), self._what(call),
                         "成功" if call.ok else "失败", overview.duration(call.seconds), "" if call.ok else call.error)
                for j, text in enumerate(cells):
                    item = QTableWidgetItem(text if len(text) <= 120 else text[:120] + "…（全文见日志页）")
                    item.setToolTip(text)
                    if j in (2, 4):
                        item.setForeground(QColor(theme.OK if call.ok else theme.BAD))
                    self.table.setItem(i, j, item)
            self.table.fit()

    @staticmethod
    def _what(call) -> str:
        return overview.tool_name(call.tool) + (f"：{call.subject}" if call.subject else "")

    # ---------- 拆解和进度 ----------
    def show_plan(self, plan: overview.Plan | None, error=None) -> None:
        if error is not None or plan == self.plan:  # 读不出时后台任务已记日志，保留原来的显示
            return
        self.plan = plan
        self.plan_card.setVisible(plan is not None)
        if plan is None:
            return
        self.plan_text.setText(soft("\n".join([f"{plan.project}：{plan.request}", *(f"· {n}" for n in plan.needs)])))
        self.plan_table.setRowCount(len(plan.items))
        for i, cells in enumerate(plan.items):
            for j, text in enumerate(cells):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                if j == 5:
                    item.setForeground(QColor(theme.OK if text == "已建好" else theme.MUTED))
                self.plan_table.setItem(i, j, item)
        self.plan_table.fit()
        lines = [f"{'✓' if done else '○'} {text}" for text, done in plan.steps]
        if plan.priorities:
            lines += ["", "四项原则，请核对：", *(f"· {p}" for p in plan.priorities)]
        if plan.assumptions:
            lines += ["", "AI 假定的值，请核对：", *(f"· {a}" for a in plan.assumptions)]
        self.plan_steps.setText(soft("\n".join(lines)))
        self.b_plan.setVisible(plan.file is not None)

    # ---------- 图纸位置 ----------
    def refresh_folders(self) -> None:
        if not self.plan_work.active:
            place = self.settings.node_config, self.settings.workspace
            self.plan_work.run(lambda: overview.latest_plan(*place), self.show_plan)
        if not self.folder_work.active:
            node, workspace = self.settings.node_config, self.settings.workspace
            images = self.images

            def work():
                found = overview.recent_folders(node, workspace)
                return found, {f.path: images.first(f.thumbnails) for f in found}

            self.folder_work.run(work, self._folders)

    def _folders(self, result, error) -> None:
        if error is not None:
            self.folder_note.setText("读不出最近的项目文件夹：" + soft(message(error)))
            return
        found, pictures = result
        self.folder_note.setText("由 AI 软件指定目录。最近的项目：" if found else
                                 "由 AI 软件指定目录。AI 开始画图后，最近的项目文件夹会列在这里。")
        key = [(f, pictures[f.path] and pictures[f.path].key) for f in found]
        if key == self._folder_key:
            return
        self._folder_key, self.folders = key, found
        while self.folder_box.count():
            if widget := self.folder_box.takeAt(0).widget():
                widget.hide()
                widget.deleteLater()
        self.folder_buttons = []
        self.thumbnails = []
        for folder in found:
            holder = QWidget()
            line = QBoxLayout(QBoxLayout.Direction.LeftToRight, holder)
            line.setContentsMargins(0, 4, 0, 4)
            line.setSpacing(12)
            if picture := pictures[folder.path]:
                thumb = ThumbnailButton(picture)
                thumb.clicked.connect(lambda _=False, p=picture, f=folder.path: self.enlarge(p, f))
                self.thumbnails.append(thumb)
                line.addWidget(thumb)
            names = QVBoxLayout()
            names.setSpacing(0)
            names.addStretch(1)
            names.addWidget(ElidedLabel(f"{folder.name}　{time.strftime('%m-%d %H:%M', time.localtime(folder.changed))}"))
            if picture:
                names.addWidget(ElidedLabel(f"图示：{picture.model}"))
            path = ElidedLabel(str(folder.path))
            path.setObjectName("muted")
            names.addWidget(path)
            names.addStretch(1)
            line.addLayout(names, 1)
            open_button = button("打开文件夹", on_click=lambda p=folder.path: open_path(p))
            self.folder_buttons.append(open_button)
            line.addWidget(open_button)
            self.folder_box.addWidget(holder)

    def enlarge(self, picture: Picture, folder) -> None:
        if self.viewer:
            self.viewer.close()
        self.viewer = ThumbnailDialog(picture, folder, self.window())
        self.viewer.show()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self.update_activity()
        self.refresh_folders()
