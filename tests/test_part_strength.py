"""安全第一：自制零件没核算强度、没通过、算完又改弱了，都不能签审和发布。"""
import pytest
from test_assembly_steps import STEPS, drawing, stand  # noqa: F401
from test_breakdown import out, part, plan, svc  # noqa: F401

from cadmcp.errors import CadError
from cadmcp.gateway import server
from cadmcp.gateway import strength as st
from cadmcp.ir import DrawingSpec


def assumed(value, unit=""):
    return dict(value=float(value), unit=unit, origin="assumed", basis="测试假定")


def beam(model="Base", load=200, factor=2, injury=False, **kw):
    return {**dict(model=model, status="calculated", injury=injury, load="端部 200 N 向下", calcs=[dict(
        name="bend", kind="beam_cantilever", inputs=dict(
            load_N=assumed(load, "N"), length_mm=dict(part=model, path="bbox.x"),
            width_mm=dict(part=model, path="bbox.y"), thickness_mm=dict(part=model, path="thickness")),
        criteria=[dict(result="stress_MPa", op="<=", safety_factor=assumed(factor))])]), **kw}


def test_geometry_comes_from_the_model_and_weak_parts_fail(stand):  # noqa: F811
    good = server.cad_calc("part_strength", beam())
    assert good["passed"] and good["missing"] == ["Post"]
    assert "stress_MPa=15MPa" in good["show_user"] and "测试假定" in good["show_user"]  # 200×100/(80×10²/6)
    weak = server.cad_calc("part_strength", beam(load=20000))
    assert not weak["passed"] and "没通过" in weak["show_user"]


def test_cannot_lower_the_safety_factor(stand):  # noqa: F811
    assert "低于下限 2" in server.cad_calc("part_strength", beam(factor=1.2))["show_user"]
    assert "低于下限 4" in server.cad_calc("part_strength", beam(injury=True))["show_user"]
    loose = beam()
    loose["calcs"][0]["criteria"] = [dict(result="stress_MPa", op="<=", limit=assumed(230, "MPa"))]
    assert not server.cad_calc("part_strength", loose)["passed"]
    typed = beam()
    typed["calcs"][0]["inputs"] |= dict(length_mm=assumed(1, "mm"), width_mm=assumed(80, "mm"), thickness_mm=assumed(10, "mm"))
    assert "没有一个尺寸取自模型" in server.cad_calc("part_strength", typed)["show_user"]


def test_bad_requests_are_refused(stand):  # noqa: F811
    for bad in (beam("None"), beam(calcs=[]), dict(model="Base", status="unloaded", load="不受力", injury=True)):
        assert server.cad_calc("part_strength", bad)["ok"] is False


def test_release_and_signing_wait_for_strength(stand):  # noqa: F811
    server.cad_build_drawing(drawing(assembly_steps=STEPS))
    for name in ("Base", "Post"):
        server.cad_build_drawing(DrawingSpec(model=name))
    with pytest.raises(CadError, match="还没核算强度：Base、Post"):
        stand.commit("A01")
    server.cad_calc("part_strength", beam())
    server.cad_calc("part_strength", dict(model="Post", status="engineer", injury=True, load="受力说不清"))
    assert not stand._strength_problems()
    server.cad_calc("part_strength", beam(load=1000))
    assert not stand._strength_problems()
    stand.build(part("Base", w=400))  # 悬臂变长，自动按新尺寸重算
    assert "Base 强度没通过" in stand._strength_problems()[0]


def test_engineer_confirms_strength_when_signing(stand):  # noqa: F811
    from cadmcp.design import approval
    from cadmcp.gateway.release_gates import package_name, project_dir

    server.cad_build_drawing(drawing(assembly_steps=STEPS))
    for name in ("Base", "Post"):
        server.cad_build_drawing(DrawingSpec(model=name))
    folder = project_dir(approval.service_root(stand), package_name(stand._session()))
    stand.prepare_review()
    assert any("还没核算强度" in p for p in approval.Project(folder).get(approval.PACKAGE)["value"]["problems"])
    server.cad_calc("part_strength", beam())
    server.cad_calc("part_strength", dict(model="Post", status="engineer", injury=True, load="受力说不清"))
    stand.prepare_review()
    texts = [r["text"] for r in approval._review(approval.Project(folder), "drawings")[2]]
    assert any("强度 Post（断了会伤人）" in t and "工程师另行核算" in t for t in texts)
    assert any("Base 已计算" in t for t in texts)
    assert any("外购件选型" in t and "未核样本" in t for t in texts)


def test_plan_must_state_loads():
    items = plan().model_dump()["items"]
    items[3]["selection"] = ""
    assert "螺钉 没写选型依据（selection）" in plan(items=items).problems()
    items[1]["load"] = ""
    assert "底板 没写受力（load）" in plan(items=items).problems()
    assert st.FLOOR_INJURY > st.FLOOR >= 2
