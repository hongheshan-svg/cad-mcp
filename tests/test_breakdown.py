"""先拆解再画：没有拆解表不能开始；拆解表和每步进度都有现成文字给用户看，界面也能看到。"""
import copy
import json
from pathlib import Path

import pytest

from cadmcp.errors import CadError
from cadmcp.gateway import breakdown as bd
from cadmcp.gateway import server
from cadmcp.gateway.service import CadService
from cadmcp.ir import AssemblySpec, PartSpec

PLAN = dict(
    request="带底板和立柱的支架",
    needs=[dict(need="固定在台面", how="底板四角螺钉孔"), dict(need="托住工件", how="立柱顶面")],
    items=[dict(name="支架总装", kind="assembly", model="Stand", role="整体", size="100×80×120"),
           dict(name="底板", kind="part", model="Base", parent="Stand", role="固定", size="100×80×10", material="Q235", load="立柱传来 200 N，压在台面上"),
           dict(name="立柱", kind="part", model="Post", parent="Stand", role="支撑", size="30×30×110", material="Q235", load="顶面受压 200 N，按用户没给假定"),
           dict(name="螺钉", kind="purchased", role="固定", size="M8|内六角", qty=4, selection="受 200 N，M8 8.8 级够用，未核样本")],
    steps=[dict(do="建两个零件", models=["Base", "Post"], done_when="规则检查没有错误"),
           dict(do="总装", models=["Stand"], done_when="没有干涉")],
    priorities=dict(safety="边角倒钝，底板四孔固定防倾倒", cost="Q235 板料，不用铸件", manufacture="两件都是铣平面和钻孔",
                    installation="螺钉从上方拧入，扳手够得着"),
    assumptions=["载荷按 200 N"])


def plan(**kw):
    return bd.Breakdown.model_validate({**copy.deepcopy(PLAN), **kw})


def part(name, w=100):
    return PartSpec.model_validate(dict(kind="part", name=name, part_no=name, title=name, material="Q235", base=dict(
        type="extrude", profile=dict(shape="rect", width=w, height=80), thickness=10)))


@pytest.fixture
def svc(tmp_path):
    s = CadService.from_config(None, workspace_root=str(tmp_path / "ws"))
    s.require_breakdown = True
    return s


@pytest.fixture
def out(tmp_path):
    folder = tmp_path / "图纸"
    folder.mkdir()
    return folder


def test_cannot_start_without_breakdown(svc, out, monkeypatch):
    for existing in ("ask", "new"):
        with pytest.raises(CadError, match="还没有拆解"):
            svc.change_begin("支架", output_dir=str(out), existing=existing)
    assert not svc.sessions and not list(out.iterdir())
    monkeypatch.setattr("cadmcp.gateway.service.is_packaged", lambda: True)
    assert CadService.from_config(None, workspace_root=str(out / "ws")).require_breakdown


def test_table_is_returned_saved_and_followed(svc, out, monkeypatch):
    monkeypatch.setattr(server, "svc", lambda: svc)
    begun = server.cad_change_begin("支架", output_dir=str(out), breakdown=plan())
    text = begun["show_user"]
    assert "固定在台面 → 底板四角螺钉孔" in text and "M8\\|内六角" in text and "载荷按 200 N" in text
    assert Path(begun["breakdown_file"]) == out / "支架" / "拆解表.md"
    assert (out / "支架" / "拆解表.md").read_text(encoding="utf-8") == text
    first = svc.build(part("Base"))["show_user"]
    assert "已建好：底板（1/3）" in first and "还差：Post" in first
    second = svc.build(part("Post", 30))["show_user"]
    assert "第 1 步“建两个零件”的模型都建好了" in second and "接下来：第 2 步“总装”" in second
    assert [s["done"] for s in svc.change_status()["breakdown"]["steps"]] == [True, False]
    last = svc.build(AssemblySpec.model_validate(dict(name="Stand", part_no="S", title="总装", components=[
        dict(id="a", source="part:Base"), dict(id="b", source="part:Post", place=dict(offset=[0, 0, 10]))])))["show_user"]
    assert "已装配好：支架总装（3/3）" in last and "都建好了" in last
    assert "不在拆解表里" in svc.build(part("Extra"))["show_user"]


def test_continue_after_restart_keeps_and_updates_the_table(tmp_path, svc, out):
    svc.change_begin("支架", output_dir=str(out), breakdown=plan())
    svc.build(part("Base"))
    again = CadService.from_config(None, workspace_root=str(tmp_path / "ws"))
    again.require_breakdown = True
    resumed = again.change_begin("支架", output_dir=str(out), existing="continue")
    assert resumed["breakdown"]["steps"][0]["missing"] == ["Post"]
    changed = again.change_begin("支架", output_dir=str(out), existing="continue", breakdown=plan(assumptions=[]))
    table = out / "支架" / "拆解表.md"
    assert "假定值" not in table.read_text(encoding="utf-8") and "show_user" in changed
    table.write_text("我改过", encoding="utf-8")
    again.change_begin("支架", output_dir=str(out), existing="continue", breakdown=plan())
    assert table.read_text(encoding="utf-8") == "我改过"  # 用户改过的不覆盖


def test_inconsistent_table_is_refused(svc, out):
    bad = plan(steps=[dict(do="建零件", models=["Base", "Nope"], done_when="无")])
    with pytest.raises(CadError) as exc:
        svc.change_begin("支架", output_dir=str(out), breakdown=bad)
    text = exc.value.message
    assert "Nope" in text and "Post 没有安排" in text and not svc.sessions


def test_source_runs_and_revisions_do_not_need_it(tmp_path, out):
    svc = CadService.from_config(None, workspace_root=str(tmp_path / "ws"))
    assert "show_user" not in svc.change_begin("A", output_dir=str(out))
    assert "show_user" not in svc.build(part("Base"))


def test_home_shows_plan_and_progress(svc, out, qapp, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from cadmcp.desktop import overview
    from cadmcp.desktop.pages_home import HomePage

    assert overview.latest_plan("", str(tmp_path / "ws")) is None
    svc.change_begin("支架", output_dir=str(out), breakdown=plan())
    svc.build(part("Base"))
    found = overview.latest_plan("", str(tmp_path / "ws"))
    assert found.project == "支架" and [r[5] for r in found.items] == ["未建", "已建好", "未建", "外购"]
    page = HomePage(SimpleNamespace(node_config="", workspace=""), probe=lambda: ([], set()), calls=lambda: ([], []))
    assert page.plan_card.isHidden()
    page.show_plan(found)
    assert not page.plan_card.isHidden() and page.plan_table.item(1, 5).text() == "已建好"
    assert "○ 第 1 步" in page.plan_steps.text() and "载荷按 200 N" in page.plan_steps.text()
    assert json.loads((next((tmp_path / "ws").glob("c-*")) / bd.FILE).read_text(encoding="utf-8"))["request"]


def test_four_priorities_are_required_shown_and_reviewed(svc, out):
    from cadmcp.desktop import overview

    raw = copy.deepcopy(PLAN)
    del raw["priorities"]["cost"]
    with pytest.raises(ValueError, match="priorities.cost"):
        bd.Breakdown.model_validate(raw)
    shown = svc.change_begin("支架", output_dir=str(out), breakdown=plan())["show_user"]
    at = [shown.index(t) for t in ("1. 安全第一：边角倒钝", "2. 成本第二：", "3. 易于制造：", "4. 易于安装：")]
    assert at == sorted(at)
    assert overview.latest_plan("", str(out.parent / "ws")).priorities[0].startswith("安全第一：")
    svc.build(part("Base"))
    assert "AI 拆解时写的依据，待核对 · 边角倒钝" in str(svc.prepare_review()["design_review"])


def test_sharp_inner_corners_of_shaped_pockets_are_reported(svc, out):
    svc.change_begin("支架", output_dir=str(out), breakdown=plan())
    spec = part("Base").model_dump(mode="json")
    spec["features"] = [dict(feature="pocket", name="Ear", depth=5, profile=dict(
        shape="polygon", points=[[-30, 0], [-10, 0], [-20, 20]]))]
    found = [f for f in svc.build(PartSpec.model_validate(spec))["rules"]["findings"] if f["rule"] == "R011"]
    assert len(found) == 1 and "3 处尖的内角" in found[0]["message"] and found[0]["severity"] == "warning"
