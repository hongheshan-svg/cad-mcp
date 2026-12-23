"""整机布置主流程测试的公共部分：样例、夹具和改坏用的函数。测试分在 test_design_layout_*.py，便于分到几台机器上跑。"""
import ast
import copy
import io
import json
import re
import sys
from pathlib import Path

import pytest

import design_flow as flow  # noqa: E402
import test_design_workbook as sheet  # noqa: E402

from cadmcp.design import approval, check, confirm, machine  # noqa: E402
from cadmcp.design.store import Project  # noqa: E402
from cadmcp.gateway import server  # noqa: E402
from cadmcp.gateway.service import CadService  # noqa: E402
from cadmcp.gateway.tool_profile import CORE  # noqa: E402
from cadmcp.library import Library  # noqa: E402
from cadmcp.registry import catalog, modules  # noqa: E402

SHEET = sheet.FLOW_SHEET
anchor = sheet.anchor

# 独立算出的参考值：气缸机构安装高 200、缸轴过机构原点 → 缩回杆端 z = 200 + 26 = 226（机构底面 z=0 时）
ROD_END_Z = 226.0
BASE_T = 20.0
# 气缸机构底板 270×180，四个 M8 沉头孔距板边 20 → 孔距 230×140；机构放在底板 X=-150
CYL_HOLES = dict(center_x=-150.0, center_y=0.0, pitch_x=230.0, pitch_y=140.0, screw="M8")
PLACEHOLDER = dict(center_x=-150.0, center_y=0.0, pitch_x=200.0, pitch_y=100.0, screw="M8")
THREAD = "M10×1.25"


@pytest.fixture(autouse=True)
def clean_registry():
    modules.configure_roots()
    catalog.use(None)
    yield
    modules.configure_roots()
    catalog.use(None)


def assumed(value=None, basis="测试假定"):
    return dict(origin="assumed", basis=basis, **({} if value is None else {"value": value}))


def calculated(basis):
    return dict(origin="calculated", basis=basis)


def instance(ident, template, serves, values):
    return dict(id=ident, template=template, reason="结构简单", serves=[dict(process=p, function=f) for p, f in serves],
                inputs={k: assumed(v) for k, v in values.items()})


def pusher(thread=THREAD):
    block = dict(name="Push_Block", part_no="PUSH-01", title="推块", material="45#",
                 base=dict(type="extrude", thickness=30, profile=dict(shape="rect", width=80, height=60)),
                 features=[dict(feature="hole", name="Thread", type="tapped", face="bottom", size=THREAD, depth=25,
                                thread_depth=23, positions=[[0, 0]])])
    port = dict(name="base_face", kind="mounting", ref="block.MP_Bottom", description="拧到活塞杆端", dof="fixed")
    if thread:
        port["thread"] = thread
    return dict(id="Push", template="custom", reason="杆端推块没有模板", serves=[dict(process="P2", function="locate")],
                custom=dict(note="杆端推块", parts=[block],
                            assembly=dict(name="Push_Asm", part_no="PUSH-00", title="推块组件",
                                          components=[dict(id="block", source="part:Push_Block")]),
                            drawings=[dict(model="Push_Block")],
                            ports=[port, dict(name="top_face", kind="output", ref="block.MP_Top",
                                              description="推面", dof="fixed")]))


def concept(holes=(CYL_HOLES,), thread=THREAD):
    cylinder = dict(stroke_mm=50, thrust_N=100, pressure_MPa=0.5, load_rate=0.5, install_height_mm=200,
                    side_load_N=0, needs_guide=False, speed_mm_s=100)
    base = dict(length_mm=700, width_mm=300, thickness_mm=BASE_T, holes=[dict(h) for h in holes], load_is_static=True)
    return dict(
        instances=[
            instance("Base", "module/base-plate", [("P1", "support")], base),
            instance("Cyl", "module/pneumatic-push", [("P2", "push")], cylinder),
            instance("Frame", "module/four-post-support", [("P1", "support")], flow.POSTS),
            pusher(thread)],
        interfaces=[dict(a="Base.top_face", b="Cyl.base_face", description="气缸机构装在底板上"),
                    dict(a="Base.top_face", b="Frame.base_face", description="支架装在底板上"),
                    dict(a="Cyl.rod_end", b="Push.base_face", description="推块拧在杆端")])


def layout():
    def mate(a, b, x=None):
        planar = {} if x is None else dict(offset_mm=[x, 0], clock_deg=0)
        return dict(a=a, b=b, **planar, **assumed(basis="按工位间距布置"))

    def target(ident, station, action, point, state):
        return dict(id=ident, station=station, product="Work", action=action, point_mm=point, direction=[0, 0, -1],
                    tolerance_mm=0.5, state=state, **calculated("按产品底面中心"))

    return dict(
        assembly=dict(name="Machine_Asm", part_no="M-00", title="整机总装"),
        ground=dict(port="Base.frame_face", origin_mm=[0, 0, 0], rotate_deg=[0, 0, 0], **assumed(basis="落地")),
        mates=[mate("Base.top_face", "Cyl.base_face", -150), mate("Base.top_face", "Frame.base_face", 150),
               mate("Cyl.rod_end", "Push.base_face")],
        states=[dict(id="down", set={"Cyl": "retracted"}), dict(id="up", set={"Cyl": "extended"})],
        products=[dict(id="Work", file="F1", **assumed(basis="客户 STEP"),
                       datums=[dict(id="bottom", origin_mm=[30, 20, 0], normal=[0, 0, -1], x_dir=[1, 0, 0],
                                    origin="calculated", anchor=anchor("C3"), basis="按 STEP 包络取底面中心 60/2=30, 40/2=20")])],
        placements=[dict(station="S1", product="Work", datum="bottom", on="Push.top_face", **assumed()),
                    dict(station="S2", product="Work", datum="bottom", on="Frame.top_face", offset_mm=[0, 0],
                         clock_deg=0, **assumed())],
        targets=[target("T1", "S2", "Frame.support", [30, 20, 0], "down"),
                 target("T2", "S1", "Cyl.push", [30, 20, -30], "up")],
        access=[dict(station=s, product="Work", direction=[0, 0, 1], travel_mm=100, **assumed()) for s in ("S1", "S2")],
        flow=dict(direction=[1, 0, 0], **assumed()))


def requirements():
    req = sheet.flow_requirements()
    req["processes"][1]["functions"] = ["locate", "push"]
    return req


def make_policy(tmp):
    path = tmp / "policy.yaml"
    path.write_text(json.dumps({"read_allow": [str(tmp / "in")]}), encoding="utf-8")
    (tmp / "in").mkdir(exist_ok=True)
    return path


@pytest.fixture
def env(tmp_path, monkeypatch):
    service = CadService.from_config(None, str(make_policy(tmp_path)), str(tmp_path / "ws"))
    monkeypatch.setattr(server, "_svc", service)
    return tmp_path


call = sheet.call


def put(kind, value):
    have = call("cad_project_get", dict(project="Demo")).get("objects", {}).get(kind)
    out = call("cad_project_put", dict(project="Demo", kind=kind, value=value,
                                       base_digest=have["digest"] if have else None))
    assert out["ok"], out
    return out


def ready(tmp, plan=None, design=None):
    assert call("cad_project_begin", dict(project="Demo", files=sheet.flow_files(tmp / "in")))["ok"]
    put("requirements", requirements())
    assert flow.approve(tmp / "ws", "Demo", "requirements") == 0
    put("stations", flow.stations())
    put("concept", design or concept())
    if plan is not False:
        put("layout", plan or layout())


def checked():
    out = call("cad_project_check", {"project": "Demo"})
    assert out["ok"], out
    return out


def codes(out, level=None):
    return {f["code"] for f in out["findings"] if level in (None, f["level"])}


def messages(out, code):
    return [f["message"] for f in out["findings"] if f["code"] == code]


def gates():
    return {k: v["status"] for k, v in call("cad_project_get", {"project": "Demo"})["gates"].items()}


def poses(tmp):
    """实例在各状态下的原点，直接由求解器取。"""
    from cadmcp.design.model import Concept
    from cadmcp.design.layout import Layout
    from cadmcp.design.expand import expand_instance
    from cadmcp.design.posegraph import solve
    from cadmcp.library import Library

    project = Project.open(tmp / "design", "Demo")
    model = Concept.model_validate(project.get("concept")["value"])
    expansions = {i.id: expand_instance(i) for i in model.instances}
    geometry = machine._geometry(check.Findings(), model, expansions, Library.default())
    frames = {f"{i}.{n}": f for i, row in geometry.items() for n, f in row["frames"].items()}
    out = solve(Layout.model_validate(project.get("layout")["value"]), model, frames,
                {i: row["motions"] for i, row in geometry.items()})
    return out["poses"]


def bad_port(plan):
    plan["mates"][0]["a"] = "Base.nothing"


def open_loop(plan):
    plan["absolute"] = [dict(instance="Cyl", origin_mm=[-150.5, 0, BASE_T], rotate_deg=[0, 0, 0], **assumed())]


def keepout(plan):
    plan["keepouts"] = [dict(id="K1", frame="W", box_mm=[100, 200, -40, 40, 30, 80], **assumed())]


def keepout_after_extend(plan):
    plan["keepouts"] = [dict(id="K2", frame="W", box_mm=[-190, -110, -30, 30, 300, 310], **assumed())]


def cannot_remove(plan):
    plan["access"][1]["direction"] = [0, 0, -1]


def wrong_bbox(plan):
    plan["products"][0]["bbox_mm"] = [0, 60, 0, 40, 0, 25]


def wrong_station(plan):
    plan["flow"]["direction"] = [-1, 0, 0]
    plan["placements"][1]["station"] = plan["targets"][0]["station"] = plan["access"][1]["station"] = "S9"


def missing_point(plan):
    plan["targets"][0]["point_mm"] = [30, 20, -3]


# ---------------- 运动状态与整段行程 ----------------
def stop_over_rod(states):
    """气缸杆正上方放一块实心挡块：缩回时不碰，伸出时杆插进挡块。"""
    block = dict(name="Stop_Block", part_no="STOP-01", title="挡块", material="45#",
                 base=dict(type="extrude", thickness=30, profile=dict(shape="rect", width=60, height=60)))
    cylinder = concept()["instances"][1]
    cylinder["serves"] = [dict(process="P1", function="support"), dict(process="P2", function="locate"),
                          dict(process="P2", function="push")]
    stop = dict(id="Stop", template="custom", reason="挡块", serves=[dict(process="P1", function="support")],
                custom=dict(note="挡块", parts=[block], drawings=[dict(model="Stop_Block")],
                            assembly=dict(name="Stop_Asm", part_no="STOP-00", title="挡块组件",
                                          components=[dict(id="b", source="part:Stop_Block")]),
                            ports=[dict(name="base_face", kind="mounting", ref="b.MP_Bottom", description="底面")]))
    plan = dict(assembly=dict(name="Machine_Asm", part_no="M-00", title="整机"),
                ground=dict(port="Cyl.base_face", origin_mm=[0, 0, 0], rotate_deg=[0, 0, 0], **assumed()),
                absolute=[dict(instance="Stop", origin_mm=[0, 0, 260], rotate_deg=[0, 0, 0], **assumed())],
                states=states)
    return plan, dict(instances=[cylinder, stop], interfaces=[])


# ---------------- 螺纹豁免 ----------------
def tapped(size="M10×1.25", depth=25, thread_depth=23):
    return [dict(feature="hole", name="Thread", type="tapped", face="bottom", size=size, depth=depth,
                 thread_depth=thread_depth, positions=[[0, 0]])]


# ---------------- 未决项逐条确认 ----------------
def engineer(log, decide=lambda item: "接受", reason="已在实体模型上复核"):
    def respond(prompt):
        log.append(prompt)
        if "请输入" in prompt:
            return flow.engineer(prompt)
        if "理由" in prompt:
            return reason
        return "接受" if "以上全部说明" in prompt else decide(len(log))

    return respond


def approve(env, respond):
    return flow.approve(env / "ws", "Demo", "concept", respond=respond)


def signed(env):
    return Project.open(env / "design", "Demo").get("approval-concept")


# ---------------- 试算与正式 ----------------
def build(steps, change=None, dry_run=False):
    change = change or call("cad_change_begin", {"project": "Demo"})["change_id"]
    return call("cad_build_checked", {"request": dict(steps=steps, change_id=change, dry_run=dry_run)}), change


def expand(**extra):
    out = call("cad_project_expand", dict(project="Demo", **extra))
    assert out["ok"], out
    return [s for r in out["requests"] for s in r["steps"]]


def without_note(spec):
    spec["notes"] = [n for n in spec["notes"] if "试算" not in n]
    spec["title_block"].pop("revision")


def without_mark(spec):
    spec.get("properties", spec.get("title_block")).pop("CADMCP_DESIGN")


def without_both(spec):
    without_note(spec)
    without_mark(spec)


def signed_mark(spec):
    spec.get("properties", spec.get("title_block"))["CADMCP_DESIGN"] = "SIGNED:Demo:0123456789abcdef"
