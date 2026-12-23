"""整机布置接入设计项目主流程：提交、检查、签署、展开出总装、明细，以及反例（第 3 份，共 4 份，按用时均分）。"""
from layout_flow import *  # noqa: F403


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
