"""各页共用的部件：后台任务、卡片、按钮、自动换行和自动长高的文字。需要 PySide6。"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QObject, QSize, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea, QSizePolicy, QTableWidget,
                               QTextEdit, QVBoxLayout, QWidget)

from ..errors import CadError

log = logging.getLogger("cadmcp")


class Background(QObject):
    """审查、统计等可能耗时：放后台线程，结果经信号回到界面线程。"""

    finished = Signal(object, object, object)

    def __init__(self, parent: QObject | None = None, label: str = "后台任务"):
        super().__init__(parent)
        self.label = label
        self.active = 0
        self.finished.connect(self._deliver)

    def run(self, work: Callable[[], Any], done: Callable[[Any, Exception | None], None]) -> None:
        self.active += 1

        def target():
            try:
                result, error = work(), None
            except Exception as exc:  # noqa: BLE001  交给界面显示
                if not isinstance(exc, CadError):
                    log.exception("%s失败", self.label)
                result, error = None, exc
            self.finished.emit(done, result, error)
        threading.Thread(target=target, name="cadmcp-ui", daemon=True).start()

    def _deliver(self, done, result, error) -> None:
        self.active -= 1
        done(result, error)


def message(error: Exception) -> str:
    if isinstance(error, CadError):
        return error.message + (f"\n{error.hint}" if error.hint else "")
    return f"{type(error).__name__}: {error}"


def soft(text: str) -> str:
    """长路径没有空格，标签换不了行：在分隔符后面放零宽空格。只用于显示。"""
    return text.replace("/", "/\u200b").replace("\\", "\\\u200b").replace("_", "_\u200b")


def label(text: str = "", name: str = "", wrap: bool = True, select: bool = False) -> QLabel:
    out = QLabel()
    out.setTextFormat(Qt.TextFormat.PlainText)  # 项目名、错误信息等来自外面，不当富文本解析
    out.setText(text)
    out.setWordWrap(wrap)
    if name:
        out.setObjectName(name)
    if select:
        out.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return out


def button(text: str, kind: str = "", on_click: Callable[[], Any] | None = None) -> QPushButton:
    out = QPushButton(text)
    if kind:
        out.setProperty("kind", kind)
    if on_click:
        out.clicked.connect(lambda *_: on_click())
    return out


def card(*items: QWidget, spacing: int = 8) -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame()
    frame.setObjectName("card")
    lay = QVBoxLayout(frame)
    lay.setContentsMargins(16, 14, 16, 14)
    lay.setSpacing(spacing)
    for item in items:
        lay.addWidget(item)
    return frame, lay


def row(*items: QWidget | None, spacing: int = 8) -> QHBoxLayout:
    """None = 弹性空白。"""
    lay = QHBoxLayout()
    lay.setSpacing(spacing)
    for item in items:
        if item is None:
            lay.addStretch(1)
        else:
            lay.addWidget(item)
    return lay


def page_layout(page: QWidget, title: str, scroll: bool = True, max_width: int = 0) -> QVBoxLayout:
    """一页的骨架：标题 + 内容。scroll=True 时整页可滚动；max_width 限制内容宽度，表单不拉满整行。"""
    page.setObjectName("page")
    page.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
    outer = QVBoxLayout(page)
    outer.setContentsMargins(0, 0, 0, 0)
    body = QWidget()
    body.setObjectName("pageBody")
    lay = QVBoxLayout(body)
    lay.setContentsMargins(20, 16, 20, 16)
    lay.setSpacing(12)
    if max_width:
        body.setMaximumWidth(max_width)
    if scroll:
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setWidget(body)
        outer.addWidget(area)
    else:
        outer.addWidget(body)
    if title:
        lay.addWidget(label(title, "title"))
    return lay


class AutoText(QTextEdit):
    """只读纯文本，高度跟着内容长，自己不滚动（由外层整页滚动），长路径也能折行。"""

    def __init__(self, placeholder: str = ""):
        super().__init__()
        self.setReadOnly(True)
        self.setAcceptRichText(False)
        self.setPlaceholderText(placeholder)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.document().documentLayout().documentSizeChanged.connect(lambda *_: self._fit())
        self._fit()

    def _fit(self) -> None:
        height = int(self.document().size().height()) if self.toPlainText() else self.fontMetrics().lineSpacing() * 2
        self.setFixedHeight(height + 14)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._fit()


class ElidedLabel(QLabel):
    """一行放不下时中间省略，完整内容在提示里。"""

    def __init__(self, text: str = ""):
        super().__init__()
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.full = ""
        self.set_full(text)

    def set_full(self, text: str) -> None:
        self.full = text
        self.setToolTip(text)
        self._elide()

    def _elide(self) -> None:
        self.setText(self.fontMetrics().elidedText(self.full, Qt.TextElideMode.ElideMiddle, max(self.width(), 40)))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._elide()

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(40, super().minimumSizeHint().height())


class FitTable(QTableWidget):
    """高度跟着内容走的表格；列宽变了（换行变多）会重新量。max_rows > 0 时超过的行在表内滚动。"""

    def __init__(self, rows: int, columns: int, max_rows: int = 0):
        super().__init__(rows, columns)
        self.max_rows = max_rows
        self.verticalHeader().setMinimumSectionSize(30)

    def fit(self) -> None:
        self.resizeRowsToContents()
        rows = self.rowCount() if not self.max_rows else min(self.rowCount(), self.max_rows)
        height = self.horizontalHeader().sizeHint().height() + sum(self.rowHeight(i) for i in range(rows))
        if self.horizontalScrollBar().maximum() > 0:
            height += self.horizontalScrollBar().sizeHint().height()
        height += 2 * self.frameWidth() + 2
        if height != self.maximumHeight():
            self.setFixedHeight(height)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.fit()


def open_path(path) -> None:
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
