"""装配图上的装配步骤：件号与明细表一致，漏件报错，安装版不写就不出图。"""
import pytest
from pydantic import ValidationError
from test_breakdown import out, part, plan, svc  # noqa: F401

from cadmcp.detailing import plan_assembly_drawing, plan_part_drawing
from cadmcp.detailing.geometry import text_width
from cadmcp.errors import CadError
from cadmcp.gateway import server
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec

STEPS = [dict(parts=["base"], do="底面朝下放平，作为装配基准"),
         dict(parts=["Post"], do="立柱底面贴紧底板上表面")]


@pytest.fixture
def stand(svc, out, monkeypatch):  # noqa: F811
    monkeypatch.setattr(server, "svc", lambda: svc)
    svc.change_begin("支架", output_dir=str(out), breakdown=plan())
    svc.build(part("Base"))
    svc.build(part("Post", w=30))
    svc.build(AssemblySpec.model_validate(dict(
        kind="assembly", name="Stand", part_no="Stand", title="支架总装", components=[
            dict(id="base", source="part:Base", place=dict(offset=[0, 0, 0])),
            dict(id="p1", source="part:Post", place=dict(offset=[-30, 0, 10])),
            dict(id="p2", source="part:Post", place=dict(offset=[30, 0, 10]))])))
    return svc


def drawing(**kw):
    return DrawingSpec(model="Stand", name="Stand_DWG", **{"acceptance": ["立柱垂直，手推不晃动"], **kw})


def test_steps_use_the_item_numbers_of_the_parts_list(stand):
    p = plan_assembly_drawing(drawing(assembly_steps=STEPS), stand._models()["Stand"].resolved)
    item = {r["part_no"]: r["item"] for r in p.bom}
    at = p.notes.index("装配步骤：")
    end = p.notes.index("安装位置（自总装最左、最前、最低处量起，mm。模型改动后须重新出图）：")
    assert p.notes[end + 1:] == [
        f"件{item['Post']}（Post）：左右 5～35，前后 0～80，高低 10～20",
        f"件{item['Post']}（Post）：左右 65～95，前后 0～80，高低 10～20",
        f"件{item['Base']}（Base）：左右 0～100，前后 0～80，高低 0～10"]
    assert p.notes[at + 1:end] == [f"1) 件{item['Base']}（Base）：底面朝下放平，作为装配基准",
                                f"2) 件{item['Post']}（Post）×2：立柱底面贴紧底板上表面"]
    assert {str(b["item"]) for b in p.balloons} == {str(i) for i in item.values()}


def test_long_step_wraps_without_losing_text(stand):
    do = "立柱底面贴紧底板上表面并对齐刻线" * 7
    p = plan_assembly_drawing(drawing(assembly_steps=[STEPS[0], dict(parts=["p1", "p2"], do=do)]),
                              stand._models()["Stand"].resolved)
    lines = p.notes[p.notes.index("装配步骤：") + 2:p.notes.index("安装位置（自总装最左、最前、最低处量起，mm。模型改动后须重新出图）：")]
    assert len(lines) > 1 and all(text_width(line, 3.5) <= 171 for line in lines)
    assert "".join(line.strip() for line in lines).endswith(do)


def test_every_part_must_be_in_a_step(stand):
    with pytest.raises(CadError, match="没有这些件：lid；没安排到步骤里：p2"):
        plan_assembly_drawing(drawing(assembly_steps=[dict(parts=["base", "p1", "lid"], do="装上")]),
                              stand._models()["Stand"].resolved)
    for off in ("bom_table", "balloons"):
        with pytest.raises(ValidationError, match="不能关"):
            drawing(assembly_steps=STEPS, **{off: False})


def test_installed_version_refuses_assembly_drawing_without_steps(stand):
    refused = server.cad_build_drawing(drawing())
    assert refused["ok"] is False and "没有装配步骤" in str(refused)
    with pytest.raises(CadError, match="没有装配步骤"):
        stand.build_missing_drawings(["Stand"], ai_authored=True)
    assert server.cad_build_drawing(drawing(assembly_steps=STEPS))["ok"]
    assert server.cad_build_drawing(DrawingSpec(model="Base"))["ok"]  # 零件图不受影响


def test_release_needs_a_drawing_for_every_made_part(stand):
    server.cad_build_drawing(drawing(assembly_steps=STEPS))
    with pytest.raises(CadError, match="还有 2 个自制零件没有零件图，不能发布：Base、Post"):
        stand.commit("A01")
    assert "还要出零件图：Post" in server.cad_build_drawing(DrawingSpec(model="Base"))["show_user"]
    assert "自制零件都有零件图了" in server.cad_build_drawing(DrawingSpec(model="Post"))["show_user"]
    for name in ("Base", "Post"):
        server.cad_calc("part_strength", dict(model=name, status="unloaded", injury=False, load="样件，不受力"))
    assert server.cad_check_interference("Stand")["ok"]
    assert stand.commit("A01")["ok"]


def test_slanted_slot_and_shaped_pocket_are_fully_dimensioned(stand):
    spec = part("Face").model_dump(mode="json")
    spec["features"] = [
        dict(feature="pocket", name="Slot", depth=3, profile=dict(shape="slot", length=15, width=2.4, center=[20, -8], angle=10)),
        dict(feature="pocket", name="Ear", depth=5, profile=dict(shape="polygon", points=[[-30, 0], [-10, 0], [-20, 20.5]]))]
    p = plan_part_drawing(DrawingSpec(model="Face"), stand_part(stand, spec))
    texts = {d.ref: d.text for d in p.dims if d.kind == "callout"}
    assert texts["Slot"] == "长圆槽 宽2.4 全长15 方向10° 中心(70, 32) 深3" and texts["Ear"] == "轮廓1 深5"
    assert any(n.startswith("轮廓1：") and {"(20,40)", "(40,40)", "(30,60.5)"} <= set(n[4:].split()) for n in p.notes)


def stand_part(svc, spec):  # noqa: F811
    svc.build(PartSpec.model_validate(spec))
    return svc._models()["Face"].resolved


def test_review_package_cannot_be_signed_before_all_part_drawings(stand, tmp_path):
    from cadmcp.design import approval
    from cadmcp.gateway.release_gates import package_name, project_dir

    def problems():
        stand.prepare_review()
        s = stand._session()
        folder = project_dir(approval.service_root(stand), package_name(s))
        return approval.Project(folder).get(approval.PACKAGE)["value"]["problems"]

    server.cad_build_drawing(drawing(assembly_steps=STEPS))
    assert any("没有零件图：Base、Post" in p for p in problems())
    server.cad_build_drawing(DrawingSpec(model="Base"))
    server.cad_build_drawing(DrawingSpec(model="Post"))
    assert not any("零件图" in p for p in problems())


def test_job_status_waits_for_a_running_job(monkeypatch):
    import threading
    import time
    from types import SimpleNamespace

    release = threading.Event()
    monkeypatch.setattr(server, "_service_thread", SimpleNamespace(stopping=False))
    monkeypatch.setattr(server, "JOB_STATUS_WAIT_S", .5)
    key = server._jobs.submit("x", {}, lambda: release.wait(20) and {"ok": True})["job_id"]
    began = time.monotonic()
    assert server.cad_job_status(key)["status"] == "running" and time.monotonic() - began >= .5
    monkeypatch.setattr(server, "JOB_STATUS_WAIT_S", 15)
    threading.Timer(.3, release.set).start()
    began = time.monotonic()
    assert server.cad_job_status(key)["status"] == "done" and time.monotonic() - began < 5
