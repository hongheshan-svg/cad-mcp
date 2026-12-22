"""“工作量”页：只从正式发布的归档统计已完成的工作量。"""
import json
import os
from datetime import date

import pytest

from cadmcp.desktop import workload


def release(root, project, rev, day, items, ext=("sldprt", "sldasm", "slddrw"), **extra):
    """items: {名称: (种类, spec)}"""
    folder = root / project / rev
    folder.mkdir(parents=True)
    kinds = dict(zip(workload.KINDS, ext))
    for name, (_, spec) in items.items():
        (folder / f"{name}.spec.json").write_text(json.dumps(spec), encoding="utf-8")
    (folder / "change_report.json").write_text(json.dumps({
        "project": project, "revision": rev, "models": [{"name": n, "kind": k} for n, (k, _) in items.items()],
        "published_files": {n: f"{n}.{kinds[k]}" for n, (k, _) in items.items()},
        "revision_history": [{"rev": rev, "date": day}], "history": [{"t": day + "T10:00:00", "op": "begin", "args": {}}],
        **extra}), encoding="utf-8")


def drawing(rev, model="P1"):
    return "drawing", {"model": model, "title_block": {"revision": rev}, "revisions": [{"rev": rev}]}


def test_new_then_only_changed_items_count_as_revised(tmp_path):
    release(tmp_path, "J1", "A", "2026-11-20", {"P1": ("part", {"t": 10}), "P2": ("part", {"t": 5}), "TOP": ("assembly", {}),
                                                "P1_D": drawing("A"), "P2_D": drawing("A", "P2")})
    release(tmp_path, "J1", "B", "2026-12-02", {"P1": ("part", {"t": 12}), "P2": ("part", {"t": 5}), "TOP": ("assembly", {}),
                                                "P1_D": drawing("B"), "P2_D": drawing("B", "P2")})
    (tmp_path / "J1" / ".cadmcp-release-x").mkdir()
    (tmp_path / "J1" / ".cadmcp-release-x" / "change_report.json").write_text("{}")
    releases, bad = workload.scan(tmp_path)
    total, months, projects, simulated = workload.summarize(releases)
    assert not bad and not simulated and list(months) == ["2026-12", "2026-11"] and list(projects) == ["J1"]
    assert total.cells() == ["2", "2", "1", "2", "1", "0", "1"]  # P1 变了，它的图也算改版；P2 只是跟着重发
    recent = workload.summarize(releases, workload.since("month", date(2026, 12, 22)))[0]
    assert recent.cells() == ["1", "0", "0", "0", "1", "0", "1"]


def test_simulated_unreadable_received_and_native_edits(tmp_path):
    release(tmp_path, "SIM", "A", "2026-12-01", {"P1": ("part", {})}, ext=("mprt", "masm", "mdrw"))
    release(tmp_path, "RCV", "C", "2026-12-01", {"OLD": ("part", {}), "NEW": ("part", {})}, base_delivery={"x": 1},
            history=[{"t": "2026-12-01T09:00:00", "op": "build_part", "args": {"name": "NEW"}}])
    release(tmp_path, "RCV", "D", "2026-12-03", {"OLD": ("part", {}), "NEW": ("part", {})}, edits=[{"file": "OLD.sldprt"}])
    (tmp_path / "BAD" / "A").mkdir(parents=True)
    (tmp_path / "BAD" / "A" / "change_report.json").write_text("{")
    releases, bad = workload.scan(tmp_path)
    total, _, projects, simulated = workload.summarize(releases)
    assert (bad, simulated, list(projects)) == (1, 1, ["RCV"])
    assert (total.new["part"], total.revised["part"]) == (1, 1)
    assert workload.scan(tmp_path / "none") == ([], 0)


def test_edited_existing_files_count_as_revised(tmp_path):
    release(tmp_path, "OLD", "B", "2026-12-01", {}, edits=[
        {"file": "sub/Base.SLDPRT", "refreshed": [{"file": "sub/Base.SLDDRW"}]}, {"file": "sub/Base.SLDPRT"},
        {"file": "arm.asm.3", "additional_part_edits": {"pin.prt.1": {"file": "pin.prt.2"}}}])
    total = workload.summarize(workload.scan(tmp_path)[0])[0]
    assert not total.new and dict(total.revised) == {"part": 2, "drawing": 1, "assembly": 1}


def test_real_archive_format_is_readable():
    """真实 commit 写出的归档能读出来（模拟目标）。"""
    from test_bom_layout import _fixture

    from cadmcp.ir import DrawingSpec
    svc, _ = _fixture(2)
    svc.build(DrawingSpec(model="BASE", name="BASE_DRW"))
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as folder:
        svc.policy.release_root = Path(folder).resolve()
        svc._session().policy.release_root = svc.policy.release_root
        assert svc.commit("A", "首次发布", "AI")["ok"]
        releases, bad = workload.scan(svc.policy.release_root)
    assert not bad and len(releases) == 1 and releases[0].simulated
    assert dict(releases[0].new) == {"part": 3, "assembly": 1, "drawing": 1}


def test_page_shows_totals(tmp_path):
    pytest.importorskip("PySide6")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from cadmcp.desktop.ui import WorkloadPage
    app = QApplication.instance() or QApplication([])
    release(tmp_path, "J1", "A", "2026-11-20", {"P1": ("part", {}), "P1_D": drawing("A")})
    page = WorkloadPage(lambda: tmp_path, today=lambda: date(2026, 12, 22))
    page.refresh()
    for _ in range(300):
        app.processEvents()
        if not page.work.active:
            break
        page.thread().msleep(10)
    assert [page.projects.item(0, j).text() for j in range(5)] == ["J1", "1", "1", "0", "1"]
    page.period.setCurrentIndex(page.period.findData("month"))
    assert page.projects.rowCount() == 0 and page.months.rowCount() == 0
