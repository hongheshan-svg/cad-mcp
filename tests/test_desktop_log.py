"""“日志”页：只读新增部分、堆栈归入上一条、按级别和关键字筛选、导出诊断包。"""
import os
import time

import pytest

from cadmcp.desktop import core
from cadmcp.desktop.logtail import LogTail, matches


def line(level, message):
    return f"2026-12-23 10:00:00,000 {level} cadmcp: {message}\n"


def append(path, text):
    with path.open("ab") as handle:
        handle.write(text.encode())


def test_reads_only_new_lines_and_keeps_tracebacks_together(tmp_path):
    path = tmp_path / "cadmcp.log"
    tail = LogTail(path)
    assert tail.read() == ([], False)
    append(path, line("INFO", "启动") + line("ERROR", "失败") + "Traceback (most recent call last):\n  boom\n")
    new, reset = tail.read()
    assert [e.level for e in new] == ["INFO", "ERROR"] and "boom" in new[1].text and not reset
    assert tail.read() == ([], False)
    append(path, line("WARNING", "慢")[:-10])  # 写到一半的行先不显示
    assert tail.read() == ([], False)
    append(path, line("WARNING", "慢")[-10:])
    assert [e.level for e in tail.read()[0]] == ["WARNING"]
    append(path, "  续行\n")
    assert tail.read() == ([], True) and tail.entries[-1].text.endswith("续行")


def test_starts_near_the_end_and_survives_rotation(tmp_path):
    path = tmp_path / "cadmcp.log"
    append(path, "".join(line("INFO", f"第{i}条") for i in range(2000)))
    tail = LogTail(path, tail_bytes=1000, keep=10)
    new, _ = tail.read()
    assert new[-1].text.endswith("第1999条") and len(tail.entries) == 10 and all(e.text.startswith("2026") for e in new)
    os.replace(path, tmp_path / "cadmcp.log.1")
    append(path, line("INFO", "新文件"))
    new, reset = tail.read()
    assert reset and [e.text[-3:] for e in tail.entries] == ["新文件"]


def test_filter_by_level_and_text(tmp_path):
    path = tmp_path / "cadmcp.log"
    append(path, line("INFO", "启动") + line("ERROR", "失败") + "  File compile.py\n")
    tail = LogTail(path)
    tail.read()
    assert [matches(e, serious_only=True) for e in tail.entries] == [False, True]
    assert [matches(e, query="COMPILE") for e in tail.entries] == [False, True]


@pytest.fixture(scope="module")
def qapp():
    pytest.importorskip("PySide6")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def test_page_filters_appends_copies_and_exports(qapp, tmp_path, monkeypatch):
    from PySide6.QtGui import QGuiApplication

    from cadmcp.desktop import diagnostics
    from cadmcp.desktop.pages_log import LogPage

    path = tmp_path / "cadmcp.log"
    settings = core.Settings(token="SECRET-TOKEN-1234567890abcdef")
    append(path, line("INFO", f"地址 {settings.token}") + line("ERROR", "失败"))
    page = LogPage(settings, path=lambda: path, ask_target=lambda suggested: str(tmp_path / "诊断.zip"))
    page.poll()
    assert "地址" in page.view.toPlainText() and "失败" in page.view.toPlainText()
    page.level.setCurrentIndex(1)
    assert "地址" not in page.view.toPlainText()
    append(path, line("INFO", "又一条") + line("WARNING", "注意"))
    page.poll()
    assert "注意" in page.view.toPlainText() and "又一条" not in page.view.toPlainText()
    page.level.setCurrentIndex(0)
    page.search.setText("又一")
    assert page.view.toPlainText().endswith("又一条") and "失败" not in page.view.toPlainText()
    page.b_copy.click()
    assert "注意" in QGuiApplication.clipboard().text() and settings.token not in QGuiApplication.clipboard().text()

    def export():
        page.b_export.click()
        deadline = time.time() + 30
        while page.work.active and time.time() < deadline:
            qapp.processEvents()
            time.sleep(0.01)

    monkeypatch.setattr(diagnostics, "export_diagnostics", lambda target, s: target)
    export()
    assert "已保存" in page.status.text() and not page.b_show.isHidden() and page.b_export.isEnabled()

    def broken(target, s):
        raise OSError("磁盘满了")

    monkeypatch.setattr(diagnostics, "export_diagnostics", broken)
    export()
    assert "导出失败" in page.status.text() and "磁盘满了" in page.status.text()
