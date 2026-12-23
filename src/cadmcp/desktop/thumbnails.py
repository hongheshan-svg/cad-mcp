"""首页的成品缩略图：后台线程里读图，小图点开看大图。需要 PySide6。"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QIcon, QImage, QImageReader, QPainter, QPixmap
from PySide6.QtWidgets import QDialog, QPushButton, QVBoxLayout, QWidget

from .overview import THUMBNAIL
from .widgets import button, label, open_path, row

SMALL = QSize(120, 90)
_MAX_BYTES, _MAX_SIDE = 20_000_000, 8000


@dataclass(frozen=True)
class Picture:
    path: Path
    changed: float
    image: QImage = field(compare=False)

    @property
    def model(self) -> str:
        return self.path.name[:-len(THUMBNAIL)]

    @property
    def key(self) -> tuple[Path, float]:
        return self.path, self.changed


class ThumbnailLoader:
    """在后台线程里用（QImage 可以跨线程，QPixmap 不行）。读过且没改的不重读。"""

    def __init__(self) -> None:
        self.cache: dict[Path, Picture] = {}

    def load(self, path: Path, changed: float) -> Picture | None:
        if (hit := self.cache.get(path)) and hit.changed == changed:
            return hit
        try:
            if path.stat().st_size > _MAX_BYTES:
                return None
            reader = QImageReader(str(path))
            size = reader.size()
            if size.width() > _MAX_SIDE or size.height() > _MAX_SIDE:
                return None
            image = reader.read()
        except OSError:
            return None
        if image.isNull():  # 正在写或已损坏：下一轮再试
            return None
        self.cache[path] = out = Picture(path, changed, image)
        return out

    def first(self, candidates: Sequence[tuple[Path, float]]) -> Picture | None:
        for path, changed in candidates:
            if picture := self.load(path, changed):
                return picture
        return None


def fitted(image: QImage, box: QSize, ratio: float) -> QPixmap:
    """按比例缩进 box（逻辑像素），按屏幕缩放倍数取像素，高分屏下清晰。"""
    out = QPixmap.fromImage(image.scaled(box * ratio, Qt.AspectRatioMode.KeepAspectRatio,
                                         Qt.TransformationMode.SmoothTransformation))
    out.setDevicePixelRatio(ratio)
    return out


class ThumbnailButton(QPushButton):
    def __init__(self, picture: Picture):
        super().__init__()
        self.picture = picture
        self.setProperty("kind", "thumb")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(f"{picture.model}（点击放大）")
        self.setFixedSize(SMALL + QSize(6, 6))
        self.setIconSize(SMALL)
        self.setIcon(QIcon(fitted(picture.image, SMALL, self.devicePixelRatioF())))


class _Canvas(QWidget):
    def __init__(self, image: QImage):
        super().__init__()
        self.image = image
        self.setMinimumSize(320, 240)

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.fillRect(self.rect(), Qt.GlobalColor.white)
        pixmap = fitted(self.image, self.size(), self.devicePixelRatioF())
        size = pixmap.deviceIndependentSize()
        painter.drawPixmap(int((self.width() - size.width()) / 2), int((self.height() - size.height()) / 2), pixmap)
        painter.end()


class ThumbnailDialog(QDialog):
    def __init__(self, picture: Picture, folder: Path, parent: QWidget | None = None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.setWindowTitle(f"{folder.name} —— {picture.model}")
        lay = QVBoxLayout(self)
        self.canvas = _Canvas(picture.image)
        lay.addWidget(self.canvas, 1)
        lay.addWidget(label(picture.model, "section"))
        self.b_folder = button("打开文件夹", "primary", lambda: open_path(folder))
        lay.addLayout(row(None, self.b_folder, button("关闭", on_click=self.close)))
        screen = (parent or self).screen().availableGeometry()
        self.resize(min(840, screen.width() - 40), min(720, screen.height() - 60))
