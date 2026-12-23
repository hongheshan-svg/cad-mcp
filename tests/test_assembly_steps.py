"""装配图上的装配步骤：件号与明细表一致，漏件报错，安装版不写就不出图。"""
import pytest
from pydantic import ValidationError
from test_breakdown import out, part, plan, svc  # noqa: F401

from cadmcp.detailing import plan_assembly_drawing
from cadmcp.detailing.geometry import text_width
from cadmcp.errors import CadError
from cadmcp.gateway import server
from cadmcp.ir import AssemblySpec, DrawingSpec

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
    return DrawingSpec(model="Stand", name="Stand_DWG", **kw)


def test_steps_use_the_item_numbers_of_the_parts_list(stand):
    p = plan_assembly_drawing(drawing(assembly_steps=STEPS), stand._models()["Stand"].resolved)
    item = {r["part_no"]: r["item"] for r in p.bom}
    at = p.notes.index("装配步骤：")
    assert p.notes[at + 1:] == [f"1) 件{item['Base']}（Base）：底面朝下放平，作为装配基准",
                                f"2) 件{item['Post']}（Post）×2：立柱底面贴紧底板上表面"]
    assert {str(b["item"]) for b in p.balloons} == {str(i) for i in item.values()}


def test_long_step_wraps_without_losing_text(stand):
    do = "立柱底面贴紧底板上表面并对齐刻线" * 7
    p = plan_assembly_drawing(drawing(assembly_steps=[STEPS[0], dict(parts=["p1", "p2"], do=do)]),
                              stand._models()["Stand"].resolved)
    lines = p.notes[p.notes.index("装配步骤：") + 2:]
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
