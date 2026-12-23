"""整机布置接入设计项目主流程：提交、检查、签署、展开出总装、明细，以及反例（第 1 份，共 4 份，按用时均分）。"""
from layout_flow import *  # noqa: F403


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
