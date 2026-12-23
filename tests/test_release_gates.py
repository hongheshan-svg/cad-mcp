"""发布前的两道硬门：装配实体干涉、图纸签署。"""
import json
from pathlib import Path

import pytest

from cadmcp import platform_files
from cadmcp.design import approval
from cadmcp.desktop import review
from cadmcp.changeset import refuse_foreign
from cadmcp.errors import CadError
from cadmcp.gateway import release_gates, service
from cadmcp.gateway.service import CadService
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.policy import Policy


def block(name="Block", height=10, part_no="B-01"):
    return PartSpec.model_validate(dict(
        name=name, part_no=part_no, title="垫块", material="Q235",
        base=dict(type="extrude", thickness=height, profile=dict(shape="rect", width=40, height=30))))


def assembly():
    return AssemblySpec.model_validate(dict(
        name="Stack", part_no="S-00", title="叠块",
        components=[dict(id="a", source="part:Block"), dict(id="b", source="part:Block", place=dict(
            mode="fixed", offset=[60, 0, 0]))]))


def build(svc, project="demo", drawing=True):
    svc.change_begin(project)
    svc.build(block())
    svc.build(assembly())
    if drawing:
        svc.build(DrawingSpec(model="Block", title_block={"designer": "AI"}))


@pytest.fixture
def exact(svc, monkeypatch):
    """让模拟目标表现得像能做精确干涉检查的目标；hits 由用例决定。"""
    adapter = svc._target(None).adapter
    hits = []
    caps = adapter.capabilities()
    monkeypatch.setattr(adapter, "capabilities", lambda: {**caps, "interference.exact": "full"})
    monkeypatch.setattr(adapter, "measure_interference", lambda path: {"interferences": list(hits)})
    return hits


HIT = dict(components=["a-1", "b-1"], volume_mm3=12.5)
WHY = [dict(components=["b-1", "a-1"], reason="M8 螺纹旋合段")]


def answer(opened, **changes):
    rows = opened.review.pending
    form = review.Form(decisions={r["key"]: "接受" for r in rows}, reasons={r["key"]: "已核对" for r in rows},
                       limits_accepted=True, code=opened.code)
    for key, value in changes.items():
        setattr(form, key, value)
    return form


def sign(svc, name):
    opened = review.open_review(approval.service_root(svc), name, "drawings")
    return opened, review.sign(opened, "张工", answer(opened))


def commit_error(svc, revision="A"):
    with pytest.raises(CadError) as error:
        svc.commit(revision)
    return error.value


def test_assembly_needs_a_current_interference_check(svc, exact):
    build(svc)
    error = commit_error(svc)
    assert "Stack 没有做过实体干涉检查" in error.message and "cad_check_interference" in error.hint
    assert svc.validate()["gates"]["interference_clear"] is False
    svc.interference("Stack")
    assert svc.validate()["gates"]["interference_clear"] is True
    svc.build(block(height=12))  # 查后又改模型
    svc.build(assembly())
    assert "模型有改动" in commit_error(svc).message
    svc.interference("Stack")
    out = svc.commit("A")
    assert out["interference"] == {"Stack": "clear"}
    assert out["drawing_signoff"]["note"] == "图纸未经签署"
    manifest = json.loads((Path(out["release"]) / "change_report.json").read_text(encoding="utf-8"))
    assert manifest["drawing_signoff"]["status"] == "unsigned"
    assert manifest["unsigned_description"]["note"] == "未经签署的说明"
    assert out["unsigned_description"] == manifest["unsigned_description"] and "release_warnings" not in out
    assert manifest["interference_checks"][0]["status"] == "clear"


def test_interference_needs_reasons_and_an_engineer_signature(svc, exact):
    exact.append(HIT)
    build(svc)
    svc.interference("Stack")
    assert "1 项干涉没有处理" in commit_error(svc).message
    for bad in ([dict(components=["a-1", "x"], reason="r")], [dict(components=["a-1", "b-1"], reason=" ")]):
        with pytest.raises(CadError, match="豁免项"):
            svc.interference("Stack", exemptions=bad)
    assert svc.interference("Stack", exemptions=WHY)["release_record"]["pending"]
    assert "图纸签署门" in commit_error(svc).message  # AI 写了原因也不能自己放行
    package = svc.prepare_review()["signoff"][0]
    assert package["project"] == "release-demo" and package["required"] and not package["problems"]
    opened = review.open_review(approval.service_root(svc), "release-demo", "drawings")
    assert "M8 螺纹旋合段" in opened.text + json.dumps(opened.review.rows, ensure_ascii=False)
    assert all(Path(f).is_file() for f in package["files"]) and review.drawing_files(opened)
    for refused in (answer(opened, decisions={}), answer(opened, reasons={}), answer(opened, code="x")):
        with pytest.raises(CadError):
            review.sign(opened, "张工", refused)
    with pytest.raises(CadError):
        review.sign(opened, "AI", answer(opened))
    assert "图纸签署门" in commit_error(svc).message
    review.sign(opened, "张工", answer(opened))
    out = svc.commit("A")
    assert out["interference"] == {"Stack": "exempted"} and out["drawing_signoff"]["status"] == "signed"
    manifest = json.loads((Path(out["release"]) / "change_report.json").read_text(encoding="utf-8"))
    assert manifest["interference_checks"][0]["hits"][0]["reason"] == "M8 螺纹旋合段"
    assert manifest["drawing_signoff"]["signatures"][0]["by"] == "张工"


@pytest.mark.parametrize("change", ["drawing", "model", "native"])
def test_signature_is_void_after_any_change(svc, exact, change):
    exact.append(HIT)
    build(svc)
    svc.interference("Stack", exemptions=WHY)
    svc.prepare_review()
    sign(svc, "release-demo")
    if change == "drawing":
        svc.build(DrawingSpec(model="Block", title_block={"designer": "AI"}, notes=["锐边倒钝"]))
    elif change == "model":
        svc.build(block(height=12))
        svc.build(assembly())
        svc.interference("Stack", exemptions=WHY)
    else:  # 绕过规格直接改原生图纸
        path = svc._models()["Block_DRW"].file
        data = json.loads(path.read_text(encoding="utf-8"))
        data["plan"]["dims"] = data["plan"]["dims"][1:]
        path.write_text(json.dumps(data), encoding="utf-8")
    assert "变了" in commit_error(svc).message


def test_stamping_the_revision_keeps_the_signature(svc, exact, monkeypatch):
    exact.append(HIT)
    build(svc)
    svc.interference("Stack", exemptions=WHY)
    svc.prepare_review()
    sign(svc, "release-demo")
    session = svc._session()
    original = session.commit

    def fail_once(*args, **kwargs):
        monkeypatch.setattr(session, "commit", original)
        raise CadError("CHECKS_NOT_PASSED", "盖版本号之后的其他失败")

    monkeypatch.setattr(session, "commit", fail_once)
    with pytest.raises(CadError, match="其他失败"):
        svc.commit("A")
    assert svc._models()["Block_DRW"].spec.title_block["revision"] == "A"  # 图纸已盖版本号
    assert svc.commit("B")["drawing_signoff"]["status"] == "signed"


def test_simulated_target_records_unchecked_and_single_part_release_is_unaffected(svc):
    build(svc)
    out = svc.commit("A")
    assert out["interference"] == {"Stack": "unchecked"} and out["drawing_signoff"]["status"] == "unsigned"
    record = json.loads((Path(out["release"]) / "change_report.json").read_text(encoding="utf-8"))
    assert record["interference_checks"][0]["reason"] == "模拟目标不支持精确干涉检查"
    assert record["release_warnings"] == out["release_warnings"] == ["干涉未检查，须人工确认：Stack"]
    svc.change_begin("single")
    svc.build(block())
    svc.build(DrawingSpec(model="Block"))
    out = svc.commit("A")
    assert out["ok"] and "interference" not in out and out["drawing_signoff"]["note"] == "图纸未经签署"


def test_ai_interfaces_cannot_sign(svc, exact):
    exact.append(HIT)
    build(svc)
    svc.interference("Stack", exemptions=WHY)
    package = svc.prepare_review()["signoff"][0]
    project = approval.open_project(approval.service_root(svc), package["project"], "drawings")
    with pytest.raises(CadError, match="交互终端"):
        approval.sign(project, "drawings", "张工")
    from cadmcp.gateway import rest, server

    for module in (server, rest):
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert "approval.submit" not in source and "desktop.review" not in source and "approval.sign" not in source


def test_unchanged_drawings_keep_their_review_when_another_changes(svc, exact):
    exact.append(HIT)
    build(svc)
    svc.build(DrawingSpec(model="Stack", title_block={"designer": "AI"}))
    svc.interference("Stack", exemptions=WHY)
    svc.prepare_review()
    sign(svc, "release-demo")
    svc.build(DrawingSpec(model="Block", title_block={"designer": "AI"}, notes=["锐边倒钝"]))
    svc.prepare_review()
    opened = review.open_review(approval.service_root(svc), "release-demo", "drawings")
    assert [r["kind"] for r in opened.review.pending] == ["drawing"]
    assert "Block_DRW" in opened.review.pending[0]["text"]
    assert review.overview(approval.service_root(svc), "release-demo")["gates"]["drawings"]["status"] == "invalid"


def reopened(name, svc):
    return review.open_review(approval.service_root(svc), name, "drawings")


def test_changed_imported_part_is_confirmed_again_and_marked(svc, tmp_path):
    build(svc, drawing=False)
    outside = copied_outside(svc, tmp_path, "Block.m*")
    part = next(outside.iterdir()).name
    svc.policy.require_drawing_signature = True
    svc.change_begin("copied", sources=[str(outside)])
    svc.prepare_review()
    sign(svc, "release-copied")
    target = svc._session().work / part
    target.write_bytes(target.read_bytes() + b" ")
    svc.prepare_review()
    opened = reopened("release-copied", svc)
    assert [r["text"].startswith(approval.CHANGED) for r in opened.review.pending] == [True]
    assert not opened.review.carried and "自上次签署后有变化、须重新确认：1 条" in opened.text
    review.sign(opened, "张工", answer(opened))
    assert not reopened("release-copied", svc).review.pending
    assert svc.commit("A")["drawing_signoff"]["status"] == "signed"


def test_exemption_is_confirmed_again_when_geometry_changes_but_volume_does_not(svc, exact):
    exact.append(HIT)
    build(svc, drawing=False)
    svc.interference("Stack", exemptions=WHY)
    svc.prepare_review()
    sign(svc, "release-demo")
    svc.build(block(height=12))
    svc.build(assembly())
    svc.interference("Stack", exemptions=WHY)
    svc.prepare_review()
    opened = reopened("release-demo", svc)
    assert [r["text"].startswith(approval.CHANGED) for r in opened.review.pending] == [True]


def test_change_note_does_not_carry_into_the_next_revision(svc):
    svc.policy.require_drawing_signature = True
    build(svc)
    svc.interference("Stack")
    svc.prepare_review(change_note="旧说明")
    sign(svc, "release-demo")
    svc.commit("A")
    build(svc)  # 新一次修改，内容与上一版相同
    svc.interference("Stack")
    assert "图纸签署门" in commit_error(svc, "B").message  # 带旧说明的签署不能直接沿用
    svc.prepare_review()
    opened, _ = sign(svc, "release-demo")
    assert "旧说明" not in opened.text + json.dumps(opened.review.rows, ensure_ascii=False)
    assert "旧说明" not in svc.commit("B")["revision_entry"]["description"]


@pytest.mark.parametrize("exempted", [True, False])
def test_a_later_check_error_keeps_the_hits_until_the_model_changes(svc, exact, monkeypatch, tmp_path, exempted):
    adapter = svc._target(None).adapter
    monkeypatch.setattr(adapter, "verifies_native_edit_interference", True, raising=False)
    build(svc, drawing=False)
    outside = copied_outside(svc, tmp_path, "Block.m*", "Stack.m*")
    svc.policy.require_drawing_signature = True
    svc.change_begin("copied", sources=[str(outside)])
    path = str(svc._session().work / f"Stack{adapter.ext['assembly']}")
    monkeypatch.setattr(svc, "_measure_interference",
                        lambda *a, **k: dict(method="exact", interferences=[dict(HIT)]))
    svc.interference(file=path, exemptions=WHY if exempted else None)

    def broken(*args, **kwargs):
        raise CadError("NATIVE_ERROR", "CAD 忙")

    monkeypatch.setattr(svc, "_measure_interference", broken)
    with pytest.raises(CadError, match="CAD 忙"):
        svc.interference(file=path)
    state, = release_gates.interference_state(svc, svc._session(), adapter).values()
    assert state["hits"][0]["components"] == ["a-1", "b-1"] and state["error"] == "CAD 忙"
    svc.prepare_review()
    if exempted:
        rows = json.dumps(reopened("release-copied", svc).review.rows, ensure_ascii=False)
        assert "M8 螺纹旋合段" in rows and "CAD 忙" in rows
    else:
        assert "a-1 与 b-1" in commit_error(svc).message and "CAD 忙" in commit_error(svc).message
    part = next(svc._session().work.glob("Block.m*"))
    part.write_bytes(part.read_bytes() + b" ")
    with pytest.raises(CadError, match="CAD 忙"):
        svc.interference(file=path)
    state, = release_gates.interference_state(svc, svc._session(), adapter).values()
    assert state["status"] == "unchecked" and not state["hits"]


@pytest.mark.parametrize("name", ["a.xps", "b.bmp", "d.zip", "e.drw.1", "g.idw", "i.gif"])
def test_any_other_released_file_needs_a_signature(svc, tmp_path, name):
    outside = tmp_path / "customer"
    outside.mkdir()
    (outside / name).write_bytes(b"x")
    svc.policy.read_allow.append(outside)
    svc.policy.require_drawing_signature = True
    svc.change_begin("copied", sources=[str(outside)])
    assert "图纸签署门" in commit_error(svc).message
    assert svc.prepare_review()["signoff"][0]["files"]
    sign(svc, "release-copied")
    assert svc.commit("A")["drawing_signoff"]["status"] == "signed"


def test_spec_file_edited_after_signing_voids_the_signature(svc):
    svc.policy.require_drawing_signature = True
    build(svc)
    svc.interference("Stack")
    svc.prepare_review()
    sign(svc, "release-demo")
    (svc._session().work / "Block.spec.json").write_text("{}", encoding="utf-8")
    assert "变了" in commit_error(svc).message


@pytest.mark.parametrize("text", ["", "# 只有注释\n", "[1, 2]\n"])
def test_policy_that_is_not_a_mapping_is_refused_clearly(tmp_path, text):
    (tmp_path / "p.yaml").write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="策略文件为空或内容不是键值对"):
        Policy.load(tmp_path / "p.yaml", tmp_path / "ws")


def test_pure_part_release_stays_unsigned_even_when_signatures_are_on(svc):
    svc.policy.require_drawing_signature = True
    svc.change_begin("pure")
    svc.build(block())
    assert svc.commit("A")["drawing_signoff"]["status"] == "unsigned"


def test_imported_files_are_never_exempt_by_their_name(svc, tmp_path):
    outside = tmp_path / "customer"
    outside.mkdir()
    for name in ("Block.spec.json", "Block.result.json", "Block.oplog.json"):
        (outside / name).write_bytes(b"%PDF-1.7 foreign")
    svc.policy.read_allow.append(outside)
    svc.policy.require_drawing_signature = True
    svc.change_begin("copied", sources=[str(outside)])
    svc.build(block())  # 平台重写了同名 spec.json，外来的名字仍不豁免
    assert "图纸签署门" in commit_error(svc).message
    adapter = svc._target(None).adapter
    names = [p.name for p in release_gates._other_files(svc, svc._session(), adapter)]
    assert names == ["Block.oplog.json", "Block.result.json", "Block.spec.json"]


def test_imported_old_iteration_counts_as_imported(svc, tmp_path, monkeypatch):
    adapter = svc._target(None).adapter
    part = adapter.ext["part"]

    def version(name):
        stem, _, last = name.rpartition(".")
        return (stem, int(last)) if last.isdigit() else (name, 0)

    monkeypatch.setattr(adapter, "document_version", version)
    monkeypatch.setattr(adapter, "current_document", lambda path: max(
        path.parent.glob(f"{version(path.name)[0]}*"), key=lambda p: version(p.name)[1]))
    outside = tmp_path / "customer"
    outside.mkdir()
    (outside / f"Block{part}.1").write_bytes(b"foreign")
    svc.policy.read_allow.append(outside)
    svc.change_begin("copied", sources=[str(outside)])
    s = svc._session()
    (s.work / f"Block{part}.2").write_bytes(b"built here")
    assert f"Block{part}.1" in release_gates.imported(svc, s, adapter)


def test_same_note_from_another_change_needs_a_new_signature(svc, tmp_path):
    build(svc, drawing=False)
    outside = copied_outside(svc, tmp_path, "Block.m*")  # 两次修改导入同一文件，内容完全相同
    svc.policy.require_drawing_signature = True
    for attempt in (1, 2):
        svc.change_begin("copied", sources=[str(outside)], existing="new")
        svc.prepare_review(change_note="孔径改 12")
        if attempt == 1:
            sign(svc, "release-copied")
    assert "图纸签署门" in commit_error(svc).message
    sign(svc, "release-copied")
    assert svc.commit("A")["revision_entry"]["description"] == "孔径改 12"


@pytest.mark.parametrize("name, message", [("Block.spec.json", "变了"), ("Block_DRW.spec.json", "重复的键")])
def test_duplicate_keys_in_a_spec_file_void_the_signature(svc, name, message):
    svc.policy.require_drawing_signature = True
    build(svc)
    svc.interference("Stack")
    svc.prepare_review()
    sign(svc, "release-demo")
    path = svc._session().work / name
    key = "model" if "DRW" in name else "title"
    path.write_text(f'{{"{key}": "EVIL",' + path.read_text(encoding="utf-8").lstrip()[1:], encoding="utf-8")
    assert message in commit_error(svc).message


def test_platform_files_rewritten_in_an_unsigned_release_are_refused(svc):
    svc.change_begin("pure")
    svc.build(block())
    (svc._session().work / "Block.spec.json").write_text("{}", encoding="utf-8")
    assert "平台写出的文件被改过：Block.spec.json" in commit_error(svc).message


def test_altered_platform_files_are_listed_by_the_review_package_and_can_be_resolved(svc):
    svc.change_begin("pure")
    svc.build(block())
    s = svc._session()
    log = s.work / "Block.refresh.oplog.json"
    log.write_text("[]", encoding="utf-8")
    platform_files.record(log)
    log.write_text("EVIL", encoding="utf-8")
    (s.work / "Block.spec.json").write_text("{}", encoding="utf-8")
    error = svc.prepare_review()["signoff"][0]["error"]
    assert "Block.refresh.oplog.json" in error and "Block.spec.json" in error
    assert not log.exists() and (s.out / "altered-files" / log.name).read_text(encoding="utf-8") == "EVIL"
    svc.build(block())  # 按提示重建，规格由平台重写
    svc.prepare_review()
    release = Path(svc.commit("A")["release"])
    assert not (release / log.name).exists()


def test_delivery_mark_follows_the_part_across_iterations(svc, monkeypatch):
    adapter = svc._target(None).adapter

    def version(name):
        stem, _, last = name.rpartition(".")
        return (stem, int(last)) if last.isdigit() else (name, 0)

    monkeypatch.setattr(adapter, "document_version", version)
    assert release_gates.logical_name(adapter, "a/Block.PRT.2") == release_gates.logical_name(adapter, "a/block.prt.1")
    build(svc, drawing=False)
    s = svc._session()
    part = next(s.work.glob("Block.m*"))
    part.rename(part.with_name(part.name + ".2"))  # 交付来的是 .1，平台已生成 .2
    s.delivered = [part.name + ".1"]
    monkeypatch.setattr(adapter, "current_document", lambda path: path.with_name(part.name + ".2"))
    svc.models[s.id]["Block"].file = part.with_name(part.name + ".2")
    out = svc.commit("A")
    manifest = json.loads((Path(out["release"]) / "change_report.json").read_text(encoding="utf-8"))
    assert manifest["foreign_files"] == [part.name.casefold()]


def test_reading_a_large_assembly_after_signing_keeps_the_signature(svc, monkeypatch):
    monkeypatch.setattr(service, "LARGE_ASSEMBLY", 1)
    svc.policy.require_drawing_signature = True
    build(svc)
    svc.interference("Stack")
    svc.prepare_review()
    sign(svc, "release-demo")
    work = svc._session().work
    for full in (svc.get_model("Stack")["compacted"]["full_result_file"], svc.get_structure("Stack")["full_tree_file"]):
        assert work not in Path(full).parents
    assert svc.commit("A")["drawing_signoff"]["status"] == "signed"


def test_changed_external_reference_with_a_failing_check_is_listed_as_unchecked(svc, exact, monkeypatch, tmp_path):
    adapter = svc._target(None).adapter
    monkeypatch.setattr(adapter, "verifies_native_edit_interference", True, raising=False)
    build(svc, drawing=False)
    outside = copied_outside(svc, tmp_path, "Block.m*", "Stack.m*")
    external = tmp_path / "vendor.bin"
    external.write_text("1")
    svc.change_begin("copied", sources=[str(outside)])
    path = str(svc._session().work / f"Stack{adapter.ext['assembly']}")
    monkeypatch.setattr(svc, "_measure_interference", lambda *a, **k: dict(
        method="exact", interferences=[dict(HIT)], references=[str(external)]))
    svc.interference(file=path, exemptions=WHY)
    external.write_text("2")
    state = lambda: next(iter(release_gates.interference_state(svc, svc._session(), adapter).values()))
    assert "外部文件有变化" in state()["reason"]

    def broken(*args, **kwargs):
        raise CadError("NATIVE_ERROR", "CAD 忙")

    monkeypatch.setattr(svc, "_measure_interference", broken)
    with pytest.raises(CadError, match="CAD 忙"):
        svc.interference(file=path)
    row = state()
    assert row["status"] == "unchecked" and "vendor.bin" in row["reason"] and row["hits"][0]["reason"]
    assert "图纸签署门" in commit_error(svc).message
    svc.prepare_review()
    opened, _ = sign(svc, "release-copied")
    rows = json.dumps(opened.review.rows, ensure_ascii=False)
    assert "vendor.bin" in rows and "M8 螺纹旋合段" in rows
    assert svc.commit("A")["drawing_signoff"]["status"] == "signed"


# ---------------- 设计项目 ----------------
@pytest.fixture
def design(tmp_path, monkeypatch):
    flow = pytest.importorskip("design_flow")  # 设计主流程公共脚本
    pytest.importorskip("OCP")
    from cadmcp.gateway import server
    from cadmcp.registry import catalog, modules

    flow.write_module(tmp_path / "templates")
    modules.configure_roots([modules.ModuleRoot(tmp_path / "templates")])
    catalog.use(None)
    (tmp_path / "in").mkdir()
    (tmp_path / "policy.yaml").write_text(json.dumps({"read_allow": [str(tmp_path / "in")]}), encoding="utf-8")
    service = CadService.from_config(None, str(tmp_path / "policy.yaml"), str(tmp_path / "ws"))
    monkeypatch.setattr(server, "_svc", service)

    def call(name, arguments):
        tool = server.mcp._tool_manager.get_tool(name)
        return getattr(server, name)(**tool.fn_metadata.validate_arguments(arguments))

    out = flow.run(call, tmp_path / "in", tmp_path / "ws")
    yield flow, service, tmp_path, out
    modules.configure_roots()
    catalog.use(None)


def test_design_release_needs_all_three_gates(design):
    flow, svc, tmp, _ = design
    error = commit_error(svc)
    assert "图纸签署门" in error.message and "cad_prepare_review" in error.hint
    package = svc.prepare_review()["signoff"][0]
    assert package["project"] == "Demo" and not package["problems"], package
    assert "未签署" in commit_error(svc).message
    assert flow.approve(tmp / "ws", "Demo", "drawings") == 0
    out = svc.commit("A")
    assert out["drawing_signoff"]["status"] == "signed"
    manifest = json.loads((Path(out["release"]) / "change_report.json").read_text(encoding="utf-8"))
    assert manifest["drawing_signoff"]["signatures"][0]["by"] == "张工"
    root = approval.service_root(svc)
    assert review.overview(root, "Demo")["gates"]["drawings"]["status"] == "valid"


def test_design_drawing_signature_follows_upstream_and_missing_drawings(design):
    flow, svc, tmp, expanded = design
    svc.prepare_review()
    assert flow.approve(tmp / "ws", "Demo", "drawings") == 0
    project = approval.open_project(approval.service_root(svc), "Demo", "drawings")
    (project.path / "approval-concept.json").unlink()  # 只有旧的两道记录之一时
    assert approval.drawing_status(project)["status"] == "invalid"
    assert flow.approve(tmp / "ws", "Demo", "concept") == 0
    # 删掉一张展开出的图纸后重新出签审包：拒签
    drawing = next(m for m in svc._models().values() if m.kind == "drawing")
    drawing.file.unlink()
    del svc._models()[drawing.name]
    package = svc.prepare_review()["signoff"][0]
    assert any("还没建" in p for p in package["problems"])
    assert flow.approve(tmp / "ws", "Demo", "drawings") == 1


def test_review_page_lists_drawing_gate_opens_files_and_signs(design, monkeypatch):
    pytest.importorskip("PySide6")
    import os
    import time

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QDesktopServices
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from cadmcp.desktop.ui import ReviewPage

    app = QApplication.instance() or QApplication([])
    flow, svc, tmp, _ = design
    svc.prepare_review()
    opened_urls = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened_urls.append(url.toLocalFile()) or True)

    def pump(page):
        deadline = time.time() + 120
        while page.work.active and time.time() < deadline:
            app.processEvents()
            time.sleep(0.01)
        app.processEvents()

    page = ReviewPage(lambda: approval.service_root(svc), ask_code=lambda code: code)
    page.resize(760, 680)
    page.show()
    page.refresh()
    pump(page)
    assert page.table.columnCount() == 4 and "可审查签署" in page.table.item(0, 3).text()
    page.select("Demo", "drawings")
    QTest.mouseClick(page.b_open, Qt.MouseButton.LeftButton)
    pump(page)
    assert page.b_files.isEnabled()
    QTest.mouseClick(page.b_files, Qt.MouseButton.LeftButton)
    assert opened_urls and all(Path(f).is_file() for f in opened_urls)
    if shot := os.environ.get("CADMCP_SHOT"):
        page.grab().save(shot)
    assert not page.b_sign.isEnabled()
    for _, choice, reason in page.items:
        choice.setCurrentText("接受")
        reason.setText("已打开图纸核对")
    if page.limits:
        page.limits.setChecked(True)
    page.name.setText("张工")
    app.processEvents()
    assert page.b_sign.isEnabled()
    QTest.mouseClick(page.b_sign, Qt.MouseButton.LeftButton)
    pump(page)
    assert "已签署" in page.status.text(), page.status.text()
    assert review.overview(approval.service_root(svc), "Demo")["gates"]["drawings"]["status"] == "valid"


# ---------------- 审计补漏 ----------------
@pytest.mark.parametrize("how", ["policy", "real_target"])
def test_releasing_drawings_needs_a_signature_without_any_design_mark(svc, monkeypatch, how):
    """去掉设计标记、改名改图号后是普通发布：真实 CAD 目标（或策略打开开关）照样要人签。"""
    if how == "policy":
        svc.policy.require_drawing_signature = True
    else:
        monkeypatch.setattr(svc._target(None).adapter, "simulated", False)
    build(svc)
    svc.interference("Stack")
    assert "release-demo 还没有签审包" in commit_error(svc).message
    package = svc.prepare_review()["signoff"][0]
    assert package["required"] and package["project"] == "release-demo"
    if how == "policy":  # 冒充真实目标时没有 PDF，签署走查看入口的用例只在模拟目标上跑
        sign(svc, "release-demo")
        assert svc.commit("A")["drawing_signoff"]["status"] == "signed"


@pytest.mark.parametrize("signed", [True, False])
def test_caller_text_never_reaches_the_approval_column(svc, signed):
    svc.policy.require_drawing_signature = signed
    build(svc, drawing=False)
    svc.build(DrawingSpec(model="Block"))
    svc.interference("Stack")
    if signed:
        svc.prepare_review()
        sign(svc, "release-demo")
    out = svc.commit("A", description="代理写的说明", by="代理署名")
    manifest = json.loads((Path(out["release"]) / "change_report.json").read_text(encoding="utf-8"))
    row = manifest["revision_history"][-1]
    assert row["by"] == ("张工" if signed else "") and row["description"] == "首次发布"
    assert manifest["unsigned_description"] == dict(text="代理写的说明", by="代理署名", note="未经签署的说明")
    drawings = svc._target(None).adapter.native_documents(Path(out["release"]), ("drawing",))
    plans = [json.loads(p.read_text(encoding="utf-8"))["plan"] for p in drawings]
    assert plans
    printed = json.dumps([p.get("revisions") for p in plans], ensure_ascii=False)
    assert "代理" not in printed and (("代理署名" in json.dumps(plans, ensure_ascii=False)) is not signed)


def test_cad_lock_files_do_not_void_records_but_unreadable_files_do(svc, exact, monkeypatch):
    build(svc)
    svc.interference("Stack")
    work, ext = svc._session().work, svc._target(None).adapter.ext["part"]
    (work / f"~$Block{ext}").write_bytes(b"owner")
    assert svc.validate()["gates"]["interference_clear"] is True
    (work / f"~$Orphan{ext}").write_bytes(b"x")  # 旁边没有原文件，照算
    assert svc.validate()["gates"]["interference_clear"] is False
    (work / f"~$Orphan{ext}").unlink()
    real = Path.read_bytes
    monkeypatch.setattr(svc._target(None).adapter, "signature_bytes", None)
    monkeypatch.setattr(Path, "read_bytes", lambda p: (_ for _ in ()).throw(PermissionError("占用"))
                        if p.name == f"Block{ext}" else real(p))
    assert "无法读取" in commit_error(svc).message


def test_placeholder_clearance_needs_an_engineer(svc, exact, monkeypatch):
    monkeypatch.setattr(svc._target(None).adapter, "measure_interference",
                        lambda path: {"interferences": [], "placeholder_instances": ["Motor-1"]})
    build(svc)
    svc.interference("Stack")
    assert "图纸签署门" in commit_error(svc).message
    svc.prepare_review()
    opened, _ = sign(svc, "release-demo")
    assert "Motor-1" in opened.text + json.dumps(opened.review.rows, ensure_ascii=False)
    assert svc.commit("A")["interference"] == {"Stack": "placeholders"}


def test_interference_gate_is_only_disabled_by_its_own_switch(tmp_path, svc, exact):
    def load(text):
        (tmp_path / "p.yaml").write_text(text, encoding="utf-8")
        return Policy.load(tmp_path / "p.yaml", tmp_path / "ws")

    added = load("commit_requires: [regen_ok]\n")
    assert added.commit_requires == ["regen_ok", "interference_clear"] and "已自动加上" in added.notices[0]
    off = load("commit_requires: [regen_ok, interference_clear]\ndisable_interference_gate: true\n")
    assert off.commit_requires == ["regen_ok"] and off.notices
    with pytest.raises(ValueError):
        load("require_drawing_signature: 'no'\n")
    exact.append(HIT)
    svc.policy.commit_requires.remove("interference_clear")
    svc.policy.notices.append("策略提示")
    build(svc)
    warnings = svc.commit("A")["release_warnings"]
    assert "未通过检查仍然发布" in warnings[0] and "策略提示" in warnings


# ---------------- 导入洗白、发布清单、更改说明 ----------------
def test_workspace_and_release_files_cannot_be_imported_as_existing(svc, tmp_path):
    build(svc)
    first = svc._session()
    part = next(first.work.glob("Block.m*"))
    release = Path(svc.commit("A")["release"])
    spec = next(release.glob("*.spec.json"))  # 按带设计项目标记的版本处理
    spec.chmod(0o644)
    spec.write_text(spec.read_text(encoding="utf-8") + " CADMCP_DESIGN", encoding="utf-8")
    link = tmp_path / "shortcut"
    link.symlink_to(first.work, target_is_directory=True)
    variants = [part, first.work, first.work / ".." / "work" / part.name, link / part.name]
    if (upper := Path(str(part).replace("/work/", "/WORK/"))).is_file():  # 不区分大小写的文件系统
        variants.append(upper)
    svc.policy.read_allow.append(tmp_path)
    for source in variants:
        with pytest.raises(CadError, match="不能把工作区"):
            svc.change_begin("laundered", sources=[str(source)])


    svc.change_begin("reopen", sources=[str(release / part.name)])  # 带标记的发布版可以打开看
    with pytest.raises(CadError, match="只能查看，不能再发布"):
        svc.commit("A")


def copied_outside(svc, tmp_path, *patterns):
    """会话产物先复制到工作区外再导入：来源已无从查起。"""
    work = svc._session().work
    outside = tmp_path / "customer"
    outside.mkdir()
    for pattern in patterns:
        for path in work.glob(pattern):
            (outside / path.name).write_bytes(path.read_bytes())
    svc.policy.read_allow.append(outside)
    return outside


@pytest.mark.parametrize("files", [("Block.svg",), ("Block.pdf",), ("Block.dxf",)])
def test_sheet_files_without_native_drawings_still_need_a_signature(svc, tmp_path, files):
    build(svc)
    part = next(svc._session().work.glob("Block.m*"))
    outside = copied_outside(svc, tmp_path, part.name)
    (outside / files[0]).write_bytes(b"%PDF-1.4 sheet")
    svc.policy.require_drawing_signature = True
    svc.change_begin("copied", sources=[str(outside)])
    assert "图纸签署门" in commit_error(svc).message
    package = svc.prepare_review()["signoff"][0]
    assert package["required"] and len(package["files"]) == 1
    sign(svc, "release-copied")
    out = svc.commit("A")
    assert out["drawing_signoff"]["status"] == "signed" and (Path(out["release"]) / files[0]).is_file()


def test_imported_assembly_is_gated_and_unchecked_needs_a_signature(svc, tmp_path):
    build(svc, drawing=False)
    outside = copied_outside(svc, tmp_path, "Block.m*", "Stack.m*")
    svc.policy.require_drawing_signature = True
    svc.change_begin("copied", sources=[str(outside)])
    assert "图纸签署门" in commit_error(svc).message
    svc.prepare_review()
    sign(svc, "release-copied")
    out = svc.commit("A")
    assert list(out["interference"].values()) == ["unchecked"] and "干涉未检查" in out["release_warnings"][0]


def test_imported_assembly_needs_an_exact_check(svc, exact, monkeypatch, tmp_path):
    monkeypatch.setattr(svc._target(None).adapter, "verifies_native_edit_interference", True, raising=False)
    build(svc, drawing=False)
    outside = copied_outside(svc, tmp_path, "Block.m*", "Stack.m*")
    svc.change_begin("copied", sources=[str(outside)])
    assert "没有做过实体干涉检查" in commit_error(svc).message


@pytest.mark.parametrize("when", ["after_sign", "during_commit"])
def test_only_signed_files_are_published(svc, monkeypatch, when):
    svc.policy.require_drawing_signature = True
    build(svc)
    svc.interference("Stack")
    svc.prepare_review()
    sign(svc, "release-demo")
    extra = svc._session().work / "note.txt"
    if when == "after_sign":
        extra.write_text("x")
        assert "变了" in commit_error(svc).message
    else:
        signoff = release_gates.signoff
        monkeypatch.setattr(release_gates, "signoff", lambda *a: (signoff(*a), extra.write_text("x"))[0])
        assert "note.txt" in commit_error(svc).message
    assert not (svc.policy.release_root / "demo" / "A").exists()


@pytest.mark.parametrize("name", ["~$Block", "~Block", ".Block", "Block.tmp"])
def test_temporary_names_are_refused(svc, tmp_path, name):
    with pytest.raises(ValueError, match="临时文件"):
        block(name=name)
    with pytest.raises(ValueError, match="临时文件"):
        DrawingSpec(model="Block", name=name)
    source = tmp_path / name
    source.write_bytes(b"x")
    svc.policy.read_allow.append(tmp_path)
    with pytest.raises(CadError, match="临时或占用文件"):
        svc.change_begin("imported", sources=[str(source)])


def test_directory_import_skips_lock_and_hidden_files(svc, tmp_path):
    source = tmp_path / "customer"
    source.mkdir()
    for name in ("a.txt", "~$a.txt", ".DS_Store"):
        (source / name).write_bytes(b"x")
    svc.policy.read_allow.append(source)
    assert svc.change_begin("imported", sources=[str(source)])["copied_sources"] == ["a.txt"]


@pytest.mark.parametrize("signed", [True, False])
def test_change_note_is_printed_only_after_it_is_signed(svc, signed):
    svc.policy.require_drawing_signature = signed
    build(svc)
    svc.interference("Stack")
    svc.prepare_review(change_note="旧说明")
    if signed:
        sign(svc, "release-demo")
        svc.prepare_review(change_note="孔距改为 25")  # 改说明即作废
        assert "图纸签署门" in commit_error(svc).message
        svc.prepare_review()  # 不传沿用
        opened, _ = sign(svc, "release-demo")
        assert "孔距改为 25" in json.dumps(opened.review.rows, ensure_ascii=False)
    row = svc.commit("A")["revision_entry"]
    assert row["description"] == ("孔距改为 25" if signed else "首次发布")


def test_tiny_overlaps_are_counted_in_the_record(svc, exact):
    exact.extend([dict(components=["a-1", "b-1"], volume_mm3=v) for v in (0.0009, 0.001)])
    build(svc, drawing=False)
    assert svc.interference("Stack")["release_record"]["ignored"] == dict(count=2, max_volume_mm3=0.001)
    assert svc.commit("A")["interference"] == {"Stack": "clear"}
    manifest = json.loads(next(svc.policy.release_root.rglob("change_report.json")).read_text(encoding="utf-8"))
    assert manifest["interference_checks"][0]["ignored"]["count"] == 2


# ---------------- 导入原生件、外部引用 ----------------
def test_imported_native_parts_need_a_signature(svc, tmp_path):
    build(svc, drawing=False)
    part = next(svc._session().work.glob("Block.m*")).name
    outside = copied_outside(svc, tmp_path, part)
    svc.policy.require_drawing_signature = True
    svc.change_begin("copied", sources=[str(outside)])
    assert "图纸签署门" in commit_error(svc).message
    package = svc.prepare_review()["signoff"][0]
    assert package["required"]
    opened, _ = sign(svc, "release-copied")
    assert part in json.dumps(opened.review.rows, ensure_ascii=False)
    assert svc.commit("A")["drawing_signoff"]["status"] == "signed"


def test_imported_assembly_whose_check_errors_is_unchecked_and_needs_a_signature(svc, exact, monkeypatch, tmp_path):
    adapter = svc._target(None).adapter
    monkeypatch.setattr(adapter, "verifies_native_edit_interference", True, raising=False)
    build(svc, drawing=False)
    outside = copied_outside(svc, tmp_path, "Block.m*", "Stack.m*")
    svc.policy.require_drawing_signature = True
    svc.change_begin("copied", sources=[str(outside)])

    def broken(*args, **kwargs):
        raise CadError("NATIVE_ERROR", "装配引用无法解析")

    monkeypatch.setattr(svc, "_measure_interference", broken)
    with pytest.raises(CadError, match="装配引用无法解析"):
        svc.interference(file=str(svc._session().work / f"Stack{adapter.ext['assembly']}"))
    assert "图纸签署门" in commit_error(svc).message
    svc.prepare_review()
    opened, _ = sign(svc, "release-copied")
    assert "装配引用无法解析" in json.dumps(opened.review.rows, ensure_ascii=False) + opened.text
    out = svc.commit("A")
    assert list(out["interference"].values()) == ["unchecked"]
    assert "装配引用无法解析" in json.dumps(out, ensure_ascii=False, default=str)


@pytest.mark.parametrize("where", ["workspace", "design_release", "plain_release"])
def test_reference_map_and_foreign_references_follow_the_import_rule(svc, tmp_path, where):
    build(svc)
    work = svc._session().work
    release = Path(svc.commit("A")["release"])
    if where == "design_release":
        spec = next(release.glob("*.spec.json"))
        spec.chmod(0o644)
        spec.write_text(spec.read_text(encoding="utf-8") + " CADMCP_DESIGN", encoding="utf-8")
    target = next((work if where == "workspace" else release).glob("Block.m*"))
    if where == "plain_release":
        return refuse_foreign(target, svc.policy)
    with pytest.raises(CadError, match="引用了"):
        refuse_foreign(target, svc.policy)


def test_file_components_cannot_leave_the_session(svc, tmp_path):
    build(svc, drawing=False)
    other = next(svc._session().work.glob("Block.m*"))
    svc.change_begin("next")
    link = svc._session().work / other.name
    link.symlink_to(other)
    for source in (str(other), "../../" + other.name, other.name):
        with pytest.raises(CadError, match="relative to the change workspace|not in this change session"):
            svc.build(AssemblySpec(name="Borrow", part_no="S-9", title="借件",
                                   components=[{"id": "a", "source": "file:" + source}]))


def test_replacement_ignores_caller_supplied_platform_fields(svc):
    from cadmcp.edit import ReplaceComponent

    edit = ReplaceComponent(instance="missing", source="lib:x", file="/elsewhere/part.sldprt", code="c", mass_kg=1)
    resolved, _ = svc._resolve_replacement(None, edit, {"components": []})
    assert (resolved.file, resolved.code, resolved.mass_kg) == (None, None, None)
