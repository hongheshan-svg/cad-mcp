"""主窗口（左侧导航、关闭缩到托盘）、设计审核、工作量、图纸信息三页。需要 PySide6。

其他页面在 pages_*.py。"""
from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (QAbstractItemView, QButtonGroup, QCheckBox, QComboBox, QFormLayout, QGridLayout, QHBoxLayout,
                               QHeaderView, QInputDialog, QLineEdit, QMainWindow, QPlainTextEdit, QPushButton,
                               QScrollArea, QStackedWidget, QSystemTrayIcon, QTableWidget, QTableWidgetItem, QVBoxLayout,
                               QWidget)

from .. import __version__, drawing_info
from ..drawing_info import DrawingInfo
from ..errors import CadError
from . import review, theme, workload
from .widgets import (AutoText, Background, button, card, FitTable, label, message, open_path, page_layout, row, soft)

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


class NavButton(QPushButton):
    """导航项，右侧可以带数字角标或“未保存”圆点。"""

    def __init__(self, text: str):
        super().__init__(text)
        self.setProperty("kind", "nav")
        self.setCheckable(True)
        self.badge = ""

    def set_badge(self, badge: str) -> None:
        if badge != self.badge:
            self.badge = badge
            self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        if not self.badge:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        width = max(18, painter.fontMetrics().horizontalAdvance(self.badge) + 10)
        box = QRectF(self.width() - width - 8, (self.height() - 18) / 2, width, 18)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(theme.BAD if self.badge.isdigit() else theme.WARN))
        if self.badge == "•":
            painter.drawEllipse(QRectF(self.width() - 18, (self.height() - 8) / 2, 8, 8))
        else:
            painter.drawRoundedRect(box, 9, 9)
            painter.setPen(QColor("#ffffff"))
            painter.drawText(box, Qt.AlignmentFlag.AlignCenter, self.badge)
        painter.end()


class Shell(QWidget):
    """左侧导航 + 右侧内容。"""

    def __init__(self, pages: list[tuple[str, str, QWidget]], footer: list[QWidget] | None = None):
        super().__init__()
        self.keys = [key for key, _, _ in pages]
        self.pages = {key: page for key, _, page in pages}
        self.buttons: dict[str, NavButton] = {}
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        side = QWidget()
        side.setObjectName("sidebar")
        side.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        side.setFixedWidth(160)
        nav = QVBoxLayout(side)
        nav.setContentsMargins(10, 14, 10, 12)
        nav.setSpacing(2)
        brand = label("CadMCP", "brand")
        brand.setContentsMargins(12, 0, 0, 0)
        nav.addWidget(brand)
        self.version = label(f"版本 {__version__}", "muted", select=True)
        self.version.setContentsMargins(12, 0, 0, 10)
        nav.addWidget(self.version)
        self.stack = QStackedWidget()
        group = QButtonGroup(self)
        for key, title, page in pages:
            item = NavButton(title)
            item.clicked.connect(lambda _=False, k=key: self.go(k))
            group.addButton(item)
            nav.addWidget(item)
            self.buttons[key] = item
            self.stack.addWidget(page)
        nav.addStretch(1)
        for widget in footer or []:
            nav.addWidget(widget)
        outer.addWidget(side)
        outer.addWidget(self.stack, 1)
        self.go(self.keys[0])

    def go(self, key: str) -> None:
        self.buttons[key].setChecked(True)
        self.stack.setCurrentWidget(self.pages[key])

    def current(self) -> str:
        return self.keys[self.stack.currentIndex()]

    def set_badge(self, key: str, badge: str) -> None:
        self.buttons[key].set_badge(badge)


class WorkloadPage(QWidget):
    """“工作量”页：已正式发布的零件、装配、图纸数量，按月和按项目列出。"""

    COLUMNS = ("发布次数", "新做零件", "新做装配", "新做图纸", "改版零件", "改版装配", "改版图纸")

    def __init__(self, location: Callable[[], Path], today: Callable[[], date] = date.today,
                 projects: Callable[[], list[Path]] = list):
        super().__init__()
        self.location, self.today, self.extra = location, today, projects
        self.releases: list[workload.Release] = []
        self.bad = 0
        self.work = Background(self, "工作量统计")
        lay = page_layout(self, "工作量")
        self.period = QComboBox()
        for text, key in workload.PERIODS:
            self.period.addItem(text, key)
        self.b_refresh = button("刷新")
        lay.addLayout(row(label("统计时间", wrap=False), self.period, self.b_refresh, None))
        frame, box = card()
        self.total = label("", "section")
        box.addWidget(self.total)
        lay.addWidget(frame)
        self.months, self.projects = self._table("月份"), self._table("项目")
        for title, table in (("按月", self.months), ("按项目", self.projects)):
            lay.addWidget(label(title, "section"))
            lay.addWidget(table)
        self.note = label("", "muted")
        lay.addWidget(self.note)
        lay.addStretch(1)
        self.period.currentIndexChanged.connect(self._show)
        self.b_refresh.clicked.connect(lambda *_: self.refresh())
        self._show()

    def _table(self, first: str) -> QTableWidget:
        table = FitTable(0, 1 + len(self.COLUMNS))
        table.setHorizontalHeaderLabels([first, *(f"{c[:2]}\n{c[2:]}" for c in self.COLUMNS)])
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
            self.note.setText(f"统计不了：{message(error)}")
            return
        self.releases, self.bad = found
        self._show()

    def _show(self, *_) -> None:
        start = workload.since(self.period.currentData(), self.today())
        total, months, projects, simulated = workload.summarize(self.releases, start)
        n, r = total.new, total.revised
        self.total.setText(
            f"已完成：{len(total.projects)} 个项目，发布 {total.releases} 次\n"
            f"新做：零件 {n['part']} 个，装配 {n['assembly']} 个，图纸 {n['drawing']} 张\n"
            f"改版：零件 {r['part']} 个，装配 {r['assembly']} 个，图纸 {r['drawing']} 张")
        for table, rows in ((self.months, months), (self.projects, projects)):
            table.setRowCount(len(rows))
            for i, (name, totals) in enumerate(rows.items()):
                for j, text in enumerate((name, *totals.cells())):
                    item = QTableWidgetItem(text)
                    if j:
                        item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                    table.setItem(i, j, item)
            table.fit()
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
        lay = page_layout(self, "图纸信息", max_width=720)
        lay.addWidget(label("决定图纸上印什么。保存后从下一张图开始生效。", "muted"))

        frame, box = card(label("标题栏和通用要求", "section"))
        form = QFormLayout()
        form.setVerticalSpacing(8)
        form.setHorizontalSpacing(12)
        box.addLayout(form)
        self.company = QLineEdit()
        self.company.setPlaceholderText("留空 = 用图框模板里的")
        form.addRow("公司名称", self.company)
        self.project_name = QLineEdit()
        self.project_name.setPlaceholderText("留空 = AI 按任务填写")
        form.addRow("项目名称", self.project_name)
        self.choices = {}
        for key, text, options in (("general_tolerance", "未注尺寸公差", drawing_info.GENERAL_TOLERANCES),
                                   ("general_geometric_tolerance", "未注几何公差", drawing_info.GEOMETRIC_TOLERANCES),
                                   ("surface_finish", "其余粗糙度", drawing_info.ROUGHNESS)):
            combo = QComboBox()
            combo.addItem("默认", "")
            for option in options:
                combo.addItem(option, option)
            combo.setMaximumWidth(260)
            self.choices[key] = combo
            form.addRow(text, combo)
        lay.addWidget(frame)

        frame, box = card(label("图纸命名规范", "section"))
        form = QFormLayout()
        form.setVerticalSpacing(8)
        form.setHorizontalSpacing(12)
        box.addLayout(form)
        self.part_no_format = QLineEdit()
        self.part_no_format.setPlaceholderText("例如 J9901-##-###，留空 = 不限定")
        form.addRow("图号格式", self.part_no_format)
        self.file_naming = QComboBox()
        self.file_naming.addItem("不限定", "")
        for option in drawing_info.FILE_NAMINGS:
            self.file_naming.addItem(option.replace("{", "").replace("}", ""), option)
        self.file_naming.setMaximumWidth(260)
        form.addRow("文件名", self.file_naming)
        box.addWidget(label("# 代表一位数字，@ 代表一个字母，其余照写；零件和装配格式不同时用逗号隔开。", "muted"))
        self.example = label("", select=True)
        box.addWidget(self.example)
        box.addWidget(label("只管以后新建的零件和装配；工程图默认与模型同名；标准件、外购件和已有文件不改名。"
                            "走“设计审核”流程签署过的方案，图纸名字按方案里的，不会被这个规则拦下。", "muted"))
        lay.addWidget(frame)
        self.part_no_format.textChanged.connect(self._show_example)
        self.file_naming.currentIndexChanged.connect(self._show_example)

        frame, box = card(label("图纸上显示", "section"))
        grid = QGridLayout()
        self.checks = {}
        for i, (key, text) in enumerate(self.CHECKS):
            self.checks[key] = QCheckBox(text)
            grid.addWidget(self.checks[key], i, 0)
        box.addLayout(grid)
        lay.addWidget(frame)

        frame, box = card(label("附加技术要求", "section"))
        self.notes = QPlainTextEdit()
        self.notes.setPlaceholderText("每行一条，会加到每张图的技术要求末尾，不用写序号")
        self.notes.setFixedHeight(90)
        box.addWidget(self.notes)
        box.addWidget(label("自定义标题栏栏目", "section"))
        self.fields = QPlainTextEdit()
        self.fields.setPlaceholderText("每行一项：属性名=内容")
        self.fields.setFixedHeight(90)
        box.addWidget(self.fields)
        box.addWidget(label("属性名要和公司图框模板里链接的名称一致。", "muted"))
        lay.addWidget(frame)
        lay.addWidget(label("设计人固定为 AI；审核、批准由本人签，不能在这里预先填写。项目名称、公差和粗糙度：AI 为某张图单独指定时以那张图为准。"
                            "公司名称和自定义栏目要图框模板里有对应的属性链接才会印出来。", "muted"))
        lay.addStretch(1)

        bar = QWidget()
        self.b_save, self.b_reset = button("保存", "primary"), button("恢复默认")
        self.status = label("")
        line = row(self.b_save, self.b_reset, self.status)
        line.setStretch(2, 1)
        line.setContentsMargins(20, 8, 20, 12)
        bar.setLayout(line)
        self.layout().addWidget(bar)
        self.b_save.clicked.connect(lambda *_: self.save())
        self.b_reset.clicked.connect(lambda *_: self.reset())
        try:
            self.show_info(DrawingInfo.load(self.path))
        except CadError as exc:
            self.show_info(DrawingInfo())
            self.status.setText(f"{exc.message}。下面显示的是默认值，保存后覆盖原文件。")

    def show_info(self, info: DrawingInfo) -> None:
        self.company.setText(info.company)
        self.project_name.setText(info.project_name)
        self.part_no_format.setText(info.part_no_format)
        self.file_naming.setCurrentIndex(max(0, self.file_naming.findData(info.file_naming)))
        self._show_example()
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
                           project_name=self.project_name.text().strip(),
                           part_no_format=self.part_no_format.text().strip(), file_naming=self.file_naming.currentData(),
                           notes=list(dict.fromkeys(filter(None, map(str.strip, self.notes.toPlainText().splitlines())))),
                           **{k: box.currentData() for k, box in self.choices.items()},
                           **{k: check.isChecked() for k, check in self.checks.items()})

    def _show_example(self, *_) -> None:
        info = DrawingInfo(part_no_format=self.part_no_format.text().strip(), file_naming=self.file_naming.currentData())
        text = "" if info.problems() else drawing_info.example(info)
        self.example.setText(f"示例：{text}" if text else "")
        self.example.setVisible(bool(text))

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


GATE_HEADS = ("需求门", "方案门", "图纸门")
_WORDS = {"requirements": "需求", "concept": "方案", "stations": "工位布置", "inputs": "原始资料",
          "drawing-package": "签审图纸", "approval-concept": "方案签署", "drawings": "图纸"}
_ITEM = re.compile(r"^(【[^】]*】)?\[([a-z_0-9]+)\] ([^：]*)：(.*)$", re.S)
_LEVEL = re.compile(r"^(  )\[(error|warning|pending)\] ", re.M)
_LEVELS = {"error": "错误", "warning": "警告", "pending": "待确认"}


def gate_text(row: dict[str, Any]) -> str:
    """审批门状态的通俗说法（完整原文在单元格提示里）。"""
    text = review.describe(row).replace("缺少对象，尚不能审查", "资料不齐").replace("尚未生成签审包", "还没出签审图")
    if row["status"] == "invalid":
        text = "已失效，改过：" + "、".join(
            re.sub(r"[a-z][a-z\-]+", lambda m: _WORDS.get(m[0], m[0]), c) for c in row.get("changed", []))
    return text


def split_review(opened: review.Opened) -> tuple[str, str]:
    """审查内容拆成 (给工程师看的正文, 技术详情)。只把校验码行挪走、级别换成中文，其余一字不删。"""
    bound = [f"  {name}: {value}" for name, value in opened.review.bound.items()]
    lines = opened.text.split("\n")
    body = [line for line in lines[1:] if line not in bound]
    gate = opened.review.gate
    head = f"项目 {opened.project.name} —— {review.GATE_TITLES[gate]}审查"
    text = _LEVEL.sub(lambda m: f"{m[1]}[{_LEVELS[m[2]]}] ", "\n".join([head, *body]))
    codes = [f"{m[2]}  {m[3]}" for r in opened.review.pending if (m := _ITEM.match(r["text"]))]
    detail = [lines[0], "校验码：", *bound]
    if codes:
        detail += ["待确认条目的内部编号和位置：", *(f"  {c}" for c in codes)]
    return text, "\n".join(detail)


def item_text(text: str) -> tuple[str, str]:
    """条目原文拆成 (正文, 位置)；不认识的格式原样返回。"""
    if m := _ITEM.match(text):
        return (m[1] or "") + m[4], m[3]
    return text, ""


class ReviewPage(QWidget):
    """设计项目和审批门状态；打开审查、逐条作答、填姓名后签署。规则全部在 design/approval.py。"""

    COLUMNS = ("项目", *GATE_HEADS)
    GATES = ("requirements", "concept", "drawings")

    def __init__(self, location: Callable[[], Path], on_overview: Callable[[list], None] | None = None,
                 ask_code: Callable[[str], str | None] | None = None):
        super().__init__()
        self.location = location  # 设计项目根目录（随设置变化）
        self.on_overview = on_overview
        self.ask_code = ask_code or self._ask_code
        self.work = Background(self, "设计审核后台任务")
        self.opened: review.Opened | None = None
        self.items: list[tuple[str, QComboBox, QLineEdit]] = []
        self.limits: QCheckBox | None = None
        self.rows: list[dict[str, Any]] = []
        self._refreshing = False
        self._busy = False

        root = page_layout(self, "", scroll=False)
        self.b_refresh, self.b_open = button("刷新"), button("打开审查", "primary")
        self.b_files = button("打开图纸")
        root.addLayout(row(label("设计审核", "title", wrap=False), None, self.b_refresh, self.b_open, self.b_files))
        self.hint = label("", "muted")
        root.addWidget(self.hint)
        self.table = FitTable(0, len(self.COLUMNS), max_rows=4)
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setWordWrap(True)
        root.addWidget(self.table)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        root.addWidget(self.scroll, 1)
        self.name = QLineEdit()
        self.name.setPlaceholderText("填你本人的姓名")
        self.name.setMaximumWidth(260)
        self.b_sign = button("签署", "primary")
        root.addLayout(row(label("签署工程师姓名", wrap=False), self.name, self.b_sign, None))
        self.status = label("")
        root.addWidget(self.status)

        self.b_refresh.clicked.connect(lambda: self.refresh())
        self.b_open.clicked.connect(lambda *_: self.open_selected())
        self.table.cellDoubleClicked.connect(lambda *_: self.open_selected())
        self.b_sign.clicked.connect(lambda *_: self.sign())
        self.b_files.clicked.connect(lambda *_: self.open_files())
        self.name.textChanged.connect(self._update_sign)
        self._clear()
        self.table.fit()

    def _body(self) -> tuple[QWidget, QVBoxLayout]:
        """滚动区的新内容：审查正文 + 技术详情开关。整页往下读，读完就是作答区。"""
        body = QWidget()
        body.setObjectName("pageBody")
        lay = QVBoxLayout(body)
        lay.setContentsMargins(0, 0, 8, 0)
        lay.setSpacing(10)
        lay.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.text = AutoText("审查内容：工艺量及来源、假定值、异常清单。")
        lay.addWidget(self.text)
        self.details = AutoText()
        self.details.setVisible(False)
        self.b_details = button("▸ 技术详情（校验码、内部编号）", "quiet", self._toggle_details)
        self.b_details.setVisible(False)
        lay.addWidget(self.b_details)
        lay.addWidget(self.details)
        return body, lay

    def _toggle_details(self) -> None:
        show = self.details.isHidden()
        self.details.setVisible(show)
        self.b_details.setText(("▾" if show else "▸") + self.b_details.text()[1:])

    # ---------- 列表 ----------
    def refresh(self) -> None:
        if self._refreshing:
            return
        self._refreshing = True
        self.work.run(lambda: review.overviews(self.location()), self._show_rows)

    def _show_rows(self, rows, error) -> None:
        self._refreshing = False
        if error:
            self.status.setText("读取设计项目失败：" + message(error))
            return
        selected = self.selection()
        self.rows = rows
        self.table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            gates = [row["gates"].get(g) for g in self.GATES]
            cells = [(row["name"], row["name"], None)]
            cells += [(gate_text(g), review.describe(g), g) if g else (row["error"] or "不适用",) * 2 + (None,)
                      for g in gates]
            for c, (value, tip, gate) in enumerate(cells):
                item = QTableWidgetItem(value)
                item.setToolTip(tip)
                if gate:
                    if gate["status"] == "valid":
                        item.setForeground(QColor(theme.OK))
                    elif gate["status"] == "invalid":
                        item.setForeground(QColor(theme.BAD))
                    elif gate["signable"] and not gate.get("optional"):
                        item.setForeground(QColor(theme.WARN))
                self.table.setItem(r, c, item)
        self.table.fit()
        if selected:
            self.select(*selected)
        self.hint.setText("点选某个项目的某一道门，再点“打开审查”。" if rows else
                          soft(f"还没有设计项目。AI 做整套设备设计时会出现在这里（{self.location()}）。"))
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
        self.b_files.setEnabled(False)
        self.scroll.setWidget(self._body()[0])
        self._update_sign()

    def open_selected(self) -> None:
        if target := self.selection():
            self.open(*target)

    def open(self, project: str, gate: str) -> None:
        if self._busy:
            return
        self._clear()
        self._busy = True
        self.status.setText(f"正在检查 {project} …")
        self._update_sign()
        self.work.run(lambda: review.open_review(self.location(), project, gate), self._show_review)

    def _show_review(self, opened, error) -> None:
        self._busy = False
        if error:
            self.status.setText("不能签署：" + message(error))
            return
        self.opened = opened
        self.b_files.setEnabled(opened.review.gate == "drawings")
        box, lay = self._body()
        text, detail = split_review(opened)
        self.text.setPlainText(text)
        self.details.setPlainText(detail)
        self.b_details.setVisible(True)
        pending = opened.review.pending
        confirm = [r for r in pending if r["kind"] in ("confirm", "drawing")]
        limits = [r for r in pending if r["kind"] == "limit"]
        lay.addWidget(label(f"须逐条作答的未决项和图纸：{len(confirm)} 条", "section"))
        for number, item in enumerate(confirm, 1):
            frame, inner = card()
            body, where = item_text(item["text"])
            inner.addWidget(label(f"[{number}/{len(confirm)}] {soft(body)}"))
            if where:
                inner.addWidget(label(soft(f"位置：{where}"), "muted"))
            frame.setToolTip(item["text"])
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
            self.items.append((item["key"], choice, reason))
        if limits:
            group, inner = card(label(f"平台固定的能力限制说明：{len(limits)} 条，需工程师自行复核", "section"))
            for item in limits:
                body, where = item_text(item["text"])
                inner.addWidget(label(soft("• " + body + (f"（位置：{where}）" if where else ""))))
            self.limits = QCheckBox("阅读以上全部说明后一次确认：接受")
            self.limits.toggled.connect(self._update_sign)
            inner.addWidget(self.limits)
            lay.addWidget(group)
        self.scroll.setWidget(box)
        self.status.setText("请从上到下看完，逐条作答、填写姓名后签署。任一条“退回”则不签署。")
        self._update_sign()

    def open_files(self) -> None:
        if self.opened:
            for path in review.drawing_files(self.opened):
                open_path(path)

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
            text = "未签署：" + message(error)
            if isinstance(error, CadError) and error.code == "CHECKS_NOT_PASSED":
                self._clear()  # 对象变了：旧内容作废，重新打开审查
                text += "\n已清除旧的审查内容，请重新“打开审查”。"
        else:
            gate = review.GATE_TITLES[result["gate"]]
            text = f"已签署：{result['project']} 的{gate}门，签署人 {result['by']}"
            self._clear()
        self.status.setText(text)
        self._update_sign()
        self.refresh()
