"""没提交的会话接着画：默认不另起、切回、CadMCP 重启后从磁盘恢复。

模拟 SolidWorks 没有装配和工程图的原生回读，下面用 stub_readback 按 SolidWorks 的回读约定补上
（零件仍走适配器真实的冷读代码）；真机行为未在这里验证。
"""
import json
import logging
from pathlib import Path

import pytest

from cadmcp.errors import CadError
from cadmcp.gateway import resume
from cadmcp.gateway.service import CadService
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from test_output_dir import out, service  # noqa: F401
from test_sw_fake import _stub_assembly_print, sw_svc  # noqa: F401


def restart(tmp_path, svc):
    """CadMCP 重启：内存全丢，CAD 目标沿用。"""
    again = service(tmp_path)
    again.targets.update(svc.targets)
    again.active_target = svc.active_target
    for target in svc.targets.values():
        target.generated_session = None
    return again


def plate(name="Plate", part_no="P-001", width=80):
    return PartSpec.model_validate({
        "name": name, "part_no": part_no, "title": name, "material": "AL6061-T6",
        "base": {"type": "extrude", "thickness": 10, "profile": {"shape": "rect", "width": width, "height": 60}}})


ASM = AssemblySpec.model_validate({"name": "Asm", "part_no": "A-001", "title": "组件",
                                   "components": [{"id": "plate", "source": "part:Plate"}]})


def drawing(model="Plate"):
    return DrawingSpec.model_validate({"model": model, "title_block": {"designer": "AI"}})


def files(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in Path(root).rglob("*") if p.is_file()}


def draw(svc, out, project="P", assembly=True):
    begun = svc.change_begin(project, output_dir=str(out))
    made = {"Plate": svc.build(plate())}
    if assembly:
        made["Asm"] = svc.build(ASM)
    made["Plate_DRW"] = svc.build(drawing())
    return begun, {name: Path(result["file"]) for name, result in made.items()}


def record(begun):
    return json.loads((Path(begun["workspace"]) / resume.RECORD).read_text(encoding="utf-8"))


# ---------------- A：默认不另起 ----------------
def test_ask_refuses_and_changes_nothing(tmp_path, out):
    svc = service(tmp_path)
    begun, _ = draw(svc, out)
    before = files(tmp_path / "ws"), sorted(p.name for p in out.iterdir())
    with pytest.raises(CadError) as caught:
        svc.change_begin("P", output_dir=str(out))
    error = caught.value
    assert begun["change_id"] in error.message and begun["model_dir"] in error.message and "3 个模型" in error.message
    assert 'existing="continue"' in error.hint and 'existing="new"' in error.hint
    assert error.details["unfinished"][0]["change_id"] == begun["change_id"]
    assert (files(tmp_path / "ws"), sorted(p.name for p in out.iterdir())) == before
    assert svc.current == begun["change_id"]
    again = restart(tmp_path, svc)
    with pytest.raises(CadError, match="没提交的会话"):
        again.change_begin("P", output_dir=str(out))
    # 别的项目、别的目录照常新建
    assert again.change_begin("Q", output_dir=str(out))["ok"]
    assert again.change_begin("P", output_dir=str(out.parent / "别处"))["ok"]


def test_without_output_dir_matches_by_target(tmp_path):
    svc = service(tmp_path)
    svc.change_begin("P")
    svc.build(plate())
    with pytest.raises(CadError, match="没提交的会话"):
        svc.change_begin("P")
    other = next(t for t in svc.targets if t != svc.active_target)
    assert svc.change_begin("P", target=other)["ok"]


def test_empty_session_is_reused_without_a_second_folder(tmp_path, out):
    svc = service(tmp_path)
    first = svc.change_begin("P", output_dir=str(out))
    second = svc.change_begin("P", output_dir=str(out))
    assert second["change_id"] == first["change_id"] and second["reused_empty_session"]
    again = restart(tmp_path, svc)
    third = again.change_begin("P", output_dir=str(out))
    assert third["change_id"] == first["change_id"] and third["model_dir"] == first["model_dir"]
    assert sorted(p.name for p in out.iterdir()) == ["P"]


def test_committed_session_does_not_block(tmp_path, out):
    svc = service(tmp_path)
    draw(svc, out)
    svc.commit("A", "首版")
    assert Path(svc.change_begin("P", output_dir=str(out))["model_dir"]).parent.name == "P-2"


def test_abandoned_session_stays_quiet_after_its_replacement_is_committed(tmp_path, out):
    svc = service(tmp_path)
    draw(svc, out)
    svc.change_begin("P", output_dir=str(out), existing="new")
    svc.build(plate())
    svc.commit("A", "首版")
    assert restart(tmp_path, svc).change_begin("P", output_dir=str(out))["ok"]


def test_new_creates_a_second_folder_and_stops_asking_about_the_old_one(tmp_path, out):
    svc = service(tmp_path)
    old, _ = draw(svc, out)
    kept = files(old["model_dir"])
    new = svc.change_begin("P", output_dir=str(out), existing="new")
    assert Path(new["model_dir"]).parent.name == "P-2" and files(old["model_dir"]) == kept
    svc.build(plate("Other", "P-002"))
    again = restart(tmp_path, svc)
    with pytest.raises(CadError) as caught:
        again.change_begin("P", output_dir=str(out))
    assert [r["change_id"] for r in caught.value.details["unfinished"]] == [new["change_id"]]
    # 旧的仍可按 change_id 接回
    assert again.change_begin("P", output_dir=str(out), existing=old["change_id"])["model_dir"] == old["model_dir"]


# ---------------- B：接着画 ----------------
def test_continue_switches_back_in_memory(tmp_path, out):
    svc = service(tmp_path)
    first, _ = draw(svc, out)
    svc.change_begin("Q", output_dir=str(out))
    back = svc.change_begin("P", output_dir=str(out), existing="continue")
    assert back["change_id"] == first["change_id"] == svc.current and back["resumed"]
    assert {m["name"] for m in back["models"]} == {"Plate", "Asm", "Plate_DRW"}
    assert svc.targets[svc.active_target].generated_session == first["change_id"]
    svc.build(plate("Other", "P-002"))


def test_continue_argument_errors(tmp_path, out):
    svc = service(tmp_path)
    with pytest.raises(CadError, match="没有可接着画的会话"):
        svc.change_begin("P", output_dir=str(out), existing="continue")
    with pytest.raises(CadError, match="bad existing"):
        svc.change_begin("P", output_dir=str(out), existing="resume")
    with pytest.raises(CadError, match="不能同时传"):
        svc.change_begin("P", output_dir=str(out), existing="continue", base_revision="A")


def test_tool_passes_existing(tmp_path, out):
    from cadmcp.gateway import server

    svc = service(tmp_path)
    server.init(svc)
    first = server.cad_change_begin("P", output_dir=str(out))
    server.cad_build_part(plate())
    refused = server.cad_change_begin("P", output_dir=str(out))
    assert not refused["ok"] and refused["error"]["details"]["unfinished"]
    assert server.cad_change_begin("P", output_dir=str(out), existing="continue")["change_id"] == first["change_id"]


def test_switching_back_reports_files_edited_meanwhile(tmp_path, out):
    svc = service(tmp_path)
    _, made = draw(svc, out, assembly=False)
    svc.change_begin("Q", output_dir=str(out))
    made["Plate"].write_bytes(made["Plate"].read_bytes() + b"\n")
    back = svc.change_begin("P", output_dir=str(out), existing="continue")
    assert back["externally_modified"] == [str(made["Plate"])]
    svc.build(plate("Other", "P-002"))
    _, resumed = resume_in(tmp_path, out, svc)
    assert {r["model"] for r in resumed["changed_files"]} == {"Plate", "Plate_DRW"}


def test_restore_releases_the_open_sessions_documents_first(tmp_path, out, monkeypatch):
    svc = service(tmp_path)
    draw(svc, out)
    again = restart(tmp_path, svc)
    other = again.change_begin("Q", output_dir=str(out))
    again.build(plate())
    target = again.targets[again.active_target]
    released = []
    monkeypatch.setattr(target.adapter, "unload_generated", lambda paths: released.extend(paths))
    again.change_begin("P", output_dir=str(out), existing="continue")
    assert Path(other["model_dir"]) / "Plate.mprt" in released


# ---------------- C：重启后恢复 ----------------
def test_restart_restores_mock_session_then_commits(tmp_path, out):
    svc = service(tmp_path)
    begun, made = draw(svc, out)
    svc.checkpoint("第一步")
    saved = files(begun["model_dir"])
    row = record(begun)
    assert [m["name"] for m in row["models"]] == ["Plate", "Asm", "Plate_DRW"]
    assert all(m["files"] for m in row["models"]) and row["identity"]["cad"] == "solidworks"
    assert "measured" not in json.dumps(row) and row["checkpoints"] == ["begin", "第一步"]

    again = restart(tmp_path, svc)
    resumed = again.change_begin("P", output_dir=str(out), existing="continue")
    assert resumed["change_id"] == begun["change_id"] and resumed["model_dir"] == begun["model_dir"]
    assert "changed_files" not in resumed and files(begun["model_dir"]) == saved
    assert {m["name"] for m in resumed["models"]} == {"Plate", "Asm", "Plate_DRW"}
    assert again.change_status()["checkpoints"] == [(0, "resume")]
    again.build(plate("Other", "P-002"))
    again.rollback(0)
    assert files(begun["model_dir"]) == saved and set(again._models()) == {"Plate", "Asm", "Plate_DRW"}
    again.build(plate("Other", "P-002"))
    released = Path(again.commit("A", "首版")["release"])
    assert released == out.resolve() / "发布" / "P" / "A" and (released / "Other.mprt").is_file()
    with pytest.raises(CadError, match="没有可接着画的会话"):
        restart(tmp_path, again).change_begin("P", output_dir=str(out), existing="continue")
    assert sorted(p.name for p in out.iterdir()) == ["P", "发布"]


def stub_readback(monkeypatch, adapter, links):
    """links: 文件名 → 它直接引用的文件名。返回回读过的文件名。"""
    real, read = adapter.read_cold_native, []

    def references(path, preload=()):
        return {(Path(path).parent / n).resolve() for n in links.get(Path(path).name, ())}

    def cold(path, expected):
        read.append(path.name)
        if path.suffix == ".SLDPRT":
            return real(path, expected)
        assert set(expected) == references(path)
        return {"source": "cad", "file": str(path), "references": [str(p) for p in expected],
                "kind": {".SLDASM": "assembly", ".SLDDRW": "drawing"}[path.suffix],
                "mass_kg": 2.5, "bbox_mm": [80.0, 60.0, 10.0]}

    real_part = adapter.read_recovery_part

    def part(path, spec, resolved):
        read.append(path.name)
        return real_part(path, spec, resolved)

    monkeypatch.setattr(adapter, "reference_paths", references)
    monkeypatch.setattr(adapter, "read_cold_native", cold)
    monkeypatch.setattr(adapter, "read_recovery_part", part)
    return read


LINKS = {"Asm.SLDASM": ["Plate.SLDPRT"], "Plate_DRW.SLDDRW": ["Plate.SLDPRT"], "Asm_DRW.SLDDRW": ["Asm.SLDASM"]}


@pytest.fixture
def sw(tmp_path, out, sw_svc, monkeypatch):
    svc, adapter = sw_svc
    _stub_assembly_print(monkeypatch)
    read = stub_readback(monkeypatch, adapter, LINKS)
    begun, made = draw(svc, out)
    made["Asm_DRW"] = Path(svc.build(drawing("Asm"))["file"])
    return svc, adapter, begun, made, read


def resume_in(tmp_path, out, svc):
    again = restart(tmp_path, svc)
    return again, again.change_begin("P", output_dir=str(out), existing="continue")


def test_restart_restores_solidworks_session_with_fresh_readback(tmp_path, out, sw, monkeypatch):
    svc, adapter, begun, made, read = sw
    saved = files(begun["model_dir"])
    record_file = Path(begun["export_dir"]) / "interference.json"
    record_file.parent.mkdir(exist_ok=True)
    record_file.write_text("{}", encoding="utf-8")
    read.clear()
    again, resumed = resume_in(tmp_path, out, svc)
    assert resumed["change_id"] == begun["change_id"] and "changed_files" not in resumed
    assert sorted(read[:4]) == sorted(p.name for p in made.values())
    models = again._models()
    assert set(models) == set(made) and models["Asm"].measured["mass_kg"] == 2.5
    assert models["Plate"].measured["source"] == "cad" and files(begun["model_dir"]) == saved
    # 干涉检查和签署不沿用
    assert not record_file.exists() and not again.change_status()["gates"]["interference_clear"]
    again.build(plate("Other", "P-002"))
    assert (Path(begun["model_dir"]) / "Other.SLDPRT").is_file()
    monkeypatch.setattr(adapter, "measure_interference", lambda _path: {"method": "exact", "interferences": []})
    again.interference("Asm")
    # 模拟装配图回读不出明细表，重启前判定的错误要原样带过来，不能因为重启变成通过
    assert not again.change_status()["gates"]["drawings_no_error"]
    with pytest.raises(CadError, match="签署"):  # 重启不能绕过图纸签署
        again.commit("A", "首版")
    again.policy.require_drawing_signature = False
    with pytest.raises(CadError, match="drawings_no_error"):
        again.commit("A", "首版")


def test_restart_solidworks_add_part_and_commit(tmp_path, out, sw_svc, monkeypatch):
    """模拟 SolidWorks 发布不了工程图，提交只验证零件和装配。"""
    svc, adapter = sw_svc
    stub_readback(monkeypatch, adapter, LINKS)
    monkeypatch.setattr(adapter, "measure_interference", lambda _path: {"method": "exact", "interferences": []})
    begun = svc.change_begin("P", output_dir=str(out))
    svc.build(plate())
    svc.build(ASM)
    again, resumed = resume_in(tmp_path, out, svc)
    assert resumed["change_id"] == begun["change_id"] and "changed_files" not in resumed
    again.build(plate("Other", "P-002"))
    again.interference("Asm")
    again.policy.require_drawing_signature = False
    again.policy.commit_requires = [g for g in again.policy.commit_requires if g != "every_part_has_drawing"]
    released = Path(again.commit("A", "首版")["release"])
    assert released == out.resolve() / "发布" / "P" / "A" and (released / "Other.SLDPRT").is_file()


@pytest.mark.parametrize("damage", ["changed", "missing", "in_use"])
def test_damaged_file_is_reported_not_trusted_and_not_overwritten(tmp_path, out, sw, damage):
    svc, adapter, begun, made, _ = sw
    part = made["Plate"]
    if damage == "changed":
        part.write_bytes(part.read_bytes() + b"by hand")
    elif damage == "missing":
        part.unlink()
    else:
        part.with_name("~$" + part.name).write_bytes(b"")
    saved = files(begun["model_dir"])
    again, resumed = resume_in(tmp_path, out, svc)
    rows = {r["model"]: r for r in resumed["changed_files"]}
    assert rows["Plate"]["status"] == damage and str(part) in rows["Plate"]["files"] and rows["Plate"]["action"]
    assert {name for name, r in rows.items() if r["status"] == "dependency"} == {"Asm", "Plate_DRW", "Asm_DRW"}
    assert not again._models() and files(begun["model_dir"]) == saved
    status = again.change_status()
    assert status["unresolved_models"] == ["Asm", "Asm_DRW", "Plate", "Plate_DRW"]
    assert not status["gates"]["resumed_files_resolved"]
    with pytest.raises(CadError, match="还没重建"):
        again.commit("A", "首版")
    # 再重启一次，问题仍在
    third, repeated = resume_in(tmp_path, out, again)
    assert {r["model"] for r in repeated["changed_files"]} == set(rows)
    if damage == "changed":
        with pytest.raises(CadError, match="之外被改过"):
            third.build(plate())
        assert files(begun["model_dir"]) == saved
        part.rename(part.with_name("Plate_手改.SLDPRT"))
    if damage == "in_use":
        part.with_name("~$" + part.name).unlink()
    for spec in (plate(), ASM, drawing(), drawing("Asm")):
        third.build(spec)
    assert third.change_status()["gates"]["resumed_files_resolved"]


def test_changed_spec_sidecar_is_not_trusted(tmp_path, out):
    svc = service(tmp_path)
    begun, made = draw(svc, out, assembly=False)
    sidecar = made["Plate"].with_name("Plate.spec.json")
    sidecar.write_text(sidecar.read_text(encoding="utf-8").replace("80", "90"), encoding="utf-8")
    again, resumed = resume_in(tmp_path, out, svc)
    assert {r["model"]: r["status"] for r in resumed["changed_files"]} == {"Plate": "changed", "Plate_DRW": "dependency"}
    with pytest.raises(CadError, match="之外被改过"):
        again.build(plate())


def test_hand_edit_during_a_live_session_is_not_absorbed(tmp_path, out):
    svc = service(tmp_path)
    begun, made = draw(svc, out, assembly=False)
    made["Plate"].write_bytes(made["Plate"].read_bytes() + b"\n")
    svc.build(plate("Other", "P-002"))  # 之后的正常操作不能把手改内容记成平台产物
    _, resumed = resume_in(tmp_path, out, svc)
    assert {r["model"] for r in resumed["changed_files"]} == {"Plate", "Plate_DRW"}
    assert {m["name"] for m in resumed["models"]} == {"Other"}


def test_failed_readback_leaves_nothing_half_restored(tmp_path, out, sw, monkeypatch):
    svc, adapter, begun, made, _ = sw
    workspace = Path(begun["workspace"])
    good = adapter.read_cold_native

    def broken(path, expected):
        if path.suffix == ".SLDASM":
            raise CadError("NATIVE_ERROR", "读不出来")
        return good(path, expected)

    monkeypatch.setattr(adapter, "read_cold_native", broken)
    saved = files(begun["model_dir"]), files(workspace)
    again = restart(tmp_path, svc)
    with pytest.raises(CadError, match="读不出来"):
        again.change_begin("P", output_dir=str(out), existing="continue")
    assert not again.sessions and not again.models and not again.current
    assert (files(begun["model_dir"]), files(workspace)) == saved
    monkeypatch.setattr(adapter, "read_cold_native", good)
    assert again.change_begin("P", output_dir=str(out), existing="continue")["change_id"] == begun["change_id"]


def test_failed_checkpoint_keeps_old_snapshots(tmp_path, out, monkeypatch):
    svc = service(tmp_path)
    begun, _ = draw(svc, out)
    workspace = Path(begun["workspace"])
    saved = files(workspace)

    def full(*_args, **_kwargs):
        raise OSError("disk full")

    again = restart(tmp_path, svc)
    monkeypatch.setattr("cadmcp.changeset.shutil.copytree", full)
    with pytest.raises(CadError, match="disk full"):
        again.change_begin("P", output_dir=str(out), existing="continue")
    assert files(workspace) == saved and not again.sessions


def test_different_target_is_refused(tmp_path, out):
    svc = service(tmp_path)
    begun, _ = draw(svc, out)
    row = record(begun)
    row["identity"]["version"] = "2099"
    (Path(begun["workspace"]) / resume.RECORD).write_text(json.dumps(row), encoding="utf-8")
    again = restart(tmp_path, svc)
    with pytest.raises(CadError, match="另一个 CAD 目标"):
        again.change_begin("P", output_dir=str(out), existing="continue")
    assert not again.sessions


def test_revision_and_imported_sessions_are_refused(tmp_path, out, sw_svc):
    svc, _ = sw_svc
    svc.change_begin("P", output_dir=str(out))
    svc.build(plate())
    svc.commit("A", "首版")
    svc.change_begin("P", base_revision="A")
    again = restart(tmp_path, svc)
    with pytest.raises(CadError) as caught:
        again.change_begin("P", output_dir=str(out), existing="continue")
    assert 'base_revision="A"' in caught.value.hint and not again.sessions
    assert again.change_status()["unfinished"][0]["resumable"] is False
    assert again.change_begin("P", base_revision="A", existing="new")["ok"]

    for target in svc.targets.values():
        target.generated_session = None  # 回到仍在运行的原服务
    library = tmp_path / "原件"
    library.mkdir()
    (library / "a.SLDPRT").write_bytes(b"x")
    svc.policy.read_allow.append(library)
    svc.change_begin("Q", sources=[str(library)], output_dir=str(out))
    again = restart(tmp_path, svc)
    again.policy.read_allow.append(library)
    with pytest.raises(CadError) as caught:
        again.change_begin("Q", output_dir=str(out), existing="continue")
    assert "导入过已有文件" in caught.value.hint


def test_session_from_before_recovery_records(tmp_path, out):
    svc = service(tmp_path)
    begun, _ = draw(svc, out)
    (Path(begun["workspace"]) / resume.RECORD).unlink()
    again = restart(tmp_path, svc)
    with pytest.raises(CadError) as caught:
        again.change_begin("P", output_dir=str(out))
    assert "旧版本" in caught.value.hint and begun["model_dir"] in caught.value.message
    with pytest.raises(CadError, match="没提交的会话"):
        again.change_begin("P", output_dir=str(out), existing="continue")
    assert Path(again.change_begin("P", output_dir=str(out), existing="new")["model_dir"]).parent.name == "P-2"


def test_record_write_failure_does_not_fail_the_build(tmp_path, out, monkeypatch, caplog):
    svc = service(tmp_path)
    svc.change_begin("P", output_dir=str(out))

    def refuse(*_args):
        raise OSError("read only")

    monkeypatch.setattr(resume, "_atomic_write", refuse)
    with caplog.at_level(logging.WARNING, "cadmcp"):
        assert svc.build(plate())["ok"]
    assert "写恢复记录失败" in caplog.text


# ---------------- D：状态 ----------------
def test_status_without_session_lists_unfinished(tmp_path, out):
    svc = service(tmp_path)
    with pytest.raises(CadError, match="no active change session"):
        svc.change_status()
    begun, _ = draw(svc, out)
    status = restart(tmp_path, svc).change_status()
    row, = status["unfinished"]
    assert status["change_id"] is None
    assert (row["project"], row["model_dir"], row["models"], row["resumable"]) == ("P", begun["model_dir"], 3, True)
    assert row["updated"] and "continue" in status["next"]


def test_naming_rules_are_returned_when_continuing(tmp_path, out):
    from cadmcp.drawing_info import DrawingInfo
    from cadmcp.gateway import server

    svc = service(tmp_path)
    svc.drawing_info_file = tmp_path / "drawing-info.json"
    DrawingInfo(project_name="示例产线").save(svc.drawing_info_file)
    server.init(svc)
    server.cad_change_begin("P", output_dir=str(out))
    server.cad_build_part(plate())
    resumed = server.cad_change_begin("P", output_dir=str(out), existing="continue")
    assert resumed["resumed"] and resumed["naming"] == {"project_name": "示例产线"}
