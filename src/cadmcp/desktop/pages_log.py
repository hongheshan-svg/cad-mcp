"""“日志”页：看日志末尾、按级别筛选和搜索、复制、导出诊断包。需要 PySide6。"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtGui import QColor, QFontDatabase, QGuiApplication, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import QCheckBox, QComboBox, QFileDialog, QLineEdit, QPlainTextEdit, QWidget

from . import diagnostics, theme
from .core import Settings, log_path
from .logtail import Entry, LogTail, matches
from .widgets import Background, button, label, message, open_path, page_layout, row, soft

COLORS = {"WARNING": theme.WARN, "ERROR": theme.BAD, "CRITICAL": theme.BAD}


class LogPage(QWidget):
    def __init__(self, settings: Settings, path: Callable[[], Path] = log_path,
                 ask_target: Callable[[Path], str] | None = None):
        super().__init__()
        self.settings, self.path = settings, path
        self.ask_target = ask_target or self._ask_target
        self.tail = LogTail(path())
        self.exported: Path | None = None
        self.work = Background(self, "导出诊断包")
        lay = page_layout(self, "日志", scroll=False)
        self.level = QComboBox()
        self.level.addItem("全部", False)
        self.level.addItem("只看警告和错误", True)
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索日志内容")
        self.search.setClearButtonEnabled(True)
        self.follow = QCheckBox("自动滚到最新")
        self.follow.setChecked(True)
        top = row(self.level, self.search, self.follow)
        top.setStretch(1, 1)
        lay.addLayout(top)
        self.view = QPlainTextEdit()
        self.view.setReadOnly(True)
        self.view.setMaximumBlockCount(20000)
        self.view.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.view.setPlaceholderText("还没有日志。")
        lay.addWidget(self.view, 1)
        self.b_folder = button("打开日志目录", on_click=self.open_folder)
        self.b_copy = button("复制最近日志", on_click=self.copy_recent)
        self.b_export = button("导出诊断包", "primary", self.export)
        lay.addLayout(row(self.b_folder, self.b_copy, None, self.b_export))
        self.status = label("出问题时点“导出诊断包”，把生成的文件发给我们。", "muted", select=True)
        self.b_show = button("打开所在文件夹", on_click=lambda: self.exported and open_path(self.exported.parent))
        self.b_show.setVisible(False)
        bottom = row(self.status, self.b_show)
        bottom.setStretch(0, 1)
        lay.addLayout(bottom)
        self.level.currentIndexChanged.connect(self.redraw)
        self.search.textChanged.connect(self.redraw)
        self.follow.toggled.connect(lambda on: on and self._to_end())
        self.timer = QTimer(self)
        self.timer.timeout.connect(lambda: self.isVisible() and self.poll())
        self.timer.start(1500)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self.poll()
        if self.follow.isChecked():
            self._to_end()

    def poll(self) -> None:
        new, redraw = self.tail.read()
        if redraw:
            self.redraw()
        elif new:
            self._append(new)

    def redraw(self, *_) -> None:
        self.view.clear()
        self._append(self.tail.entries)

    def _append(self, entries: list[Entry]) -> None:
        serious, query = self.level.currentData(), self.search.text()
        shown = [e for e in entries if matches(e, serious, query)]
        if not shown:
            return
        bar = self.view.verticalScrollBar()
        at = bar.value()
        cursor = QTextCursor(self.view.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.beginEditBlock()
        for entry in shown:
            style = QTextCharFormat()
            style.setForeground(QColor(COLORS.get(entry.level, theme.TEXT)))
            if not self.view.document().isEmpty():
                cursor.insertBlock()
            cursor.insertText(entry.text, style)
        cursor.endEditBlock()
        if self.follow.isChecked():
            self._to_end()
        else:
            bar.setValue(at)

    def _to_end(self) -> None:
        bar = self.view.verticalScrollBar()
        bar.setValue(bar.maximum())

    def open_folder(self) -> None:
        self.path().parent.mkdir(parents=True, exist_ok=True)
        open_path(self.path().parent)

    def copy_recent(self) -> None:
        self.poll()
        text = self.tail.recent()
        if self.settings.token:
            text = text.replace(self.settings.token, "<令牌>")
        QGuiApplication.clipboard().setText(text)
        self.status.setText("最近的日志已复制，可以直接粘贴发给我们。" if text else "还没有日志。")

    def _ask_target(self, suggested: Path) -> str:
        return QFileDialog.getSaveFileName(self, "诊断包存到哪里", str(suggested), "压缩包 (*.zip)")[0]

    def export(self) -> None:
        if self.work.active:
            return
        desktop = Path.home() / "Desktop"
        suggested = (desktop if desktop.is_dir() else Path.home()) / f"CadMCP诊断包-{datetime.now():%Y%m%d-%H%M}.zip"
        target = self.ask_target(suggested)
        if not target:
            return
        self.b_export.setEnabled(False)
        self.b_show.setVisible(False)
        self.status.setText("正在导出诊断包…")
        self.work.run(lambda: diagnostics.export_diagnostics(Path(target), self.settings), self._exported)

    def _exported(self, path, error) -> None:
        self.b_export.setEnabled(True)
        if error is not None:
            self.status.setText("导出失败：" + message(error) + "。可以改用“复制最近日志”。")
            return
        self.exported = Path(path)
        self.status.setText("诊断包已保存：" + soft(str(path)))
        self.b_show.setVisible(True)
