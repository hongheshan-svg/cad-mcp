"""整机布置接入设计项目主流程：提交、检查、签署、展开出总装、明细，以及反例。"""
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


def test_without_layout_nothing_changes(env):
    ready(env, plan=False)
    out = checked()
    assert {"assembly_pose_unchecked", "datum_pose_unchecked", "motion_unchecked"} <= codes(out, "pending")
    assert "machine" not in out and "suggestions" not in out
    assert flow.approve(env / "ws", "Demo", "concept") == 0
    record = Project.open(env / "design", "Demo").get("approval-concept")["value"]
    assert set(record["bound"]) == {"inputs", "requirements", "stations", "concept", "expansion"}
    expanded = call("cad_project_expand", {"project": "Demo"})
    assert expanded["ok"] and "machine" not in expanded
    put("layout", layout())  # 布置是后补的：原签署不覆盖它，须重签
    state = call("cad_project_get", {"project": "Demo"})["gates"]["concept"]
    assert state["status"] == "invalid" and "layout" in state["changed"]


def test_suggested_holes_and_pose_reference(env):
    flow.needs_geometry()
    ready(env, design=concept(holes=[PLACEHOLDER]))
    out = checked()
    assert messages(out, "hole_mismatch") and not out["machine"]["assembly_ready"]
    [suggestion] = out["suggestions"]
    assert (suggestion["instance"], suggestion["input"], suggestion["value"]) == ("Base", "holes", [CYL_HOLES])
    assert "Cyl" in messages(out, "hole_mismatch")[0] and "ΔX=15" in messages(out, "hole_mismatch")[0]
    expanded = call("cad_project_expand", dict(project="Demo", trial=True))
    assert not expanded["machine"]["included"] and "同轴" in expanded["machine"]["reason"]
    assert [i["id"] for i in expanded["instances"]] == ["Base", "Cyl", "Frame", "Push"] and expanded["requests"]
    put("concept", concept(holes=suggestion["value"]))  # concept 变了，布置过期
    assert "stale" in codes(checked(), "error")
    put("layout", layout())
    out = checked()
    assert out["passed"], [f for f in out["findings"] if f["level"] == "error"]
    world = poses(env)
    assert world["down"]["Cyl"][2][3] == pytest.approx(BASE_T)
    assert world["down"]["Push"][2][3] == pytest.approx(BASE_T + ROD_END_Z)
    assert world["up"]["Push"][2][3] == pytest.approx(BASE_T + ROD_END_Z + 50)
    assert world["down"]["Work@S1"][2][3] == pytest.approx(BASE_T + ROD_END_Z + 30)


def test_findings_of_a_good_machine(env):
    flow.needs_geometry()
    ready(env)
    out = checked()
    assert out["passed"] and out["ready_to_sign"]["concept"], out["findings"]
    pending = codes(out, "pending")
    assert {"sweep_adjacent_only", "products_not_mutually_checked", "access_all_states", "holes_unpaired"} <= pending
    assert not codes(out) & {"assembly_pose_unchecked", "datum_pose_unchecked", "motion_unchecked"}
    assert not [f for f in out["findings"] if f["path"] == "machine.not_checked.mounting_holes"]
    [joint] = messages(out, "threaded_joint")[:1]
    assert "Cyl/cyl#rod" in joint and "Push/block" in joint and "螺纹连接" in joint
    assert not [m for m in messages(out, "envelope_unresolved") if "cyl#rod" in m]
    assert "已声明螺纹连接 1 对" in out["machine"]["summary"]
    assert {"assumed_value", "custom_mechanism"} <= {f["code"] for f in out["exceptions"]}


def test_rod_into_support_is_unresolved_not_passed(env):
    """四柱支架直接装到杆端：支架底板没有螺纹接口，重叠必须报未决。"""
    design = concept()
    design["instances"] = design["instances"][1:3]  # Cyl、Frame
    design["instances"][1]["serves"].append(dict(process="P2", function="locate"))
    design["interfaces"] = [dict(a="Cyl.rod_end", b="Frame.base_face", description="直接对杆端")]
    plan = layout()
    plan["ground"] = dict(port="Cyl.base_face", origin_mm=[0, 0, 0], rotate_deg=[0, 0, 0], **assumed())
    plan["mates"] = [dict(a="Cyl.rod_end", b="Frame.base_face", offset_mm=[0, 0], clock_deg=0, **assumed())]
    plan.update(placements=plan["placements"][1:], targets=plan["targets"][:1], access=plan["access"][1:])
    ready(env, plan, design)
    world = poses(env)
    assert [world["down"]["Frame"][k][3] for k in range(3)] == pytest.approx([0, 0, ROD_END_Z], abs=1e-6)
    out = checked()
    rod = [m for m in messages(out, "envelope_unresolved") if "cyl#rod" in m]
    assert any("Frame/Bottom" in m for m in rod) and not messages(out, "threaded_joint")


def test_threaded_exemption_is_narrow(env):
    ready(env, design=concept(thread=None))
    out = checked()  # 只有杆端一侧有螺纹规格：不豁免
    assert "thread_one_sided" in codes(out) and not messages(out, "threaded_joint")
    assert any("cyl#rod" in m and "Push/block" in m for m in messages(out, "envelope_unresolved"))
    put("concept", concept(thread="M8"))
    put("layout", layout())
    assert messages(checked(), "thread_mismatch")
    put("concept", concept())
    plan = layout()
    plan["mates"][2]["gap_mm"] = 5  # 推块离开杆肩：仍同轴、仍在螺纹段内
    put("layout", plan)
    assert messages(checked(), "threaded_joint")
    plan["mates"][2]["gap_mm"] = -5  # 越过杆肩伸到杆身上
    put("layout", plan)
    out = checked()
    assert messages(out, "thread_overlap_unexplained") and not messages(out, "threaded_joint")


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


@pytest.mark.parametrize("change,code,text", [
    (bad_port, "pose_unknown_port", "Base.nothing"),
    (open_loop, "pose_loop_inconsistent", "残差 0.5 mm"),
    (wrong_bbox, "product_bbox_mismatch", "不符"),
    (wrong_station, "unknown_station", "S9"),
    (missing_point, "target_offset", "3.000 mm"),
])
def test_layout_errors_block_signing_and_assembly(env, change, code, text, capsys):
    if change is wrong_bbox:
        flow.needs_geometry()
    plan = layout()
    change(plan)
    ready(env, plan)
    out = checked()
    assert any(text in m for m in messages(out, code)), [f for f in out["findings"] if f["level"] == "error"]
    assert flow.approve(env / "ws", "Demo", "concept") == 1 and gates()["concept"] == "unsigned"
    expanded = call("cad_project_expand", dict(project="Demo", trial=True))
    assert not expanded["machine"]["included"] and expanded["machine"]["reason"]
    assert expanded["requests"] and "Machine_Asm" not in json.dumps(expanded["requests"])
    capsys.readouterr()


@pytest.mark.parametrize("change,prefix,word,state", [
    (keepout, "keepout", "禁区:K1", "down"),
    (keepout_after_extend, "keepout", "禁区:K2", "up"),
    (cannot_remove, "access", "Work@S2", None),
])
def test_layout_interference_is_reported(env, change, prefix, word, state):
    plan = layout()
    change(plan)
    ready(env, plan)
    found = [f for f in checked()["findings"]
             if f["code"].startswith((prefix, "sweep_unresolved")) and word in f["path"] + f["message"]
             and f["code"] != "access_all_states"]
    assert found
    if state == "up":  # 缩回时不碰，只在伸出状态和途中报
        assert not any("状态：down）" in f["message"] for f in found)
        assert any("up" in f["message"] for f in found)


def test_hole_offset_screw_and_absolute(env):
    ready(env, design=concept(holes=[dict(CYL_HOLES, center_x=-149.5)]))
    out = checked()
    [message] = messages(out, "hole_mismatch")
    assert "4 个" in message and "0.500 mm" in message and "ΔX=-0.5" in message
    put("concept", concept(holes=[dict(CYL_HOLES, screw="M10")]))
    put("layout", layout())
    assert any("M8" in m and "M10" in m for m in messages(checked(), "hole_screw_mismatch"))
    put("concept", concept())
    plan = layout()
    del plan["mates"][0]
    plan["absolute"] = [dict(instance="Cyl", origin_mm=[-150, 0, BASE_T], rotate_deg=[0, 0, 0], **assumed())]
    put("layout", plan)
    out = checked()
    assert "pose_absolute" in {f["code"] for f in out["exceptions"]} and "pose_interface_unmated" in codes(out)


def test_signature_binds_layout_assembly_and_report(env, capsys):
    flow.needs_geometry()
    ready(env)
    assert flow.approve(env / "ws", "Demo", "concept") == 0
    bound = Project.open(env / "design", "Demo").get("approval-concept")["value"]["bound"]
    assert {"layout", "assembly", "report"} <= set(bound) and bound["assembly"] != "none"
    assert "总装 M-00" in capsys.readouterr().out and gates()["concept"] == "valid"
    plan = layout()
    plan["mates"][1]["offset_mm"] = [160, 0]
    put("layout", plan)
    gate = call("cad_project_get", {"project": "Demo"})["gates"]["concept"]
    assert gate["status"] == "invalid" and {"layout", "assembly", "report"} <= set(gate["changed"])
    assert call("cad_project_expand", {"project": "Demo"})["error"]["code"] == "POLICY_DENIED"
    put("layout", layout())
    assert gates()["concept"] == "valid"  # 内容改回去，摘要相同
    changed = concept()
    changed["instances"][0]["reason"] = "改了理由"
    put("concept", changed)
    state = call("cad_project_get", {"project": "Demo"})
    assert state["objects"]["layout"]["stale"] and state["gates"]["concept"]["status"] == "invalid"
    assert flow.approve(env / "ws", "Demo", "concept") == 1
    capsys.readouterr()


def test_old_signature_record_without_layout_keys(env):
    ready(env, plan=False)
    assert flow.approve(env / "ws", "Demo", "concept") == 0
    project = Project.open(env / "design", "Demo")
    findings, derived = check.run(project)
    assert set(derived) == {"expansion"}
    assert approval.statuses(project, derived)["concept"]["status"] == "valid"


def test_layout_is_documented(env):
    out = call("cad_describe", dict(id="data/design-layout"))
    assert out["ok"] and "ground" in out["input_schema"]["required"]


def test_mcp_client_builds_machine_and_bom(tmp_path):
    """只经 MCP 客户端调用 core 目录里的工具，走完到总装图和明细。"""
    flow.needs_geometry()
    from anyio.from_thread import start_blocking_portal
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    connect = stdio_client(StdioServerParameters(command=sys.executable, env=flow.server_env(), args=[
        "-m", "cadmcp.cli", "serve", "--stdio", "--tool-profile", "core", "--workspace", str(tmp_path / "ws"),
        "--policy", str(make_policy(tmp_path))]))
    with start_blocking_portal() as portal, portal.wrap_async_context_manager(connect) as streams:
        with portal.wrap_async_context_manager(ClientSession(streams[0], streams[1])) as session:
            portal.call(session.initialize)
            listed = {t.name for t in portal.call(session.list_tools).tools}
            assert listed == CORE

            def ok(tool, /, **arguments):
                out = json.loads(portal.call(session.call_tool, tool, arguments).content[0].text)
                assert out.get("ok"), (tool, out)
                return out

            begun = ok("cad_project_begin", project="Demo", files=sheet.flow_files(tmp_path / "in"))
            assert [f["read_status"] for f in begun["files"]] == ["read", "read"]
            assert begun["files"][0]["facts"]["bbox_max_mm"] == [60, 40, 20]
            ok("cad_project_put", project="Demo", kind="requirements", value=requirements())
            assert flow.approve(tmp_path / "ws", "Demo", "requirements") == 0
            ok("cad_project_put", project="Demo", kind="stations", value=flow.stations())
            ok("cad_project_put", project="Demo", kind="concept", value=concept())
            ok("cad_project_put", project="Demo", kind="layout", value=layout())
            assert ok("cad_project_get", project="Demo", part="layout")["value"]["assembly"]["part_no"] == "M-00"
            result = ok("cad_project_check", project="Demo")
            assert result["passed"] and result["machine"]["assembly_ready"], result["findings"]
            assert flow.approve(tmp_path / "ws", "Demo", "concept") == 0
            expanded = ok("cad_project_expand", project="Demo")
            assert expanded["machine"]["included"] and expanded["machine"]["products_excluded"] == ["Work"]
            steps = [s["spec"] for r in expanded["requests"] for s in r["steps"]]
            assert all(len(r["steps"]) <= 64 for r in expanded["requests"])
            assembly, drawing = steps[-2:]
            assert [c["source"] for c in assembly["components"]] == [
                "asm:Base_Frame", "asm:Cyl_Station", "asm:Frame_Support", "asm:Push_Asm"]
            assert all(c["place"]["mode"] == "fixed" for c in assembly["components"])
            assert drawing["model"] == "Machine_Asm" and drawing["title_block"]["designer"] == "AI"
            assert any("不进总装和明细" in n for n in drawing["notes"])
            change = ok("cad_change_begin", project="Demo")["change_id"]
            for request in expanded["requests"]:
                ok("cad_build_checked", request=dict(request, change_id=change, dry_run=False))
            bom = ok("cad_export_bom", name="Machine_Asm", format="csv")
            quantities = {r["part_no"]: r["total_qty"] for r in bom["bom"]}
            # 跨机构同编码合并：支架立柱两端 8 只 M8×16（板厚 15）；气缸机构立柱上、下端各 2 只 M8×16；缸体 4 只 M6×25
            assert {k: v for k, v in quantities.items() if k.startswith("SHCS")} == {
                "SHCS-M8x16": 12, "SHCS-M6x25": 4}
            assert quantities["Cyl-00"] == quantities["Frame-00"] == quantities["Frame-03"] / 4 == 1
            assert not [k for k in quantities if "Work" in k]


def test_every_entry_asks_for_the_same_confirmations(tmp_path):
    """MCP 服务进程、桌面审核页、命令行签署和展开算出的确认项完全一致；布置引用产品的面，几何核对的结论也在内。"""
    flow.needs_geometry()
    from anyio.from_thread import start_blocking_portal
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    from cadmcp.desktop import review

    connect = stdio_client(StdioServerParameters(command=sys.executable, env=flow.server_env(), args=[
        "-m", "cadmcp.cli", "serve", "--stdio", "--tool-profile", "core", "--workspace", str(tmp_path / "ws"),
        "--policy", str(make_policy(tmp_path))]))
    with start_blocking_portal() as portal, portal.wrap_async_context_manager(connect) as streams:
        with portal.wrap_async_context_manager(ClientSession(streams[0], streams[1])) as session:
            portal.call(session.initialize)

            def ok(tool, /, **arguments):
                out = json.loads(portal.call(session.call_tool, tool, arguments).content[0].text)
                assert out.get("ok"), (tool, out)
                return out

            ok("cad_project_begin", project="Demo", files=sheet.flow_files(tmp_path / "in"))
            ok("cad_project_put", project="Demo", kind="requirements", value=requirements())
            assert flow.approve(tmp_path / "ws", "Demo", "requirements") == 0
            ok("cad_project_put", project="Demo", kind="stations", value=flow.stations())
            ok("cad_project_put", project="Demo", kind="concept", value=concept())
            bottom = ok("cad_project_get", project="Demo", part="inputs/F1/planes?dir=0,0,-1")["value"]["rows"][0]["id"]
            plan = layout()
            plan["products"][0]["datums"][0]["face"] = bottom
            ok("cad_project_put", project="Demo", kind="layout", value=plan)

            asked = ok("cad_project_get", project="Demo")["to_confirm"]
            page = review.open_review(review.projects_root("", str(tmp_path / "ws")), "Demo", "concept").review.rows
            shown = {r["key"] for r in page if r["kind"] == "confirm"}
            assert {r["key"] for r in asked["items"]} == shown and asked["count"] == len(shown)
            assert asked["limitations"] == len(page) - len(shown)
            checked = ok("cad_project_check", project="Demo")["findings"]
            assert {r["key"] for r in confirm.required(checked)} == {r["key"] for r in page}
            assert any(f["path"] == "machine.not_checked.product_contact" for f in checked)

            assert flow.approve(tmp_path / "ws", "Demo", "concept") == 0
            root = review.projects_root("", str(tmp_path / "ws"))
            signed = Project.open(root, "Demo").get("approval-concept")["value"]["confirmations"]
            assert {r["key"] for r in signed} == {r["key"] for r in page}
            assert ok("cad_project_get", project="Demo")["gates"]["concept"]["status"] == "valid"
            assert not ok("cad_project_expand", project="Demo")["trial"]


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


@pytest.mark.parametrize("states", [[], [dict(id="down", set={"Cyl": "retracted"})]])
def test_motion_state_not_in_any_layout_state_blocks_and_is_still_checked(env, states, capsys):
    ready(env, *stop_over_rod(states))
    out = checked()
    [found] = [f for f in out["findings"] if f["code"] == "motion_state_uncovered"]
    assert found["level"] == "error" and found["blocks"] and "extended" in found["message"]
    assert not out["ready_to_sign"]["concept"]
    # 状态表里没有伸出位置，端点和扫掠照样查出杆插进挡块
    assert any("cyl#rod" in m and "Stop/b" in m and "Cyl.rod=1" in m for m in messages(out, "envelope_unresolved"))
    assert any(r["check"] == "sweep" and r["grade"] == "E1" for r in out["machine"]["rows"])
    assert flow.approve(env / "ws", "Demo", "concept") == 1
    capsys.readouterr()


# ---------------- 螺纹豁免 ----------------
def tapped(size="M10×1.25", depth=25, thread_depth=23):
    return [dict(feature="hole", name="Thread", type="tapped", face="bottom", size=size, depth=depth,
                 thread_depth=thread_depth, positions=[[0, 0]])]


@pytest.mark.parametrize("features,code,words", [
    ([], "thread_hole_missing", ["没有 M10×1.25 螺纹孔", "22.0 mm"]),
    (tapped(depth=8, thread_depth=6), "thread_hole_shallow", ["进入 22.0", "差 16.0", "差 14.0"]),
    (tapped(depth=25, thread_depth=20), "thread_hole_shallow", ["差 2.0", "差 0.0"]),
    (tapped(size="M8"), "thread_hole_missing", ["没有 M10×1.25", "M8"]),
    ([dict(tapped()[0], positions=[[3, 0]])], "thread_hole_missing", ["偏 3.000"]),
    ([dict(tapped()[0], face="top")], "thread_hole_missing", ["旋入方向"]),
])
def test_thread_exemption_needs_a_matching_deep_enough_hole(env, features, code, words):
    design = concept()
    design["instances"][3]["custom"]["parts"][0]["features"] = features
    ready(env, design=design)
    out = checked()
    [message] = messages(out, code)[:1]
    assert all(w in message for w in words), message
    assert [f["level"] for f in out["findings"] if f["code"] == code] == ["error"]
    assert not messages(out, "threaded_joint")
    assert any("cyl#rod" in m and "Push/block" in m for m in messages(out, "envelope_unresolved"))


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


@pytest.mark.parametrize("respond", [
    engineer([], decide=lambda n: "退回"), engineer([], decide=lambda n: "全部接受"), engineer([], reason=""),
    lambda prompt: flow.engineer(prompt) if "以上全部说明" not in prompt else "",
])
def test_refusing_any_item_leaves_gate_unsigned(env, respond, capsys):
    ready(env)
    assert approve(env, respond) == 1 and signed(env) is None
    capsys.readouterr()


def test_each_item_is_confirmed_and_recorded(env, capsys):
    flow.needs_geometry()
    ready(env)
    listed = call("cad_project_get", {"project": "Demo"})["to_confirm"]
    assert listed["count"] == len(listed["items"]) > 1 and not any(i["confirmed"] for i in listed["items"])
    log = []
    assert approve(env, engineer(log)) == 0
    assert sum("接受”或“退回" in p for p in log) == listed["count"]
    assert sum("以上全部说明" in p for p in log) == 1
    rows = signed(env)["value"]["confirmations"]
    for row in rows:
        assert {"key", "text", "decision", "reason", "by", "at"} <= set(row)
        assert row["decision"] == "accept" and row["by"] == "张工" and row["reason"]
    assert {i["key"] for i in listed["items"]} <= {r["key"] for r in rows}
    after = call("cad_project_get", {"project": "Demo"})["to_confirm"]
    assert all(i["confirmed"] for i in after["items"])
    screen = capsys.readouterr().out
    assert "假定值" in screen and "工艺量" in screen and "[assumed_value]" not in screen

    # 改掉一个目标点的依据：只有它那一条要重新确认，其余沿用并显示
    plan = layout()
    plan["targets"][0]["basis"] = "改过依据"
    put("layout", plan)
    gate = call("cad_project_get", {"project": "Demo"})["gates"]["concept"]
    assert gate["status"] == "invalid" and any("确认项改变" in c and "改过依据" in c for c in gate["changed"])
    log = []
    assert approve(env, engineer(log)) == 0
    assert sum("接受”或“退回" in p for p in log) == 1
    assert "沿用上次签署的确认" in capsys.readouterr().out


@pytest.mark.parametrize("edit,word", [
    (lambda rows: rows.pop(), "确认项新增"),
    (lambda rows: rows.append(dict(rows[0], key="0" * 16, identity="x")), "确认项减少"),
])
def test_confirmation_set_must_match(env, edit, word, capsys):
    flow.needs_geometry()
    ready(env)
    assert approve(env, flow.engineer) == 0 and gates()["concept"] == "valid"
    project = Project.open(env / "design", "Demo")
    value = project.get("approval-concept")["value"]
    edit(value["confirmations"])
    with project.lock():
        project.save("approval-concept", value, {})
    gate = call("cad_project_get", {"project": "Demo"})["gates"]["concept"]
    assert gate["status"] == "invalid" and any(word in c for c in gate["changed"])
    capsys.readouterr()


def test_more_than_twenty_items_cannot_be_signed(env, monkeypatch, capsys):
    flow.needs_geometry()
    ready(env)
    real = approval.run

    def crowded(project):
        findings, derived = real(project)
        extra = [dict(level="pending", code="brand_new_code", path=f"x[{i}]", message="m", fix="f", gate="concept")
                 for i in range(21)]
        return findings + extra, derived

    monkeypatch.setattr(approval, "run", crowded)
    log = []
    assert approve(env, engineer(log)) == 1 and signed(env) is None and not log
    assert "超过 20" in capsys.readouterr().out


def test_change_during_confirmation_is_not_signed(env, capsys):
    flow.needs_geometry()
    ready(env)

    def respond(prompt):
        if "请输入" in prompt:
            changed = layout()
            changed["mates"][1]["offset_mm"] = [160, 0]
            put("layout", changed)
        return flow.engineer(prompt)

    assert approve(env, respond) == 1 and signed(env) is None
    assert "发生变化" in capsys.readouterr().out


def test_concept_needs_a_valid_requirements_gate(env, capsys):
    flow.needs_geometry()
    ready(env)
    assert approve(env, flow.engineer) == 0
    (env / "design" / "Demo" / "approval-requirements.json").unlink()
    gate = call("cad_project_get", {"project": "Demo"})["gates"]["concept"]
    assert gate["status"] == "invalid" and "requirements 门" in gate["changed"]
    assert call("cad_project_expand", {"project": "Demo"})["error"]["code"] == "POLICY_DENIED"
    capsys.readouterr()
    assert approve(env, flow.engineer) == 1
    assert "先签 requirements" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["approval-concept", "concept"])
def test_hand_edited_project_file_is_rejected(env, name, capsys):
    flow.needs_geometry()
    ready(env)
    assert approve(env, flow.engineer) == 0
    path = env / "design" / "Demo" / f"{name}.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["value"]["by" if "approval" in name else "interfaces"] = "李工" if "approval" in name else []
    path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    assert call("cad_project_expand", {"project": "Demo"})["error"]["code"] == "SPEC_INVALID"
    capsys.readouterr()


def test_every_pending_code_is_classified():
    """扫描 design 包里发出 pending 的调用；新增 code 必须登记到 confirm。"""
    codes = set()
    for path in (Path(approval.__file__).parent).glob("*.py"):
        for function in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(function, ast.FunctionDef):
                continue
            tables = {n.elts[0].value for n in ast.walk(function) if isinstance(n, ast.Tuple) and len(n.elts) >= 2
                      and isinstance(n.elts[0], ast.Constant) and isinstance(n.elts[0].value, str)
                      and re.fullmatch(r"[a-z]+(_[a-z]+)+", n.elts[0].value)}
            for node in ast.walk(function):
                if not (isinstance(node, ast.Call) and len(node.args) >= 3):
                    continue
                name = getattr(node.func, "attr", getattr(node.func, "id", ""))
                level, code = node.args[0], node.args[1]
                if name != "add" or (isinstance(level, ast.Constant) and level.value != "pending"):
                    continue
                if isinstance(code, ast.Constant):
                    codes.add(code.value)
                elif isinstance(code, ast.IfExp):
                    codes |= {code.body.value, code.orelse.value}
                elif isinstance(level, ast.Constant):
                    codes |= tables
    errors = {"sweep_interference", "access_interference"}  # 与 pending 写在同一调用里的 error 代码
    known = confirm.CONFIRM | confirm.LIMIT | confirm.BLOCKING
    assert codes - errors - known == set(), "未归类的 pending code"
    assert {"envelope_unresolved", "not_checked", "assembly_pose_unchecked", "access_missing"} <= codes


def test_unknown_code_needs_confirmation():
    row = dict(level="pending", code="never_seen", path="p", message="m")
    assert confirm.classify(row) == "confirm"
    for code in ("calculation_unverified", "cell_unverified"):
        assert confirm.classify(dict(row, level="warning", code=code)) == "confirm"
    for code in ("cell_bound", "cell_converted"):
        assert confirm.classify(dict(row, level="warning", code=code)) is None and code in check.EXCEPTIONS


def test_key_follows_objects_states_and_overlap():
    row = dict(level="pending", code="envelope_unresolved", path="machine.pairs[a|b]", message="m",
               objects=["b", "a"], states=["up"], overlap_mm=[12.0, 12.0, 30.0])
    same = dict(row, objects=["a", "b"], overlap_mm=[12.04, 12.0, 30.0])
    assert confirm.key(row) == confirm.key(same)
    for other in (dict(row, states=["down"]), dict(row, overlap_mm=[12.2, 12.0, 30.0]), dict(row, objects=["a", "c"])):
        assert confirm.key(row) != confirm.key(other)


# ---------------- 库数据、返回内容、命令行 ----------------
def test_library_data_change_voids_signature(env, monkeypatch, capsys):
    flow.needs_geometry()
    ready(env)
    assert approve(env, flow.engineer) == 0
    real = Library.default.__func__

    def changed(cls):
        library = real(cls)
        for item in library.items.values():
            item["properties"] = {**item.get("properties", {}), "库数据版本": "2"}
        return library

    monkeypatch.setattr(Library, "default", classmethod(changed))
    gate = call("cad_project_get", {"project": "Demo"})["gates"]["concept"]
    assert gate["status"] == "invalid" and "expansion" in gate["changed"]
    capsys.readouterr()


def test_expand_returns_frames_and_poses_and_check_folds(env):
    ready(env)
    out = call("cad_project_expand", dict(project="Demo", trial=True))
    cylinder = out["instances"][1]
    assert cylinder["interfaces"]["rod_end"]["moves_with"] == "rod" and "push" in cylinder["action_points"]
    assert cylinder["motions"]["rod"]["travel_mm"] == 50
    assert out["machine"]["poses"]["up"]["Push"]["offset"][2] == pytest.approx(BASE_T + ROD_END_Z + 50)
    result = checked()
    [folded] = [f for f in result["findings"] if f["code"] == "assumed_value" and f["path"] == "(folded)"]
    full = call("cad_project_get", dict(project="Demo", part="findings/assumed_value"))
    assert full["count"] == folded["count"] == len(full["value"]) > 20
    assert sum(f["code"] == "assumed_value" for f in result["findings"]) == 11


def test_cli_survives_a_gbk_console(env, monkeypatch):
    flow.needs_geometry()
    design = concept()
    design["instances"][0]["reason"] = "Ø12 杆，容积 5 mm³"
    ready(env, design=design)
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="gbk"))
    assert approve(env, flow.engineer) == 0
    sys.stdout.flush()
    assert "?12" in raw.getvalue().decode("gbk")


def test_desktop_forwards_design_command():
    source = Path(approval.__file__).parents[1] / "desktop" / "app.py"
    assert '"design"}' in re.search(r"CLI_COMMANDS = .*", source.read_text(encoding="utf-8"))[0]


# ---------------- 试算与正式 ----------------
def build(steps, change=None, dry_run=False):
    change = change or call("cad_change_begin", {"project": "Demo"})["change_id"]
    return call("cad_build_checked", {"request": dict(steps=steps, change_id=change, dry_run=dry_run)}), change


def expand(**extra):
    out = call("cad_project_expand", dict(project="Demo", **extra))
    assert out["ok"], out
    return [s for r in out["requests"] for s in r["steps"]]


def test_trial_parts_are_marked_and_cannot_be_released(env):
    flow.needs_geometry()
    ready(env)
    steps = expand(trial=True)
    assembly, drawing = steps[-2]["spec"], steps[-1]["spec"]
    assert drawing["model"] == "Machine_Asm" and drawing["title_block"]["revision"] == "TRIAL"
    assert "试算，未经审批" in drawing["notes"] and drawing["title_block"]["CADMCP_DESIGN"] == "TRIAL:Demo"
    assert assembly["properties"]["CADMCP_DESIGN"] == "TRIAL:Demo"
    built, _ = build(steps)
    assert built["ok"], built
    out = call("cad_change_commit", {"revision": "A"})
    assert not out["ok"] and "TRIAL" in out["error"]["message"], out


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


@pytest.mark.parametrize("index,tamper", [(-1, without_note), (-1, without_mark), (-1, without_both),
                                          (-1, signed_mark), (0, without_mark), (0, signed_mark)])
def test_trial_cannot_be_turned_into_formal_by_editing(env, index, tamper):
    ready(env)
    steps = copy.deepcopy(expand(trial=True))
    tamper(steps[index]["spec"])
    out, _ = build(steps, dry_run=True)
    assert not out["ok"] and out["error"]["code"] == "CHECKS_NOT_PASSED", out


def test_formal_steps_need_a_live_signature_and_unchanged_specs(env, capsys):
    flow.needs_geometry()
    ready(env)
    assert approve(env, flow.engineer) == 0
    steps = expand()
    mark = steps[0]["spec"]["properties"]["CADMCP_DESIGN"]
    assert mark.startswith("SIGNED:Demo:") and "TRIAL" not in json.dumps(steps)
    built, change = build(steps, dry_run=True)
    assert built["ok"], built
    altered = copy.deepcopy(steps)
    altered[0]["spec"]["title"] = "改过的标题"
    assert "不一致" in build(altered, change, dry_run=True)[0]["error"]["message"]
    unmarked = copy.deepcopy(altered)
    without_mark(unmarked[0]["spec"])
    assert "没有 CADMCP_DESIGN" in build(unmarked, change, dry_run=True)[0]["error"]["message"]
    other = dict(kind="part", name="Legacy_Plate", part_no="LEG-01", title="旧件", material="45#",
                 base=dict(type="extrude", thickness=10, profile=dict(shape="rect", width=50, height=40)))
    assert build([{"spec": other}], change, dry_run=True)[0]["ok"]  # 不走设计项目的件不受影响
    changed = concept()
    changed["instances"][0]["reason"] = "签后改了"
    put("concept", changed)
    assert "失效" in build(steps, change, dry_run=True)[0]["error"]["message"]
    capsys.readouterr()
