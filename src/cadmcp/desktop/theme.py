"""界面样式：颜色常量、QSS 和固定的浅色调色板。系统开深色模式时也用浅色，免得黑底黑字。尺寸一律用逻辑像素，随系统缩放。"""
from __future__ import annotations

import sys

from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QApplication

PRIMARY = "#1f5fa8"
PRIMARY_HOVER = "#1a5292"
PRIMARY_SOFT = "#e8f0fa"
TEXT = "#1f2933"
MUTED = "#5f6b7a"
BORDER = "#d9dee5"
PAGE = "#f4f6f8"
CARD = "#ffffff"
OK = "#1e7b34"
WARN = "#9a5b00"
BAD = "#c0262d"
OFF = "#6b7785"
TONES = {"ok": OK, "warn": WARN, "bad": BAD, "off": OFF, "busy": PRIMARY}
TINTS = {"ok": "#eaf6ec", "warn": "#fdf3e1", "bad": "#fdecec", "off": "#eceff3", "busy": PRIMARY_SOFT}

QSS = f"""
QWidget {{ color: {TEXT}; font-size: 13px; }}
QMainWindow, QWidget#page, QWidget#pageBody, QDialog, QMessageBox {{ background: {PAGE}; }}
QScrollArea {{ background: transparent; border: none; }}
QWidget#sidebar {{ background: {CARD}; border-right: 1px solid {BORDER}; }}
QLabel {{ background: transparent; }}
QLabel#brand {{ font-size: 17px; font-weight: bold; color: {PRIMARY}; }}
QLabel#title {{ font-size: 18px; font-weight: bold; }}
QLabel#section {{ font-size: 14px; font-weight: bold; }}
QLabel#headline {{ font-size: 20px; font-weight: bold; }}
QLabel#muted {{ color: {MUTED}; font-size: 12px; }}
QFrame#card {{ background: {CARD}; border: 1px solid {BORDER}; border-radius: 8px; }}
QPushButton {{ background: {CARD}; border: 1px solid #b9c2cd; border-radius: 5px; padding: 6px 14px; min-height: 18px; }}
QPushButton:hover {{ border-color: {PRIMARY}; background: {PRIMARY_SOFT}; }}
QPushButton:pressed {{ background: #d7e5f6; }}
QPushButton:focus {{ border-color: {PRIMARY}; }}
QPushButton:disabled {{ color: #9aa3ae; background: #eef0f3; border-color: {BORDER}; }}
QPushButton[kind="primary"] {{ background: {PRIMARY}; border-color: {PRIMARY}; color: white; font-weight: bold; }}
QPushButton[kind="primary"]:hover {{ background: {PRIMARY_HOVER}; }}
QPushButton[kind="primary"]:disabled {{ background: #a9bdd6; border-color: #a9bdd6; color: white; }}
QPushButton[kind="quiet"] {{ background: transparent; border: none; color: {MUTED}; padding: 4px 0; text-align: left; }}
QPushButton[kind="quiet"]:hover {{ color: {PRIMARY}; text-decoration: underline; }}
QPushButton[kind="quiet"]:disabled {{ color: #b0b8c2; }}
QPushButton[kind="thumb"] {{ background: white; border: 1px solid {BORDER}; border-radius: 4px; padding: 2px; }}
QPushButton[kind="thumb"]:hover {{ border-color: {PRIMARY}; background: white; }}
QPushButton[kind="nav"] {{ background: transparent; border: none; border-radius: 6px; padding: 9px 12px; text-align: left; }}
QPushButton[kind="nav"]:hover {{ background: #f0f3f7; }}
QPushButton[kind="nav"]:checked {{ background: {PRIMARY_SOFT}; color: {PRIMARY}; font-weight: bold; }}
QLineEdit, QPlainTextEdit, QTextEdit {{ background: {CARD}; border: 1px solid #b9c2cd; border-radius: 5px; padding: 4px 6px;
    selection-background-color: {PRIMARY}; selection-color: white; }}
QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus {{ border-color: {PRIMARY}; }}
QLineEdit:disabled {{ background: #eef0f3; }}
QTableWidget {{ background: {CARD}; border: 1px solid {BORDER}; gridline-color: #e9ecf0; border-radius: 4px; }}
QTableWidget::item:selected {{ background: {PRIMARY}; color: white; }}
QHeaderView::section {{ background: #eef1f5; border: none; border-right: 1px solid {BORDER};
    border-bottom: 1px solid {BORDER}; padding: 5px 6px; font-weight: bold; }}
QToolTip {{ background: {CARD}; color: {TEXT}; border: 1px solid {BORDER}; padding: 4px; }}
QMenu {{ background: {CARD}; border: 1px solid {BORDER}; }}
QMenu::item {{ padding: 5px 22px; }}
QMenu::item:selected {{ background: {PRIMARY_SOFT}; }}
QMenu::item:disabled {{ color: #9aa3ae; }}
"""


def palette() -> QPalette:
    p = QPalette()
    roles = QPalette.ColorRole
    for role, color in ((roles.Window, PAGE), (roles.WindowText, TEXT), (roles.Base, CARD), (roles.AlternateBase, "#f7f8fa"),
                        (roles.Text, TEXT), (roles.Button, "#f0f2f5"), (roles.ButtonText, TEXT), (roles.Highlight, PRIMARY),
                        (roles.HighlightedText, "#ffffff"), (roles.ToolTipBase, CARD), (roles.ToolTipText, TEXT),
                        (roles.PlaceholderText, "#7b8794"), (roles.Link, PRIMARY), (roles.Light, "#ffffff"),
                        (roles.Midlight, "#e6e9ed"), (roles.Mid, "#b9c2cd"), (roles.Dark, "#8a95a3")):
        p.setColor(role, QColor(color))
    for role in (roles.WindowText, roles.Text, roles.ButtonText):
        p.setColor(QPalette.ColorGroup.Disabled, role, QColor("#9aa3ae"))
    return p


def apply(app: QApplication) -> None:
    app.setStyle("Fusion")
    app.setPalette(palette())
    if sys.platform == "win32":
        font = QFont("Microsoft YaHei UI")
        font.setPixelSize(13)
        app.setFont(font)
    app.setStyleSheet(QSS)
