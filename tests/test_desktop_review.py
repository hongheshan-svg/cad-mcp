"""设计审核：逻辑层（不依赖 Qt）和界面层（Qt offscreen，没装 PySide6 时跳过）。"""
import os
import time

import pytest

import design_flow as flow

from cadmcp.desktop import review
from cadmcp.design import approval
from cadmcp.errors import CadError
from cadmcp.gateway import server
from cadmcp.gateway.service import CadService
from cadmcp.registry import catalog, modules


@pytest.fixture()
def project(tmp_path, monkeypatch):
    """一个待签 requirements 门的示例项目，返回设计项目根目录。"""
    flow.needs_geometry()
    flow.write_module(tmp_path / "templates")
    modules.configure_roots([modules.ModuleRoot(tmp_path / "templates")])
    catalog.use(None)
    (tmp_path / "in").mkdir()
    (tmp_path / "policy.yaml").write_text(f"read_allow: ['{tmp_path / 'in'}']\n", encoding="utf-8")
    service = CadService.from_config(None, str(tmp_path / "policy.yaml"), str(tmp_path / "ws"))
    monkeypatch.setattr(server, "_svc", service)
    assert server.cad_project_begin(project="Demo", files=_files(tmp_path))["ok"]
    _put("requirements", flow.requirements())
    yield tmp_path / "design"
    modules.configure_roots()
    catalog.use(None)


def _files(tmp):
    tool = server.mcp._tool_manager.get_tool("cad_project_begin")
    return tool.fn_metadata.validate_arguments(dict(project="Demo", files=flow.inputs(tmp / "in")))["files"]


def _put(kind, value):
    current = server.cad_project_get(project="Demo", part=kind)
    out = server.cad_project_put(project="Demo", kind=kind, value=value,
                                 base_digest=current.get("digest") if current["ok"] else None)
    assert out["ok"], out


def changed_requirements():
    value = flow.requirements()
    value["acceptance"][0]["criterion"] = "工件不松动"
    return value


def answers(opened, **extra):
    pending = opened.review.pending
    return review.Form(decisions={r["key"]: "接受" for r in pending}, reasons={r["key"]: "现场复核" for r in pending},
                       limits_accepted=True, code=opened.code, **extra)


def state(root, gate="requirements"):
    return review.overview(root, "Demo")["gates"][gate]


def test_project_list_shows_gate_state_and_what_changed(project):
    assert review.project_names(project) == ["Demo"]
    assert state(project)["status"] == "unsigned" and state(project)["signable"]
    assert not state(project, "concept")["signable"] and "缺少对象" in review.describe(state(project, "concept"))
    opened = review.open_review(project, "Demo", "requirements")
    assert "节拍：30" in opened.text and "假定值" in opened.text and "异常清单" in opened.text
    review.sign(opened, "张工", answers(opened))
    assert state(project)["status"] == "valid" and review.describe(state(project)).startswith("有效（张工")
    _put("requirements", changed_requirements())
    row = state(project)
    assert row["status"] == "invalid" and "requirements" in row["changed"]
    assert "已失效" in review.describe(row) and "requirements" in review.describe(row)


@pytest.mark.parametrize("change,word", [
    (dict(limits_accepted=False), "能力限制说明未确认"),
    (dict(code="nope"), "确认码不符"),
])
def test_incomplete_answers_are_not_signed(project, change, word):
    opened = review.open_review(project, "Demo", "requirements")
    form = answers(opened)
    for name, value in change.items():
        setattr(form, name, value)
    if not any(r["kind"] == "limit" for r in opened.review.pending) and "limits_accepted" in change:
        pytest.skip("该门没有能力限制说明")
    with pytest.raises(CadError, match=word):
        review.sign(opened, "张工", form)
    assert state(project)["status"] == "unsigned"


def test_name_is_required_and_ai_cannot_sign(project):
    opened = review.open_review(project, "Demo", "requirements")
    for name in ("", "  ", "AI"):
        with pytest.raises(CadError, match="签署工程师"):
            review.sign(opened, name, answers(opened))


def test_objects_changed_during_review_are_not_signed(project):
    opened = review.open_review(project, "Demo", "requirements")
    _put("requirements", changed_requirements())
    with pytest.raises(CadError, match="发生变化"):
        review.sign(opened, "张工", answers(opened))
    assert state(project)["status"] == "unsigned"


def _confirm_items(monkeypatch, count):
    real = approval.run

    def crowded(value):
        findings, derived = real(value)
        extra = [dict(level="pending", code="brand_new_code", path=f"x[{i}]", message="m", fix="f",
                      gate="requirements") for i in range(count)]
        return findings + extra, derived

    monkeypatch.setattr(approval, "run", crowded)


def test_each_item_needs_accept_and_reason(project, monkeypatch):
    _confirm_items(monkeypatch, 2)
    opened = review.open_review(project, "Demo", "requirements")
    keys = [r["key"] for r in opened.review.pending if r["kind"] == "confirm"]
    assert len(keys) >= 2
    for edit, word in ((("decisions", "退回"), "退回"), (("decisions", ""), "没有输入"), (("reasons", " "), "没有写理由")):
        form = answers(opened)
        getattr(form, edit[0])[keys[-1]] = edit[1]
        with pytest.raises(CadError, match=word):
            review.sign(opened, "张工", form)
    assert not (project / "Demo" / "approval-requirements.json").exists()


def test_more_than_twenty_items_cannot_be_opened(project, monkeypatch):
    _confirm_items(monkeypatch, 21)
    with pytest.raises(CadError, match="超过 20"):
        review.open_review(project, "Demo", "requirements")


def test_new_pending_review_is_announced_once(project, tmp_path):
    seen = review.Pending(tmp_path / "seen.json")
    assert seen.new(review.overviews(project)) == [("Demo", "requirements")]
    assert seen.new(review.overviews(project)) == []
    _put("requirements", changed_requirements())  # 仍未签：不重复提醒
    assert review.Pending(tmp_path / "seen.json").new(review.overviews(project)) == []
    opened = review.open_review(project, "Demo", "requirements")
    review.sign(opened, "张工", answers(opened))
    assert seen.new(review.overviews(project)) == []
    _put("requirements", flow.requirements())  # 签过后失效：再提醒一次
    assert seen.new(review.overviews(project)) == [("Demo", "requirements")]


def test_mcp_and_http_layers_cannot_sign():
    """签署只从终端和桌面审核页进入：服务端代码不引用签署函数。"""
    from pathlib import Path

    package = Path(approval.__file__).parents[1]
    for path in [*(package / "gateway").glob("*.py"), package / "design" / "check.py"]:
        source = path.read_text(encoding="utf-8")
        assert not any(text in source for text in ("approval.sign", "approval.submit", "desktop.review")), path


def test_review_logic_needs_no_qt():
    import subprocess
    import sys

    code = "import sys, cadmcp.desktop.review; assert not [m for m in sys.modules if m.startswith('PySide6')]"
    subprocess.run([sys.executable, "-c", code], check=True)


# ---------------- 界面 ----------------
@pytest.fixture(scope="module")
def qapp():
    pytest.importorskip("PySide6")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def pump(qapp, page):
    deadline = time.time() + 120
    while page.work.active and time.time() < deadline:
        qapp.processEvents()
        time.sleep(0.01)
    qapp.processEvents()
    assert not page.work.active


class Tray:
    def __init__(self):
        self.messages = []

    def showMessage(self, *args):  # noqa: N802
        self.messages.append(args)


def test_close_hides_to_tray_and_hints_once(qapp):
    from cadmcp.desktop.ui import MainWindow

    tray = Tray()
    win = MainWindow(tray, tray_available=lambda: True)
    for _ in range(2):
        win.show()
        assert not win.close() and not win.isVisible()
    assert len(tray.messages) == 1
    win.bring_up()
    assert win.isVisible() and not win.isMinimized()
    win.quitting = True
    assert win.close()


def test_close_without_tray_only_minimizes(qapp):
    from cadmcp.desktop.ui import MainWindow

    win = MainWindow(Tray(), tray_available=lambda: False)
    win.show()
    assert not win.close()
    assert win.isVisible() and win.isMinimized()
    win.bring_up()
    assert not win.isMinimized()
    win.quitting = True
    win.close()


def opened_page(qapp, root, code=None):
    from cadmcp.desktop.ui import ReviewPage

    page = ReviewPage(lambda: root, ask_code=code or (lambda value: value))
    page.refresh()
    pump(qapp, page)
    assert page.table.rowCount() == 1 and "未签" in page.table.item(0, 1).text()
    page.select("Demo", "requirements")
    page.open_selected()
    pump(qapp, page)
    assert page.opened is not None, page.status.text()
    return page


def fill(page, choice=1):
    for _, combo, reason in page.items:
        combo.setCurrentIndex(choice)
        reason.setText("现场复核")
    if page.limits:
        page.limits.setChecked(True)
    page.name.setText("张工")


def test_page_requires_every_answer_then_signs(qapp, project, monkeypatch):
    _confirm_items(monkeypatch, 2)
    page = opened_page(qapp, project)
    assert len(page.items) >= 2 and "节拍：30" in page.text.toPlainText()
    page.name.setText("张工")
    assert not page.b_sign.isEnabled()
    fill(page)
    page.items[0][2].setText("")
    assert not page.b_sign.isEnabled()
    page.items[0][2].setText("现场复核")
    page.b_sign.click()
    pump(qapp, page)
    assert "已签署" in page.status.text() and state(project)["status"] == "valid"
    assert page.table.item(0, 1).text().startswith("有效")


def test_page_refuses_rejected_item_and_cancelled_code(qapp, project, monkeypatch):
    _confirm_items(monkeypatch, 1)
    page = opened_page(qapp, project)
    fill(page, choice=2)
    page.b_sign.click()
    pump(qapp, page)
    assert "退回" in page.status.text() and state(project)["status"] == "unsigned"
    page.ask_code = lambda value: None
    fill(page)
    page.sign()
    assert "取消" in page.status.text() and state(project)["status"] == "unsigned"


def test_page_refuses_and_clears_when_objects_changed(qapp, project):
    page = opened_page(qapp, project)
    fill(page)
    _put("requirements", changed_requirements())
    page.b_sign.click()
    pump(qapp, page)
    assert "发生变化" in page.status.text() and page.opened is None and not page.items
    assert state(project)["status"] == "unsigned"
