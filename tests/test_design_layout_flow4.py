"""整机布置接入设计项目主流程：提交、检查、签署、展开出总装、明细，以及反例（第 4 份，共 4 份，按用时均分）。"""
from layout_flow import *  # noqa: F403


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


def test_layout_is_documented(env):
    out = call("cad_describe", dict(id="data/design-layout"))
    assert out["ok"] and "ground" in out["input_schema"]["required"]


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


@pytest.mark.parametrize("respond", [
    engineer([], decide=lambda n: "退回"), engineer([], decide=lambda n: "全部接受"), engineer([], reason=""),
    lambda prompt: flow.engineer(prompt) if "以上全部说明" not in prompt else "",
])
def test_refusing_any_item_leaves_gate_unsigned(env, respond, capsys):
    ready(env)
    assert approve(env, respond) == 1 and signed(env) is None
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


def test_desktop_forwards_design_command():
    """打包程序带 design 参数时走命令行，不启动界面。"""
    from cadmcp.desktop.app import CLI_COMMANDS

    assert "design" in CLI_COMMANDS
