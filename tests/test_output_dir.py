"""cad_change_begin 的 output_dir：图纸保存到 AI 软件指定的目录，不落在工作区。"""
import json
import os
from pathlib import Path

import pytest

from cadmcp.changeset import refuse_foreign
from cadmcp.errors import CadError
from cadmcp.gateway.service import CadService
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.release import PublishedRevision
from cylinder_station import BASE_PLATE, MOUNT_PLATE
from test_sw_fake import sw_svc  # noqa: F401  续版需要能回读原生件的目标

NATIVE = {".mprt", ".masm", ".mdrw", ".pdf", ".step", ".dxf", ".svg", ".png"}


@pytest.fixture
def out(tmp_path):
    (tmp_path / "AI 项目").mkdir()
    return tmp_path / "AI 项目" / "夹具 目录"  # 本身还不存在，上级存在


def service(tmp_path, **policy):
    path = None
    if policy:
        path = tmp_path / "policy.yaml"
        path.write_text(json.dumps(policy), encoding="utf-8")
    return CadService.from_config(None, str(path) if path else None, str(tmp_path / "ws"))


def restart(tmp_path, svc):
    """同一工作区上重建服务，CAD 目标沿用。"""
    again = service(tmp_path)
    again.targets.update(svc.targets)
    again.select_target("fake-sw")
    for target in svc.targets.values():
        target.generated_session = None
    return again


def build(svc, spec=BASE_PLATE, drawing=False):
    """模拟目标的续版只支持零件，需要图纸时才传 drawing=True。"""
    part = svc.build(PartSpec.model_validate(spec))
    if drawing:
        svc.build(DrawingSpec.model_validate({"model": spec["name"], "title_block": {"designer": "AI"}}))
    return part


def files(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def workspace_drawings(tmp_path):
    """工作区里除 snapshots、src 以外的原生文件和图纸。"""
    return [p for p in (tmp_path / "ws").rglob("*") if p.is_file() and p.suffix.lower() in NATIVE
            and not {"snapshots", "src"} & set(p.relative_to(tmp_path / "ws").parts)]


def test_files_go_to_the_given_directory(tmp_path, out):
    svc = service(tmp_path)
    begun = svc.change_begin("夹具 A", output_dir=str(out))
    out = out.resolve()
    assert begun["output_dir"] == str(out)
    assert begun["model_dir"] == str(out / "夹具 A" / "模型图纸")
    assert begun["export_dir"] == str(out / "夹具 A" / "导出")
    part = build(svc, drawing=True)
    assert Path(part["file"]).parent == out / "夹具 A" / "模型图纸"
    assert list((out / "夹具 A" / "模型图纸").glob("*.spec.json"))
    review = svc.prepare_review()
    assert Path(review["report"]).is_relative_to(out / "夹具 A" / "导出")
    assert not workspace_drawings(tmp_path)
    assert not (Path(begun["workspace"]) / "work").exists() and not (Path(begun["workspace"]) / "out").exists()
    assert (Path(begun["workspace"]) / "changeset.jsonl").is_file()
    assert svc.change_status()["model_dir"] == begun["model_dir"]
    first = json.loads((Path(begun["workspace"]) / "changeset.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert first["args"]["model_dir"] == begun["model_dir"]


def test_existing_content_is_never_touched(tmp_path, out):
    (out / "P" / "模型图纸").mkdir(parents=True)
    (out / "P" / "模型图纸" / "Base.mprt").write_text("用户的文件", encoding="utf-8")
    (out / "说明.txt").write_text("用户的说明", encoding="utf-8")
    (out / "P-2").write_text("同名文件", encoding="utf-8")
    before = files(out)
    svc = service(tmp_path)
    begun = svc.change_begin("P", output_dir=str(out))
    assert Path(begun["model_dir"]).parent.name == "P-3"
    build(svc)
    svc.commit("A", "首版")
    assert {name: data for name, data in files(out).items() if name in before} == before
    with pytest.raises(CadError):  # 用户文件不因此变成可读
        svc.policy.check_read(out / "P" / "模型图纸" / "Base.mprt")


def test_empty_project_folder_is_used_and_release_named_folder_avoided(tmp_path, out):
    (out / "P").mkdir(parents=True)
    svc = service(tmp_path)
    assert Path(svc.change_begin("P", output_dir=str(out))["model_dir"]).parent.name == "P"
    assert Path(svc.change_begin("发布", output_dir=str(out))["model_dir"]).parent.name == "发布-2"


def test_user_content_in_release_folder_is_refused(tmp_path, out):
    (out / "发布" / "P").mkdir(parents=True)
    (out / "发布" / "P" / "revisions.json").write_text("用户的", encoding="utf-8")
    before = files(out)
    with pytest.raises(CadError, match="不是本平台创建"):
        service(tmp_path).change_begin("P", output_dir=str(out))
    assert files(out) == before and not (out / "P").exists()


def test_rollback(tmp_path, out, monkeypatch):
    svc = service(tmp_path)
    begun = svc.change_begin("P", output_dir=str(out))
    model_dir = Path(begun["model_dir"])
    build(svc)
    n = svc.checkpoint("一个零件")["checkpoint"]
    kept = files(model_dir)
    build(svc, MOUNT_PLATE)

    # 暂存目录换入失败时原样还原，同级不留残余
    real = Path.replace

    def broken(self, target):
        if self.name == "restored":
            raise KeyboardInterrupt
        return real(self, target)

    monkeypatch.setattr(Path, "replace", broken)
    now = files(model_dir)
    with pytest.raises(KeyboardInterrupt):
        svc._session().rollback(n)
    assert files(model_dir) == now
    assert sorted(p.name for p in model_dir.parent.iterdir()) == ["导出", "模型图纸"]
    monkeypatch.setattr(Path, "replace", real)

    (model_dir / "用户自己放的.txt").write_text("别丢", encoding="utf-8")
    svc.rollback(n)
    assert files(model_dir) == kept
    copies = [p for p in (Path(begun["workspace"]) / "rolled-back").rglob("用户自己放的.txt")]
    assert copies and all(p.read_text(encoding="utf-8") == "别丢" for p in copies)
    assert sorted(p.name for p in model_dir.parent.iterdir()) == ["导出", "模型图纸"]
    assert (Path(begun["workspace"]) / "snapshots" / str(n)).is_dir()


def test_commit_revise_and_restart(tmp_path, out, sw_svc):
    svc, _ = sw_svc
    svc.change_begin("P", output_dir=str(out))
    build(svc)
    released = Path(svc.commit("A", "首版")["release"])
    out = out.resolve()
    assert released == out / "发布" / "P" / "A"
    assert not (tmp_path / "releases" / "P").exists()
    archived = files(released)

    again = restart(tmp_path, svc)  # 服务重启后仍能读和续版
    again.policy.check_read(released / "change_report.json")
    assert PublishedRevision.read(again.policy, "P", "A").path == released
    exported = again.change_begin("P", base_revision="A")  # 不传 output_dir 沿用上一版
    assert exported["output_dir"] == str(out)
    assert Path(exported["model_dir"]) == out / "P-2" / "模型图纸"
    second = Path(again.commit("B", "改版")["release"])
    assert second == out / "发布" / "P" / "B" and files(released) == archived
    history = json.loads((out / "发布" / "P" / "revisions.json").read_text(encoding="utf-8"))
    assert [row["rev"] for row in history] == ["A", "B"]

    again.change_begin("P", base_revision="B")
    with pytest.raises(CadError, match="already released|already exists"):
        again.commit("A", "覆盖")
    assert files(released) == archived


def test_continue_into_another_directory_keeps_history(tmp_path, out, sw_svc):
    svc, _ = sw_svc
    svc.change_begin("P", output_dir=str(out))
    build(svc)
    svc.commit("A", "首版")
    other = out.parent / "另一个项目"
    svc.change_begin("P", base_revision="A", output_dir=str(other))
    released = Path(svc.commit("B", "改版")["release"])
    assert released == other.resolve() / "发布" / "P" / "B"
    history = json.loads((released.parent / "revisions.json").read_text(encoding="utf-8"))
    assert [row["rev"] for row in history] == ["A", "B"]


def test_same_revision_in_two_places_is_not_guessed(tmp_path, out, sw_svc):
    svc, _ = sw_svc
    for folder in (out, out.parent / "第二个"):
        svc.change_begin("P", output_dir=str(folder))
        build(svc)
        svc.commit("A", "首版")
    with pytest.raises(CadError, match="多处"):
        svc.change_begin("P", base_revision="A")
    with pytest.raises(CadError, match="多处"):
        svc.change_begin("P", base_revision="A", output_dir=str(out.parent / "第三个"))
    chosen = svc.change_begin("P", base_revision="A", output_dir=str(out))
    assert chosen["base_revision"] == "A" and chosen["output_dir"] == str(out.resolve())


def test_old_layout_release_can_be_continued_into_output_dir(tmp_path, out, sw_svc):
    svc, _ = sw_svc
    svc.change_begin("P")
    build(svc)
    first = Path(svc.commit("A", "首版")["release"])
    assert first.is_relative_to(tmp_path / "releases")
    svc.require_output_dir = True
    with pytest.raises(CadError, match="output_dir"):
        svc.change_begin("P", base_revision="A")
    svc.change_begin("P", base_revision="A", output_dir=str(out))
    released = Path(svc.commit("B", "改版")["release"])
    assert released == out.resolve() / "发布" / "P" / "B"


@pytest.mark.parametrize("bad", ["relative", "root", "home", "system", "install", "workspace", "above_workspace",
                                 "release", "missing_parent", "file", "session", "session_release", "read_allow",
                                 "dotdot", "link", "case"])
def test_rejected_directories(tmp_path, out, monkeypatch, bad):
    (tmp_path / "library").mkdir()
    svc = service(tmp_path, read_allow=[str(tmp_path / "library")])
    begun = svc.change_begin("P", output_dir=str(out))
    home, system = tmp_path / "home", tmp_path / "Program Files"
    home.mkdir()
    system.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("ProgramFiles", str(system))
    (tmp_path / "a-file").write_text("x", encoding="utf-8")
    import cadmcp

    if bad == "link":
        try:
            (tmp_path / "shortcut").symlink_to(tmp_path / "ws", target_is_directory=True)
        except OSError:
            pytest.skip("没有建符号链接的权限")
    if bad == "case" and not (tmp_path / "LIBRARY").exists():
        pytest.skip("文件系统区分大小写")
    target = {
        "relative": "项目", "root": Path(tmp_path.anchor), "home": home, "system": system / "项目",
        "install": Path(cadmcp.__file__).parent / "项目", "workspace": tmp_path / "ws" / "x", "above_workspace": tmp_path,
        "release": tmp_path / "releases" / "x", "missing_parent": tmp_path / "no" / "such",
        "file": tmp_path / "a-file", "session": Path(begun["model_dir"]) / "x", "session_release": out / "发布",
        "read_allow": tmp_path / "library" / "x", "dotdot": tmp_path / "AI 项目" / ".." / "ws",
        "link": tmp_path / "shortcut" / "x", "case": tmp_path / "LIBRARY" / "x",
    }[bad]
    if bad == "session_release":
        build(svc)
        svc.commit("A", "首版")
    before = sorted((tmp_path / "ws").iterdir())
    with pytest.raises(CadError, match="output_dir") as caught:
        svc.change_begin("Q", output_dir=str(target))
    assert caught.value.hint
    assert sorted((tmp_path / "ws").iterdir()) == before  # 没留下半个会话


@pytest.mark.parametrize("name", ["..", ".", "尾点."])
def test_project_name_cannot_escape(tmp_path, out, name):
    with pytest.raises(CadError):
        service(tmp_path).change_begin(name, output_dir=str(out))
    assert not out.exists()


def test_failed_begin_removes_only_what_it_created(tmp_path, out):
    out.mkdir()
    (out / "keep.txt").write_text("用户的", encoding="utf-8")
    svc = service(tmp_path)
    with pytest.raises(CadError):
        svc.change_begin("P", sources=[str(tmp_path / "not-allowed")], output_dir=str(out))
    assert [p.name for p in out.iterdir()] == ["keep.txt"]
    fresh = out.parent / "新的"
    with pytest.raises(CadError):
        svc.change_begin("P", sources=[str(tmp_path / "not-allowed")], output_dir=str(fresh))
    assert not fresh.exists()
    assert not svc.policy.session_areas()


def test_other_sessions_files_cannot_be_imported_as_originals(tmp_path, out):
    svc = service(tmp_path)
    svc.change_begin("P", output_dir=str(out))
    part = Path(build(svc)["file"])
    released = Path(svc.commit("A", "首版")["release"])
    other = service(tmp_path)
    for folder in (part.parent, part):
        with pytest.raises(CadError, match="其他会话"):
            other.change_begin("Q", sources=[str(folder)], output_dir=str(out.parent / "别处"))
    with pytest.raises(CadError, match="其他会话"):
        refuse_foreign(part, other.policy)
    refuse_foreign(part, other.policy, part.parent)  # 本会话自己的文件
    (released / "change_report.json").rename(released / "kept.json")
    with pytest.raises(CadError, match="设计项目标记"):
        refuse_foreign(released / part.name, other.policy)


def test_only_platform_folders_become_accessible(tmp_path, out):
    out.mkdir()
    (out / "mine.txt").write_text("x", encoding="utf-8")
    svc = service(tmp_path)
    begun = svc.change_begin("P", output_dir=str(out))
    svc.policy.check_write(Path(begun["model_dir"]) / "a")
    for path in (out / "mine.txt", out / "new.txt", out / "P" / "x", out / "发布" / "x"):
        with pytest.raises(CadError):
            svc.policy.check_write(path)
    registry = tmp_path / "ws" / "output-areas.json"
    assert json.loads(registry.read_text(encoding="utf-8"))["sessions"]
    registry.write_text("{", encoding="utf-8")
    with pytest.raises(CadError, match="登记文件"):
        service(tmp_path).policy.check_read(out / "mine.txt")


def test_packaged_program_requires_output_dir(tmp_path, out, monkeypatch):
    svc = service(tmp_path)
    assert svc.require_output_dir is False  # 源码运行保持原行为
    begun = svc.change_begin("P")
    assert Path(begun["model_dir"]) == Path(begun["workspace"]) / "work" and "output_dir" not in begun
    svc.require_output_dir = True
    with pytest.raises(CadError, match="output_dir") as caught:
        svc.change_begin("P")
    assert "问用户" in caught.value.hint
    assert svc.change_begin("P", output_dir=str(out))["ok"]
    monkeypatch.setattr("cadmcp.gateway.service.is_packaged", lambda: True)
    assert service(tmp_path).require_output_dir


def test_tool_passes_output_dir(tmp_path, out):
    from cadmcp.gateway import server

    svc = service(tmp_path)
    server.init(svc)
    begun = server.cad_change_begin("P", output_dir=str(out))
    assert begun["ok"] and begun["output_dir"] == str(out.resolve())


def test_workload_counts_output_releases(tmp_path, out):
    from cadmcp.desktop import workload

    svc = service(tmp_path)
    svc.change_begin("P", output_dir=str(out))
    build(svc)
    svc.commit("A", "首版")
    releases, bad = workload.scan(svc.policy.release_root, svc.policy.release_areas())
    assert not bad and [(r.project, r.revision) for r in releases] == [("P", "A")]


def test_export_from_an_output_release(tmp_path, out):
    svc = service(tmp_path)
    svc.change_begin("P", output_dir=str(out))
    build(svc)
    released = Path(svc.commit("A", "首版")["release"])
    begun = svc.change_begin("Q", output_dir=str(out))
    result = svc.export_release(str(next(released.glob("*.mprt"))), "json")
    assert Path(result["file"]).is_relative_to(Path(begun["export_dir"]))
