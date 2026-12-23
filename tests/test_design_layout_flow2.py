"""整机布置接入设计项目主流程：提交、检查、签署、展开出总装、明细，以及反例（第 2 份，共 4 份，按用时均分）。"""
from layout_flow import *  # noqa: F403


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


def test_old_signature_record_without_layout_keys(env):
    ready(env, plan=False)
    assert flow.approve(env / "ws", "Demo", "concept") == 0
    project = Project.open(env / "design", "Demo")
    findings, derived = check.run(project)
    assert set(derived) == {"expansion"}
    assert approval.statuses(project, derived)["concept"]["status"] == "valid"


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


@pytest.mark.parametrize("index,tamper", [(-1, without_note), (-1, without_mark), (-1, without_both),
                                          (-1, signed_mark), (0, without_mark), (0, signed_mark)])
def test_trial_cannot_be_turned_into_formal_by_editing(env, index, tamper):
    ready(env)
    steps = copy.deepcopy(expand(trial=True))
    tamper(steps[index]["spec"])
    out, _ = build(steps, dry_run=True)
    assert not out["ok"] and out["error"]["code"] == "CHECKS_NOT_PASSED", out
