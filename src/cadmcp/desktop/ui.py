"""桌面程序里需要单独测试的 Qt 部件：关闭缩到托盘的主窗口、设计审核页。需要 PySide6。"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QFormLayout, QFrame, QGroupBox, QHBoxLayout, QHeaderView,
                               QInputDialog, QLabel, QLineEdit, QMainWindow, QPlainTextEdit, QPushButton, QScrollArea,
                               QSplitter, QSystemTrayIcon, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from .. import drawing_info
from ..drawing_info import DrawingInfo
from ..errors import CadError
from . import cad_status, provision, review, workload

log = logging.getLogger("cadmcp")


class MainWindow(QMainWindow):
    """点关闭：有系统托盘就缩到托盘（服务继续运行，首次提示）；没有托盘就最小化，窗口始终找得回来。"""

    def __init__(self, tray: Any = None, tray_available: Callable[[], bool] = QSystemTrayIcon.isSystemTrayAvailable):
        super().__init__()
        self.tray = tray
        self.tray_available = tray_available
        self.quitting = False  # 退出菜单、系统注销时放行关闭
        self.hinted = False

    def closeEvent(self, event) -> None:  # noqa: N802
        if self.quitting:
            event.accept()
            return
        event.ignore()
        if self.tray is None or not self.tray_available():
            self.showMinimized()
            return
        self.hide()
        if not self.hinted:
            self.hinted = True
            self.tray.showMessage("CadMCP 仍在后台运行", "可从右下角托盘图标重新打开；托盘菜单“退出”才会关闭服务。",
                                  QSystemTrayIcon.MessageIcon.Information, 4000)

    def bring_up(self) -> None:
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()


class _Background(QObject):
    """审查和展开可能耗时：放后台线程，结果经信号回到界面线程。"""

    finished = Signal(object, object, object)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self.active = 0
        self.finished.connect(self._deliver)

    def run(self, work: Callable[[], Any], done: Callable[[Any, Exception | None], None]) -> None:
        self.active += 1

        def target():
            try:
                result, error = work(), None
            except Exception as exc:  # noqa: BLE001  交给界面显示
                if not isinstance(exc, CadError):
                    log.exception("设计审核后台任务失败")
                result, error = None, exc
            self.finished.emit(done, result, error)
        threading.Thread(target=target, name="cadmcp-review", daemon=True).start()

    def _deliver(self, done, result, error) -> None:
        self.active -= 1
        done(result, error)


def _message(error: Exception) -> str:
    if isinstance(error, CadError):
        return error.message + (f"\n{error.hint}" if error.hint else "")
    return f"{type(error).__name__}: {error}"


class CadStatusTable(QTableWidget):
    """“状态”页：各机械设计软件是否已连接。进程表在后台线程查，不卡界面。"""

    COLORS = {"connected": "#2e7d32", "failed": "#c62828", "closed": "#b26a00"}

    def __init__(self, probe: Callable[[], tuple[list[str], set[str] | None]] | None = None):
        super().__init__(0, 3)
        self.probe = probe or (lambda: (provision.detect_solidworks(), cad_status.running_processes()))
        self.found: tuple[list[str], set[str] | None] = ([], None)
        self.rows: list[cad_status.CadRow] | None = None
        self.background = _Background(self)
        self.setHorizontalHeaderLabels(["机械设计软件", "连接状态", "说明"])
        self.verticalHeader().setVisible(False)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setWordWrap(True)
        header = self.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.setMaximumHeight(170)

    def scan(self) -> None:
        """重新查本机装了、开着哪些软件；上一次还没查完就跳过。"""
        if not self.background.active:
            self.background.run(self.probe, self._scanned)

    def _scanned(self, found, error) -> None:
        if error is None:
            self.found = found

    def show_status(self, service: Any) -> str:
        """按服务当前状态刷新，返回一句话摘要（托盘提示用）。"""
        rows = cad_status.cad_rows(service, *self.found)
        if rows != self.rows:
            self.rows = rows
            shown = rows or [cad_status.CadRow("没有检测到", "off", "—", "没有找到 SolidWorks；其他软件在“设置”页的 CAD 节点配置里添加")]
            self.setRowCount(len(shown))
            for i, row in enumerate(shown):
                for j, text in enumerate((row.name, row.label, row.detail)):
                    item = QTableWidgetItem(text)
                    item.setToolTip(text)
                    if j == 1 and row.state in self.COLORS:
                        item.setForeground(QColor(self.COLORS[row.state]))
                    self.setItem(i, j, item)
            self.resizeRowsToContents()
        return cad_status.summary(rows)


class WorkloadPage(QWidget):
    """“工作量”页：已正式发布的零件、装配、图纸数量，按月和按项目列出。"""

    COLUMNS = ("发布次数", "新做零件", "新做装配", "新做图纸", "改版零件", "改版装配", "改版图纸")

    def __init__(self, location: Callable[[], Path], today: Callable[[], date] = date.today,
                 projects: Callable[[], list[Path]] = list):
        super().__init__()
        self.location, self.today, self.extra = location, today, projects
        self.releases: list[workload.Release] = []
        self.bad = 0
        self.work = _Background(self)
        outer = QVBoxLayout(self)
        top = QHBoxLayout()
        self.period = QComboBox()
        for label, key in workload.PERIODS:
            self.period.addItem(label, key)
        self.b_refresh = QPushButton("刷新")
        top.addWidget(QLabel("统计时间"))
        top.addWidget(self.period)
        top.addWidget(self.b_refresh)
        top.addStretch(1)
        outer.addLayout(top)
        self.total = QLabel()
        self.total.setWordWrap(True)
        outer.addWidget(self.total)
        self.months, self.projects = self._table("月份"), self._table("项目")
        for title, table in (("按月", self.months), ("按项目", self.projects)):
            outer.addWidget(QLabel(title))
            outer.addWidget(table, 1)
        self.note = QLabel()
        self.note.setWordWrap(True)
        outer.addWidget(self.note)
        self.period.currentIndexChanged.connect(self._show)
        self.b_refresh.clicked.connect(self.refresh)
        self._show()

    def _table(self, first: str) -> QTableWidget:
        table = QTableWidget(0, 1 + len(self.COLUMNS))
        table.setHorizontalHeaderLabels([first, *self.COLUMNS])
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        return table

    def showEvent(self, event) -> None:  # noqa: N802  切到这一页时更新
        super().showEvent(event)
        self.refresh()

    def refresh(self) -> None:
        if not self.work.active:
            self.work.run(lambda: workload.scan(self.location(), self.extra()), self._scanned)

    def _scanned(self, found, error) -> None:
        if error is not None:
            self.note.setText(f"统计不了：{_message(error)}")
            return
        self.releases, self.bad = found
        self._show()

    def _show(self, *_) -> None:
        start = workload.since(self.period.currentData(), self.today())
        total, months, projects, simulated = workload.summarize(self.releases, start)
        n, r = total.new, total.revised
        self.total.setText(
            f"已完成：<b>{len(total.projects)}</b> 个项目，发布 <b>{total.releases}</b> 次<br>"
            f"新做：零件 <b>{n['part']}</b> 个，装配 <b>{n['assembly']}</b> 个，图纸 <b>{n['drawing']}</b> 张<br>"
            f"改版：零件 <b>{r['part']}</b> 个，装配 <b>{r['assembly']}</b> 个，图纸 <b>{r['drawing']}</b> 张")
        for table, rows in ((self.months, months), (self.projects, projects)):
            table.setRowCount(len(rows))
            for i, (name, totals) in enumerate(rows.items()):
                for j, text in enumerate((name, *totals.cells())):
                    item = QTableWidgetItem(text)
                    if j:
                        item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                    table.setItem(i, j, item)
        notes = ["只统计正式发布的；再次发布但内容没变的不算改版。"]
        if simulated:
            notes.append(f"另有 {simulated} 次模拟发布（没有连接真实软件）没有计入。")
        if self.bad:
            notes.append(f"有 {self.bad} 个发布归档读不出来，没有计入，详见日志。")
        self.note.setText("".join(notes))


class DrawingInfoPage(QWidget):
    """“图纸信息”页：图纸上显示哪些内容。保存后下一张图生效，不用重启服务。"""

    CHECKS = (("show_mass", "重量（标题栏）"), ("show_surface_treatment", "表面处理（标题栏；技术要求里仍会写）"),
              ("show_fit_deviations", "配合尺寸的极限偏差数值"), ("show_hole_callouts", "孔标注"),
              ("show_bom", "装配图明细表"), ("show_balloons", "装配图零件序号"))

    def __init__(self, path: Path | None = None):
        super().__init__()
        self.path = path or drawing_info.info_path()
        outer = QVBoxLayout(self)
        body = QWidget()
        form = QFormLayout(body)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

        self.company = QLineEdit()
        self.company.setPlaceholderText("留空 = 用图框模板里的")
        form.addRow("公司名称", self.company)
        self.choices = {}
        for key, label, options in (("general_tolerance", "未注尺寸公差", drawing_info.GENERAL_TOLERANCES),
                                    ("general_geometric_tolerance", "未注几何公差", drawing_info.GEOMETRIC_TOLERANCES),
                                    ("surface_finish", "其余粗糙度", drawing_info.ROUGHNESS)):
            box = QComboBox()
            box.addItem("默认", "")
            for option in options:
                box.addItem(option, option)
            self.choices[key] = box
            form.addRow(label, box)
        group = QGroupBox("图纸上显示")
        rows = QVBoxLayout(group)
        self.checks = {}
        for key, label in self.CHECKS:
            self.checks[key] = QCheckBox(label)
            rows.addWidget(self.checks[key])
        form.addRow(group)
        self.notes = QPlainTextEdit()
        self.notes.setPlaceholderText("每行一条，会加到每张图的技术要求末尾，不用写序号")
        self.notes.setMinimumHeight(80)
        form.addRow("附加技术要求", self.notes)
        self.fields = QPlainTextEdit()
        self.fields.setPlaceholderText("每行一项：属性名=内容。属性名要和公司图框模板里链接的名称一致，例如 客户=某某公司")
        self.fields.setMinimumHeight(80)
        form.addRow("自定义标题栏栏目", self.fields)
        hint = QLabel("设计人固定为 AI；审核、批准由本人签，不能在这里预先填写。公差和粗糙度：AI 为某张图单独指定时以那张图为准。"
                      "公司名称和自定义栏目要图框模板里有对应的属性链接才会印出来。")
        hint.setWordWrap(True)
        outer.addWidget(hint)
        self.status = QLabel()
        self.status.setWordWrap(True)
        outer.addWidget(self.status)
        buttons = QHBoxLayout()
        self.b_save, self.b_reset = QPushButton("保存"), QPushButton("恢复默认")
        buttons.addWidget(self.b_save)
        buttons.addWidget(self.b_reset)
        buttons.addStretch(1)
        outer.addLayout(buttons)
        self.b_save.clicked.connect(self.save)
        self.b_reset.clicked.connect(self.reset)
        try:
            self.show_info(DrawingInfo.load(self.path))
        except CadError as exc:
            self.show_info(DrawingInfo())
            self.status.setText(f"{exc.message}。下面显示的是默认值，保存后覆盖原文件。")

    def show_info(self, info: DrawingInfo) -> None:
        self.company.setText(info.company)
        for key, box in self.choices.items():
            box.setCurrentIndex(max(0, box.findData(getattr(info, key))))
        for key, check in self.checks.items():
            check.setChecked(getattr(info, key))
        self.notes.setPlainText("\n".join(info.notes))
        self.fields.setPlainText("\n".join(f"{k}={v}" for k, v in info.title_fields.items()))

    def read(self) -> DrawingInfo:
        title = {}
        for line in filter(None, map(str.strip, self.fields.toPlainText().replace("＝", "=").splitlines())):
            key, found, value = line.partition("=")
            if not found:
                raise CadError(drawing_info.SPEC_INVALID, f"自定义栏目“{line}”要写成 属性名=内容")
            if key.strip() in title:
                raise CadError(drawing_info.SPEC_INVALID, f"自定义栏目“{key.strip()}”重复")
            title[key.strip()] = value.strip()
        return DrawingInfo(company=self.company.text().strip(), title_fields=title,
                           notes=list(dict.fromkeys(filter(None, map(str.strip, self.notes.toPlainText().splitlines())))),
                           **{k: box.currentData() for k, box in self.choices.items()},
                           **{k: check.isChecked() for k, check in self.checks.items()})

    def save(self) -> None:
        try:
            self.read().save(self.path)
        except (CadError, OSError) as exc:
            self.status.setText(f"没有保存：{exc.message if isinstance(exc, CadError) else exc}")
        else:
            self.status.setText("已保存，从下一张图开始生效；已经出好的图不会变。")

    def reset(self) -> None:
        self.show_info(DrawingInfo())
        self.status.setText("已恢复默认，点“保存”后生效。")


class ReviewPage(QWidget):
    """设计项目和审批门状态；打开审查、逐条作答、填姓名后签署。规则全部在 design/approval.py。"""

    COLUMNS = ("项目", "需求门 requirements", "方案门 concept", "图纸门 drawings")
    GATES = ("requirements", "concept", "drawings")

    def __init__(self, location: Callable[[], Path], on_overview: Callable[[list], None] | None = None,
                 ask_code: Callable[[str], str | None] | None = None):
        super().__init__()
        self.location = location  # 设计项目根目录（随设置变化）
        self.on_overview = on_overview
        self.ask_code = ask_code or self._ask_code
        self.work = _Background(self)
        self.opened: review.Opened | None = None
        self.items: list[tuple[str, QComboBox, QLineEdit]] = []
        self.limits: QCheckBox | None = None
        self.rows: list[dict[str, Any]] = []
        self._refreshing = False
        self._busy = False

        root = QVBoxLayout(self)
        top = QHBoxLayout()
        self.b_refresh, self.b_open = QPushButton("刷新"), QPushButton("打开审查")
        self.hint = QLabel("选中项目的某一道门，再点“打开审查”。")
        top.addWidget(self.hint, 1)
        top.addWidget(self.b_refresh)
        top.addWidget(self.b_open)
        self.b_files = QPushButton("打开图纸")
        top.addWidget(self.b_files)
        root.addLayout(top)
        split = QSplitter(Qt.Orientation.Vertical)
        root.addWidget(split, 1)
        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setWordWrap(True)
        split.addWidget(self.table)
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setPlaceholderText("审查内容：工艺量及来源、假定值、异常清单。")
        split.addWidget(self.text)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        split.addWidget(self.scroll)
        split.setSizes([110, 220, 220])
        bottom = QHBoxLayout()
        bottom.addWidget(QLabel("签署工程师姓名："))
        self.name = QLineEdit()
        bottom.addWidget(self.name, 1)
        self.b_sign = QPushButton("签署")
        bottom.addWidget(self.b_sign)
        root.addLayout(bottom)
        self.status = QLabel()
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        self.b_refresh.clicked.connect(lambda: self.refresh())
        self.b_open.clicked.connect(self.open_selected)
        self.table.cellDoubleClicked.connect(lambda *_: self.open_selected())
        self.b_sign.clicked.connect(self.sign)
        self.b_files.clicked.connect(self.open_files)
        self.name.textChanged.connect(self._update_sign)
        self._clear()

    # ---------- 列表 ----------
    def refresh(self) -> None:
        if self._refreshing:
            return
        self._refreshing = True
        self.work.run(lambda: review.overviews(self.location()), self._show_rows)

    def _show_rows(self, rows, error) -> None:
        self._refreshing = False
        if error:
            self.status.setText("读取设计项目失败：" + _message(error))
            return
        selected = self.selection()
        self.rows = rows
        self.table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            cells = [row["name"], *(review.describe(row["gates"][g]) if g in row["gates"] else row["error"] or "不适用"
                                    for g in self.GATES)]
            for c, value in enumerate(cells):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                self.table.setItem(r, c, item)
        self.table.resizeRowsToContents()
        if selected:
            self.select(*selected)
        self.hint.setText("选中项目的某一道门，再点“打开审查”。" if rows else f"还没有设计项目（{self.location()}）。")
        if self.on_overview:
            self.on_overview(rows)

    def selection(self) -> tuple[str, str] | None:
        r, c = self.table.currentRow(), self.table.currentColumn()
        if r < 0 or self.table.item(r, 0) is None:
            return None
        return self.table.item(r, 0).text(), self.GATES[max(c - 1, 0)]

    def select(self, project: str, gate: str) -> None:
        for r in range(self.table.rowCount()):
            if self.table.item(r, 0).text() == project:
                self.table.setCurrentCell(r, self.GATES.index(gate) + 1)

    # ---------- 审查 ----------
    def _clear(self) -> None:
        self.opened, self.items, self.limits = None, [], None
        self.text.clear()
        self.b_files.setEnabled(False)
        self.scroll.setWidget(QWidget())
        self._update_sign()

    def open_selected(self) -> None:
        if target := self.selection():
            self.open(*target)

    def open(self, project: str, gate: str) -> None:
        if self._busy:
            return
        self._clear()
        self._busy = True
        self.status.setText(f"正在检查并展开 {project} …")
        self._update_sign()
        self.work.run(lambda: review.open_review(self.location(), project, gate), self._show_review)

    def _show_review(self, opened, error) -> None:
        self._busy = False
        if error:
            self.status.setText("不能签署：" + _message(error))
            return
        self.opened = opened
        self.text.setPlainText(opened.text)
        self.b_files.setEnabled(opened.review.gate == "drawings")
        box = QWidget()
        lay = QVBoxLayout(box)
        pending = opened.review.pending
        confirm = [r for r in pending if r["kind"] in ("confirm", "drawing")]
        limits = [r for r in pending if r["kind"] == "limit"]
        lay.addWidget(QLabel(f"须逐条作答的未决项和图纸：{len(confirm)} 条"))
        for number, row in enumerate(confirm, 1):
            frame = QFrame()
            frame.setFrameShape(QFrame.Shape.StyledPanel)
            inner = QVBoxLayout(frame)
            label = QLabel(f"[{number}/{len(confirm)}] {row['text']}")
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            inner.addWidget(label)
            line = QHBoxLayout()
            choice = QComboBox()
            choice.addItems(["（请选择）", "接受", "退回"])
            choice.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
            choice.setMinimumWidth(110)
            reason = QLineEdit()
            reason.setPlaceholderText("接受理由")
            line.addWidget(choice)
            line.addWidget(reason, 1)
            inner.addLayout(line)
            lay.addWidget(frame)
            choice.currentIndexChanged.connect(self._update_sign)
            reason.textChanged.connect(self._update_sign)
            self.items.append((row["key"], choice, reason))
        if limits:
            group = QGroupBox(f"平台固定的能力限制说明：{len(limits)} 条，需工程师自行复核")
            inner = QVBoxLayout(group)
            for row in limits:
                label = QLabel(row["text"])
                label.setTextFormat(Qt.TextFormat.PlainText)
                label.setWordWrap(True)
                inner.addWidget(label)
            self.limits = QCheckBox("阅读以上全部说明后一次确认：接受")
            self.limits.toggled.connect(self._update_sign)
            inner.addWidget(self.limits)
            lay.addWidget(group)
        lay.addStretch(1)
        self.scroll.setWidget(box)
        self.status.setText("请逐条作答、填写姓名后签署。任一条“退回”则不签署。")
        self._update_sign()

    def open_files(self) -> None:
        if self.opened:
            for path in review.drawing_files(self.opened):
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _update_sign(self, *_) -> None:
        answered = all(c.currentIndex() == 2 or (c.currentIndex() == 1 and r.text().strip()) for _, c, r in self.items)
        self.b_sign.setEnabled(bool(self.opened and not self._busy and self.name.text().strip() and answered
                                    and (self.limits is None or self.limits.isChecked())))

    def form(self, code: str) -> review.Form:
        return review.Form(
            decisions={key: choice.currentText() for key, choice, _ in self.items if choice.currentIndex()},
            reasons={key: reason.text() for key, _, reason in self.items},
            limits_accepted=bool(self.limits and self.limits.isChecked()), code=code)

    def _ask_code(self, code: str) -> str | None:
        text, ok = QInputDialog.getText(self, "确认签署", f"确认签署请输入 {code}，取消则不签署：")
        return text if ok else None

    def sign(self) -> None:
        opened = self.opened
        if opened is None or self._busy:
            return
        code = self.ask_code(opened.code)
        if code is None:
            self.status.setText("已取消，未签署。")
            return
        form, by = self.form(code), self.name.text()
        self._busy = True
        self.status.setText("正在复核并保存签署 …")
        self._update_sign()
        self.work.run(lambda: review.sign(opened, by, form), self._signed)

    def _signed(self, result, error) -> None:
        self._busy = False
        if error:
            message = "未签署：" + _message(error)
            if isinstance(error, CadError) and error.code == "CHECKS_NOT_PASSED":
                self._clear()  # 对象变了：旧内容作废，重新打开审查
                message += "\n已清除旧的审查内容，请重新“打开审查”。"
        else:
            message = f"已签署：{result['project']} 的 {result['gate']} 门，签署人 {result['by']}"
            self._clear()
        self.status.setText(message)
        self._update_sign()
        self.refresh()
