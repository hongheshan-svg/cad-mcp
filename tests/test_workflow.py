import copy
import csv
import hashlib
import json
import os
import shutil
from pathlib import Path

import pytest

from cadmcp.errors import CadError
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec, ViewSpec
from cylinder_station import ASSEMBLY, BASE_PLATE, MOUNT_PLATE


def build_station(svc, *, drawings=True):
    svc.change_begin("CS01")
    a = svc.build(PartSpec.model_validate(BASE_PLATE))
    b = svc.build(PartSpec.model_validate(MOUNT_PLATE))
    asm = svc.build(AssemblySpec.model_validate(ASSEMBLY))
    if drawings:
        for m in (BASE_PLATE["name"], MOUNT_PLATE["name"], ASSEMBLY["name"]):
            svc.build(DrawingSpec.model_validate({"model": m, "title_block": {"designer": "AI"}}))
    return a, b, asm


def test_review_identifies_undrawn_fabricated_part_and_clears_it_after_drawing(svc):
    svc.change_begin("DrawingCoverage")
    part = svc.build(PartSpec.model_validate(BASE_PLATE))
    for category in ("purchased", "standard"):
        svc.build(PartSpec.model_validate({**MOUNT_PLATE, "name": category, "part_no": category, "category": category}))

    missing = [{"name": part["name"], "part_no": BASE_PLATE["part_no"], "file": part["file"]}]
    validation = svc.validate()
    assert not validation["gates"]["every_part_has_drawing"] and validation["missing_part_drawings"] == missing
    review = svc.prepare_review()
    assert review["missing_part_drawings"] == missing
    report = json.loads(Path(review["evidence"]).read_text(encoding="utf-8"))
    assert report["missing_part_drawings"] == missing
    html = Path(review["report"]).read_text(encoding="utf-8")
    priorities = report["design_review"]
    assert review["design_review"] == priorities
    assert [row["title"] for row in priorities] == ["安全第一", "成本第二", "易于制造", "易于安装"]
    assert html.index("安全第一") < html.index("成本第二") < html.index("易于制造") < html.index("易于安装")
    assert "安全评审和生产放行需另行确认" in html
    assert any(part["name"] in fact for fact in priorities[2]["evidence"])
    assert "缺少工程图的零件" in html and BASE_PLATE["part_no"] in html

    svc.build(DrawingSpec(model=part["name"]))
    assert svc.validate()["gates"]["every_part_has_drawing"]
    review = svc.prepare_review()
    assert review["missing_part_drawings"] == []
    assert "缺少工程图的零件" not in Path(review["report"]).read_text(encoding="utf-8")
    assert not any("缺零件图" in fact for fact in review["design_review"][2]["evidence"])


def test_design_review_distinguishes_exact_partial_and_missing_measurements():
    from cadmcp.design_review import design_review

    report = {"assemblies": [
        {"name": "Checked", "interference": {"status": "verified", "method": "exact", "count": 0}},
        {"name": "Hit", "interference": {"status": "verified", "method": "exact", "count": 2}},
        {"name": "Unresolved", "interference": {"status": "incomplete", "method": "exact", "count": 0},
         "boms": [{"source": "specification", "status": "incomplete", "lines": 4}]},
    ], "pending_calculations": ["夹紧力"], "missing_assembly_drawings": [{"name": "Station"}]}
    safety, cost, _, installation = design_review(report)
    assert "当前姿态检出 0 处" in safety["evidence"][0]
    assert "2 处静态干涉" in safety["evidence"][1]
    assert "缺少完整" in safety["evidence"][2] and "夹紧力" in safety["evidence"][3]
    assert "规格明细 4 行，待核对" in cost["evidence"][0]
    assert "Station" in installation["evidence"][0]


def test_only_confirmed_printed_thickness_ranges_are_flagged_for_review():
    from cadmcp.design_review import design_review

    notes = [{"status": "verified", "text": "4. 厚度：7-8mm\n外形 360-370mm", "page": 2},
             {"status": "unmeasured", "text": "板厚 3~4 mm", "page": 3}]
    row = {"name": "Cover", "native": {"status": "verified"},
           "pdf": {"status": "verified", "technical_note_print_checks": notes}}
    facts = design_review({"drawings": [row]})[2]["evidence"]
    assert len(facts) == 2 and "Cover 第 2 页厚度范围 7–8 mm" in facts[1]


def test_batch_preflight_finds_note_crossing_and_keeps_other_layouts(svc):
    svc.change_begin("PanelLayout")
    for name in ("Cover", "Companion"):
        svc.build(PartSpec(name=name, part_no=name, title="封板", material="AL6061",
                           base={"type": "extrude", "profile": {"shape": "rect", "width": 760, "height": 260},
                                 "thickness": 8}))
    cover = DrawingSpec(model="Cover", sheet="A4", orientation="landscape", projection="first_angle",
                        scale=.2, views=[ViewSpec(type="front"), ViewSpec(type="bottom")],
                        notes=["各棱边去尖角并清净切屑残留，触摸无划手感。图中未标的倒角按 C0.3、圆角按 R0.3 执行。",
                               "成品板厚允许 7.6–8.4 mm", "各孔口两端做去锐处理。", "凹槽内角须让位，使配合件能装到底。", "外轮廓只许偏小。"])
    session = svc._session()
    original = {p.name: p.read_bytes() for p in session.work.iterdir() if p.is_file()}
    count = len(session.checkpoints)
    preview = svc.build_missing_drawings(overrides=[cover], dry_run=True)
    assert preview["check_level"] == "specification"
    checks = preview["layout_checks"]
    assert checks["Companion"]["ok"]
    assert any(f["rule"] == "D027" and f["view"] == "front" for f in checks["Cover"]["rules"]["findings"])
    fixed = cover.model_copy(update={"notes": ["各棱边去尖角并清净切屑残留，触摸无划手感。", "图中未标的倒角按 C0.3、圆角按 R0.3 执行。",
                                              *cover.notes[1:]]})
    bad = DrawingSpec(model="Companion", centered_slot_grid="Absent")
    retry = svc.build_missing_part_drawings(overrides=[fixed, bad], dry_run=True)["layout_checks"]
    assert retry["Companion"]["error"]["code"] in {"SPEC_INVALID", "CAPABILITY_UNSUPPORTED"}
    assert not any(f["rule"] == "D027" for f in retry["Cover"]["rules"]["findings"])
    assert set(svc._models()) == {"Cover", "Companion"} and len(session.checkpoints) == count
    assert {p.name: p.read_bytes() for p in session.work.iterdir() if p.is_file()} == original
    assert svc.build(fixed)["views"] == retry["Cover"]["views"]


def test_existing_failed_drawing_requires_repair_without_being_overwritten(svc):
    base, mount, assembly = build_station(svc, drawings=False)
    path = Path(svc.build(DrawingSpec(model=base["name"], name="PlatePrint"))["file"])
    old = path.read_bytes()
    drawing = svc._get("PlatePrint")
    drawing.findings.extend([dict(rule="D024", severity="error")] * 2)
    expected = [dict(model=base["name"], name="PlatePrint", rules=["D024"],
                     regen=drawing.regen["status"], needs_rebuild=False, file_present=True)]
    preview = svc.build_missing_drawings([assembly["name"]], dry_run=True)
    assert preview["invalid_registered_drawings"] == expected
    assert preview["external_drawing_checks"] == []
    assert not svc.build_missing_part_drawings([mount["name"]], dry_run=True)["invalid_registered_drawings"]
    result = svc.build_missing_part_drawings([assembly["name"]])
    assert not result["missing_part_drawings"] and result["invalid_registered_drawings"] == expected
    assert set(result["created"]) == {mount["name"]} and path.read_bytes() == old
    drawing.findings.clear()
    drawing.needs_rebuild = True
    stale, = svc.build_missing_drawings([base["name"]], dry_run=True)["invalid_registered_drawings"]
    assert stale["needs_rebuild"] and not stale["rules"]


def test_complete_missing_drawings_in_nested_assembly_with_project_override(svc):
    base, mount, assembly = build_station(svc, drawings=False)
    supplied = Path(svc.build(DrawingSpec(model=base["name"], name="ApprovedBase"))["file"])
    unrelated = svc.build(PartSpec.model_validate({**BASE_PLATE, "name": "Unrelated", "part_no": "UNRELATED"}))
    svc.build(PartSpec.model_validate({**MOUNT_PLATE, "name": "PurchasedMount", "part_no": "PURCHASED", "category": "purchased"}))
    svc.build(AssemblySpec(name="Machine", part_no="MACHINE", title="Machine",
                           components=[{"id": "station", "source": f"asm:{assembly['name']}"},
                                       {"id": "purchased", "source": "part:PurchasedMount"}]))
    supplied_bytes = supplied.read_bytes()
    override = DrawingSpec(model=mount["name"], name="MountLegend", sheet="A3", projection="third_angle")
    checkpoints = len(svc._session().checkpoints)

    preview = svc.build_missing_part_drawings(["Machine"], [override], dry_run=True)
    assert preview["planned"] == [{"model": mount["name"], "name": "MountLegend", "spec": override.model_dump(exclude_unset=True)}]
    assert preview["created"] == {} and len(svc._session().checkpoints) == checkpoints
    assert not (supplied.parent / "MountLegend.mdrw").exists()
    result = svc.build_missing_part_drawings(["Machine"], [override])
    created = result["created"][mount["name"]]
    assert result["missing_part_drawings"] == [] and created["name"] == "MountLegend" and created["sheet"] == "A3"
    assert svc._get(created["name"]).resolved.projection == "third_angle"
    assert supplied.read_bytes() == supplied_bytes
    retry = svc.build_missing_part_drawings(["Machine"], [override])
    assert retry["planned"] == [] and retry["created"] == {} and len(svc._session().checkpoints) == checkpoints + 1
    assert [row["name"] for row in svc.prepare_review()["missing_part_drawings"]] == [unrelated["name"]]


def test_combined_batch_fills_top_assembly_and_parts_then_optional_subassembly(svc):
    base, mount, station = build_station(svc, drawings=False)
    existing = Path(svc.build(DrawingSpec(model=base["name"], name="ReleasedBase"))["file"])
    before = existing.read_bytes()
    machine = svc.build(AssemblySpec(name="Machine", part_no="MACHINE", title="Machine",
                                     components=[{"id": "station", "source": f"asm:{station['name']}"}]))
    top = machine["name"]
    override = DrawingSpec(model=top, name="MachinePrint", sheet="A3", projection="third_angle")

    preview = svc.build_missing_drawings(dry_run=True)
    assert [row["model"] for row in preview["planned"]] == [mount["name"], top]
    assert preview["layout_checks"][top]["ok"] and preview["layout_checks"][top]["views"]
    assert [row["name"] for row in preview["missing_assembly_drawings"]] == [top]
    assert preview["created"] == {} and existing.read_bytes() == before
    result = svc.build_missing_drawings([top], [override])
    assert list(result["created"]) == [mount["name"], top]
    assert result["created"][top]["name"] == "MachinePrint"
    assert svc._get("MachinePrint").resolved.projection == "third_angle"
    assert result["missing_part_drawings"] == result["missing_assembly_drawings"] == []
    assert existing.read_bytes() == before
    assert svc.build_missing_drawings([top], [override])["created"] == {}

    expanded = svc.build_missing_drawings([top], include_subassemblies=True)
    assert list(expanded["created"]) == [station["name"]]
    assert expanded["missing_assembly_drawings"] == []
    assert svc.prepare_review()["missing_assembly_drawings"] == []


def test_combined_batch_recognizes_imported_assembly_drawing_and_reserves_bom_previews(svc, tmp_path):
    adapter = svc._target().adapter
    source = tmp_path / "ReleasedMachine.mdrw"
    adapter._write(source, "drawing", {"native": {"references": [f"{ASSEMBLY['name']}.masm"]}})
    svc.policy.read_allow.append(tmp_path.resolve())
    svc.change_begin("ImportedAssembly", sources=[str(source)])
    for part in (BASE_PLATE, MOUNT_PLATE):
        svc.build(PartSpec.model_validate(part))
    station = svc.build(AssemblySpec.model_validate(ASSEMBLY))
    second = svc.build(AssemblySpec.model_validate({**ASSEMBLY, "name": "SecondStation", "part_no": "SECOND"}))

    preview = svc.build_missing_drawings([station["name"]], dry_run=True)
    assert preview["missing_assembly_drawings"] == []
    assert {row["model"] for row in preview["planned"]} == {BASE_PLATE["name"], MOUNT_PLATE["name"]}
    work = Path(second["file"]).parent
    occupied = work / "SecondPrint_2.svg"
    occupied.write_bytes(b"existing printed continuation")
    overrides = [DrawingSpec(model=second["name"], name="SecondPrint")]
    result = svc.build_missing_drawings([second["name"]], overrides)
    assert [row["name"] for row in result["missing_assembly_drawings"]] == [second["name"]]
    skipped, = result["skipped"]
    assert skipped["reason"] == "drawing_name_in_use" and skipped["existing_file"] == str(occupied)
    assert occupied.read_bytes() == b"existing printed continuation"
    assert (work / source.name).read_bytes() == source.read_bytes()


def test_combined_batch_rolls_back_part_drawings_if_assembly_drawing_fails(svc, monkeypatch):
    base, mount, station = build_station(svc, drawings=False)
    work = Path(base["file"]).parent
    before = {path.name: path.read_bytes() for path in work.iterdir()}
    adapter = svc._target().adapter
    build_drawing = adapter.build_drawing
    attempted = []

    def fail_assembly(plan, *args):
        result = build_drawing(plan, *args)
        attempted.append(plan.model)
        if plan.model == station["name"]:
            result.regen = {"status": "errors", "errors": ["forced assembly drawing failure"], "warnings": []}
        return result

    with monkeypatch.context() as patch:
        patch.setattr(adapter, "build_drawing", fail_assembly)
        with pytest.raises(CadError, match="native regeneration failed"):
            svc.build_missing_drawings()
    assert attempted == [base["name"], mount["name"], station["name"]]
    assert {path.name: path.read_bytes() for path in work.iterdir()} == before

    model = svc._get(mount["name"])
    model.needs_rebuild = True
    blocked = svc.build_missing_drawings(dry_run=True)
    assembly_skipped = next(row for row in blocked["skipped"] if row["name"] == station["name"])
    assert assembly_skipped["blocking_models"] == [mount["name"]]
    assert [row["model"] for row in blocked["planned"]] == [base["name"]]
    model.needs_rebuild = False
    assert list(svc.build_missing_drawings()["created"]) == attempted


def test_complete_missing_drawings_preserves_imported_drawing_and_occupied_output(svc, tmp_path):
    source = tmp_path / "ReleasedBase.mdrw"
    svc._target().adapter._write(source, "drawing", {"native": {"references": [f"{BASE_PLATE['name']}.mprt"]}})
    svc.policy.read_allow.append(tmp_path.resolve())
    svc.change_begin("Imports", sources=[str(source)])
    base = svc.build(PartSpec.model_validate(BASE_PLATE))
    mount = svc.build(PartSpec.model_validate(MOUNT_PLATE))
    work = Path(mount["file"]).parent
    occupied = work / "CONFIRMED.PDF"
    occupied.write_bytes(b"previous drawing print")
    before = {path.name: path.read_bytes() for path in work.iterdir()}
    override = DrawingSpec(model=mount["name"], name="Confirmed")

    result = svc.build_missing_part_drawings(overrides=[override])
    assert result["created"] == {}
    assert [row["name"] for row in result["missing_part_drawings"]] == [mount["name"]]
    assert [(row["name"], row["reason"], row["existing_file"]) for row in result["skipped"]] == [
        (mount["name"], "drawing_name_in_use", str(occupied))]
    assert {path.name: path.read_bytes() for path in work.iterdir()} == before
    assert svc.build_missing_part_drawings([base["name"]])["planned"] == []
    with pytest.raises(CadError, match="invalid drawing filename"):
        svc.build_missing_part_drawings(overrides=[DrawingSpec(model=mount["name"], name="../escaped")])


def test_check_drawing_coverage_does_not_count_an_imported_shared_extension_assembly(svc, tmp_path):
    adapter = svc._target().adapter
    adapter.ext["drawing"] = adapter.ext["assembly"]
    source = tmp_path / "ExistingAssembly.masm"
    adapter._write(source, "assembly", {"native": {"references": [f"{BASE_PLATE['name']}.mprt"]}})
    svc.policy.read_allow.append(tmp_path.resolve())
    svc.change_begin("AssemblyImport", sources=[str(source)])
    part = svc.build(PartSpec.model_validate(BASE_PLATE))

    preview = svc.build_missing_part_drawings(dry_run=True)
    assert [row["name"] for row in preview["missing_part_drawings"]] == [part["name"]]
    assert [row["model"] for row in preview["planned"]] == [part["name"]]


def test_complete_missing_drawings_rolls_back_all_batch_outputs_on_failure(svc, monkeypatch):
    base, mount, assembly = build_station(svc, drawings=False)
    svc.build(DrawingSpec(model=assembly["name"]))
    work = Path(base["file"]).parent
    before = {path.name: path.read_bytes() for path in work.iterdir()}
    adapter = svc._target(svc._session().target_id).adapter
    build_drawing = adapter.build_drawing
    attempted = []

    def fail_second(plan, *args):
        result = build_drawing(plan, *args)
        attempted.append(plan.model)
        if plan.model == mount["name"]:
            result.regen = {"status": "errors", "errors": ["forced save failure"], "warnings": []}
        return result

    with monkeypatch.context() as patch:
        patch.setattr(adapter, "build_drawing", fail_second)
        with pytest.raises(CadError, match="native regeneration failed"):
            svc.build_missing_part_drawings()

    assert attempted == [base["name"], mount["name"]]
    assert {path.name: path.read_bytes() for path in work.iterdir()} == before
    assert [row["name"] for row in svc.validate()["missing_part_drawings"]] == attempted
    assert set(svc.build_missing_part_drawings()["created"]) == set(attempted)
    assert svc.validate()["gates"]["every_part_has_drawing"]


def test_end_to_end(svc):
    a, b, asm = build_station(svc)
    assert a["rules"]["passed"], a["rules"]
    assert b["rules"]["passed"], b["rules"]
    # 装配位姿：安装板底面 = 底板厚 15 + 立柱 250
    inst = {i.id: i for i in svc._models()[ASSEMBLY["name"]].resolved.instances}
    assert inst["mount"].world_bbox.zmin == pytest.approx(265)
    assert inst["cyl"].world_bbox.zmin == pytest.approx(277)
    bom = {r["title"]: r["qty"] for r in asm["bom"]}
    assert bom["铝型材 40×40"] == 2 and bom["内六角圆柱头螺钉 M6×20"] == 2
    status = svc.change_status()
    assert status["gates"]["every_part_has_drawing"]
    drw = svc.get_model(f"{BASE_PLATE['name']}_DRW")
    texts = [d["text"] for d in drw["dimensions"]]
    assert "4×Φ9 通 ⌴Φ15↧9" in texts and "2×M8-6H 通" in texts
    assert os.path.exists(drw["extra"]["preview_svg"] if "extra" in drw else svc._models()[f"{BASE_PLATE['name']}_DRW"].extra["preview_svg"])

    # 关联更新：改底板孔距 → 装配、底板图纸、装配图纸都重建
    r = svc.set_parameters(BASE_PLATE["name"], {"pitch": 180})
    assert set(r["rebuilt_dependents"]) >= {ASSEMBLY["name"], f"{BASE_PLATE['name']}_DRW", f"{ASSEMBLY['name']}_DRW"}

    files = svc.export_bom(ASSEMBLY["name"], fmt="csv")["files"]
    rows = list(csv.reader(open(files[1], encoding="utf-8-sig")))  # 汇总 BOM
    assert rows[0][0] == "序号" and len(rows) == 1 + len(asm["bom"])

    rel = svc.commit("A")
    assert os.path.exists(os.path.join(rel["release"], "change_report.json"))
    with pytest.raises(CadError):
        svc.commit("A")


def test_commit_blocked_by_rule_errors(svc):
    svc.change_begin("BAD")
    bad = copy.deepcopy(BASE_PLATE)
    bad["features"].append({"feature": "hole", "name": "Oops", "type": "clearance", "size": "M6", "positions": [[149, 99]]})
    r = svc.build(PartSpec.model_validate(bad))
    assert not r["rules"]["passed"]
    with pytest.raises(CadError) as e:
        svc.commit("A")
    assert e.value.code == "CHECKS_NOT_PASSED"


def test_export_release_reads_only_published_bytes_and_keeps_previous_output(svc, monkeypatch):
    svc.change_begin("Published")
    working = Path(svc.build(PartSpec.model_validate(BASE_PLATE))["file"])
    release = Path(svc.commit("A")["release"])
    source = release / working.name
    original = source.read_bytes()
    sha = hashlib.sha256(original).hexdigest()
    manifest = release / "change_report.json"
    report = json.loads(manifest.read_text(encoding="utf-8"))
    assert report["native_sha256"][source.name] == sha
    working.write_text("unpublished change", encoding="utf-8")
    with pytest.raises(CadError, match="outside the release directory"):
        svc.export_release(str(working), "json")

    workspace = Path(svc.change_begin("Other")["workspace"])
    exported = svc.export_release(str(source), "json")
    output = Path(exported["file"])
    contents = output.read_bytes()
    assert output.is_relative_to(workspace / "out") and json.loads(contents) == json.loads(original)
    assert exported["source_file"] == str(source) and exported["revision"] == "A"
    assert exported["source_sha256"] == sha and exported["sha256"] == hashlib.sha256(contents).hexdigest()

    adapter = svc._target().adapter

    def incomplete_export(_path, _format, target):
        target.write_bytes(b"incomplete export")
        raise CadError("NATIVE_ERROR", "export interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(adapter, "export", incomplete_export)
        with pytest.raises(CadError, match="export interrupted"):
            svc.export_release(str(source), "json")
    assert output.read_bytes() == contents
    assert not list(output.parent.glob(".cadmcp-export-*"))
    source.write_bytes(original + b"\n")
    with pytest.raises(CadError, match="recorded SHA-256"):
        svc.export_release(str(source), "json")
    assert output.read_bytes() == contents


def test_rollback_restores_models(svc):
    svc.change_begin("RB")
    svc.build(PartSpec.model_validate(BASE_PLATE))
    svc.checkpoint("plate done")
    svc.build(PartSpec.model_validate(MOUNT_PLATE))
    assert len(svc._models()) == 2
    svc.rollback(1)
    assert list(svc._models()) == [BASE_PLATE["name"]]
    svc.rollback(0)
    assert svc._models() == {}


def test_rollback_restores_native_edits_and_their_saved_iterations(svc, monkeypatch):
    svc.change_begin("NativeRollback")
    part = Path(svc.build(PartSpec.model_validate(BASE_PLATE))["file"])
    drawing = Path(svc.build(DrawingSpec(model=part.stem))["file"])
    adapter = svc._target().adapter
    edit_native = adapter.apply_edits

    def document_version(name):
        logical, _, number = name.rpartition(".")
        return (logical, int(number)) if number.isdecimal() else (name, 0)

    def next_iteration(path):
        name, number = document_version(path.name)
        saved = path.with_name(f"{name}.{number + 1}")
        shutil.copy2(path, saved)
        return saved

    def edit(path, commands):
        saved = next_iteration(path)
        return {**edit_native(saved, commands), "native_file": str(saved)}

    def refresh(path, preload):
        source, = preload
        saved = next_iteration(path)
        data = json.loads(saved.read_text(encoding="utf-8"))
        data["model"] = str(source)
        data["native_annotation"] = "已调整的图纸注释"
        saved.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return {"status": "ok", "dangling": 0, "native_file": str(saved)}

    monkeypatch.setattr(adapter, "document_version", document_version)
    monkeypatch.setattr(adapter, "apply_edits", edit)
    monkeypatch.setattr(adapter, "refresh", refresh)
    monkeypatch.setattr(adapter, "references", lambda path: [json.loads(path.read_text(encoding="utf-8"))["model"]])

    def change(value):
        path = Path(svc.get_model(part.stem)["file"])
        result = svc.edit_existing(path.name, [{"op": "set_variable", "name": "pitch", "value": value}])
        assert result["applied"] and result["rules"]["passed"]
        return [Path(result["native_file"]), part.parent / result["refreshed"][0]["file"]]

    old = change(172)
    snapshot = {path: path.read_bytes() for path in old}
    checkpoint = svc.checkpoint("已保存的原生改版")["checkpoint"]
    new = change(182)
    assert [Path(svc.get_model(name)["file"]) for name in (part.stem, drawing.stem)] == new

    with monkeypatch.context() as patch:
        for name in ("build_part", "build_drawing"):
            patch.setattr(adapter, name, lambda *_: pytest.fail("rollback must restore saved CAD files"))
        svc.rollback(checkpoint)
    assert [Path(svc.get_model(name)["file"]) for name in (part.stem, drawing.stem)] == old
    assert {path: path.read_bytes() for path in old} == snapshot
    assert all(not path.exists() for path in new)
    assert len(svc._session().edits) == 1
    exported = Path(svc.export(part.stem, "json")["file"])
    assert next(row["value"] for row in json.loads(exported.read_text(encoding="utf-8"))["native"]["variables"]
                if row["name"] == "pitch") == 172


def test_snapshot_copy_failure_keeps_current_files_and_allows_retry(svc, monkeypatch):
    svc.change_begin("SnapshotRetry")
    part = Path(svc.build(PartSpec.model_validate(BASE_PLATE))["file"])
    original = part.read_bytes()
    copytree = shutil.copytree

    def incomplete_copy(_src, dest):
        dest.mkdir()
        (dest / part.name).write_bytes(b"partial native file")
        raise OSError("snapshot copy interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copytree", incomplete_copy)
        with pytest.raises(OSError, match="snapshot copy interrupted"):
            svc.checkpoint("interrupted")
    assert svc.change_status()["checkpoints"] == [(0, "begin")]

    checkpoint = svc.checkpoint("original")["checkpoint"]
    part.write_bytes(b"newest native file")
    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copytree", incomplete_copy)
        with pytest.raises(OSError, match="snapshot copy interrupted"):
            svc.rollback(checkpoint)
    assert shutil.copytree is copytree
    assert part.read_bytes() == b"newest native file"
    assert svc.get_model(part.stem)["file"] == str(part)
    svc.rollback(checkpoint)
    assert part.read_bytes() == original


def test_nested_dependents_rebuild_before_ancestors(svc):
    svc.change_begin("nested")
    leaf = BASE_PLATE["name"]
    svc.build(PartSpec.model_validate(BASE_PLATE))

    def assembly(name, *sources):
        return AssemblySpec.model_validate({
            "name": name, "part_no": name, "title": name,
            "components": [{"id": f"c{i}", "source": source} for i, source in enumerate(sources)],
        })

    svc.build(assembly("Detail", f"part:{leaf}"))
    svc.build(assembly("Unit", "asm:Detail"))
    svc.build(assembly("Top", f"part:{leaf}", "asm:Unit"))
    updated = svc.set_parameters(leaf, {"T": 20})
    assert updated["rebuilt_dependents"] == ["Detail", "Unit", "Top"]

    with pytest.raises(CadError, match="circular model dependency"):
        svc.build(assembly("Detail", "asm:Top"))
    assert svc.get_model("Detail")["spec"]["components"][0]["source"] == f"part:{leaf}"


def test_missing_param_hint(svc):
    svc.change_begin("P")
    svc.build(PartSpec.model_validate(BASE_PLATE))
    with pytest.raises(CadError) as e:
        svc.set_parameters(BASE_PLATE["name"], {"Length": 1})
    assert e.value.code == "PARAM_NOT_FOUND" and "pitch" in e.value.hint


def test_parameter_preview_uses_the_dependent_drawing_plan_without_writing(svc, monkeypatch):
    build_station(svc)
    name = BASE_PLATE["name"]
    drawing = f"{name}_DRW"
    session = svc._session()
    status = svc.change_status()
    history = session.history()
    snapshot = {path: path.read_bytes() for path in session.work.rglob("*") if path.is_file()}
    adapter = svc._target().adapter

    def unexpected_build(*args, **kwargs):
        pytest.fail("preview entered a native build")

    with monkeypatch.context() as patch:
        for method in ("build_part", "build_assembly", "build_drawing", "unload_generated"):
            patch.setattr(adapter, method, unexpected_build)
        preview = svc.set_parameters(name, {"T": 20}, dry_run=True)
    assert preview["ok"] and preview["applied"] is False and preview["check_level"] == "specification"
    assert set(preview["planned_dependents"]) == {drawing, ASSEMBLY["name"], f"{ASSEMBLY['name']}_DRW"}
    assert [row["value"] for row in preview["planned_models"][drawing]["plan"]["dimensions"] if row["ref"] == "overall_z"] == [20]
    assert svc.change_status() == status and session.history() == history
    assert {path: path.read_bytes() for path in session.work.rglob("*") if path.is_file()} == snapshot

    applied = svc.set_parameters(name, {"T": 20})
    assert applied["changed"] == preview["changed"] and applied["rebuilt_dependents"] == preview["planned_dependents"]
    stored = svc.get_model(drawing)["dimensions"]
    assert [row["text"] for row in stored if row["ref"] == "overall_z"] == ["20"]


def test_parameter_preview_reports_a_dependent_drawing_that_will_not_fit(svc):
    svc.change_begin("PreviewSheet")
    part = PartSpec.model_validate({"name": "Plate", "part_no": "PLATE", "title": "Plate", "material": "AL6061-T6",
                                    "parameters": {"Width": 80}, "base": {"type": "extrude", "thickness": 8,
                                    "profile": {"shape": "rect", "width": "Width", "height": "Width"}}})
    svc.build(part)
    views = [ViewSpec(type="front"), ViewSpec(type="left")]
    drawing = svc.build(DrawingSpec(model=part.name, sheet="A4", views=views))
    assert drawing["rules"]["passed"]
    preview = svc.set_parameters(part.name, {"Width": 6000}, dry_run=True)
    assert not preview["ok"] and preview["applied"] is False
    assert preview["planned_models"][part.name]["rules"]["passed"]
    clipped, = (row for row in preview["rules"]["findings"] if row["rule"] == "D004")
    assert clipped["severity"] == "error" and clipped["model"] == drawing["name"] and clipped["view"] == "left"
    left, _, right, _ = clipped["bounds_mm"]
    width, _ = clipped["sheet_size_mm"]
    assert right - left < width < right and clipped["overflow_mm"] == {"right": right - width}
    assert svc.get_model(part.name)["spec"]["parameters"]["Width"] == 80
    before = svc.change_status()
    with pytest.raises(CadError, match="parameter preview failed engineering checks") as rejected:
        svc.set_parameters(part.name, {"Width": 6000}, atomic=True)
    assert "D004" in rejected.value.hint and svc.change_status() == before

    svc.set_parameters(part.name, {"Width": 6000})
    assert svc.validate()["gates"]["drawings_no_error"] is False
    with pytest.raises(CadError) as blocked:
        svc.commit("A")
    assert blocked.value.code == "CHECKS_NOT_PASSED"
    assert svc.build(DrawingSpec(model=part.name, sheet="A3", views=views))["rules"]["passed"]
    assert svc.commit("A")["ok"]


@pytest.mark.parametrize("fault", ["native_error", "drawing_rules"])
def test_atomic_parameter_change_restores_files_models_and_pdfs_after_late_failure(svc, monkeypatch, fault):
    build_station(svc)
    model, assembly = BASE_PLATE["name"], ASSEMBLY["name"]
    drawing = f"{assembly}_DRW"
    session = svc._session()
    pdf = session.work / f"{drawing}.pdf"
    pdf.write_bytes(b"original approved print")

    def workset():
        return {path: path.read_bytes() for path in session.work.rglob("*") if path.is_file()}

    before = workset()
    registered = {name: svc.get_model(name) for name in svc._models()}
    gates = svc.validate()["gates"]
    build = svc._target().adapter.build_drawing

    def reject(plan, source, work, resolved):
        result = build(plan, source, work, resolved)
        if plan.model == assembly:
            pdf.write_bytes(b"unapproved print after regeneration")
            (work / "partial-output.log").write_text("created by the failing operation", encoding="utf-8")
            if fault == "native_error":
                result.regen = {"status": "errors", "errors": ["drawing regeneration failed"], "warnings": []}
            else:
                result.extra["rendered"] = {"dim_refs": []}
        return result

    with monkeypatch.context() as patch:
        patch.setattr(svc._target().adapter, "build_drawing", reject)
        expected = "native regeneration failed" if fault == "native_error" else "failed engineering checks"
        with pytest.raises(CadError, match=expected) as rejected:
            svc.set_parameters(model, {"T": 20}, atomic=True)
        assert drawing in rejected.value.message
    assert workset() == before and {name: svc.get_model(name) for name in svc._models()} == registered
    assert svc.validate()["gates"] == gates
    assert session.history()[-1]["op"] == "rollback"
    assert "set_parameters" not in [entry["op"] for entry in session.history()]

    retry = svc.set_parameters(model, {"T": 20}, atomic=True)
    assert retry["applied"] and svc.get_model(model)["spec"]["parameters"]["T"] == 20
    svc.rollback(retry["rollback_to"])
    assert workset() == before and svc.get_model(model) == registered[model]


def test_atomic_parameter_change_keeps_its_workspace_when_another_target_starts_a_session(svc, monkeypatch):
    svc.change_begin("Original", target="mock-sw2024")
    name = BASE_PLATE["name"]
    svc.build(PartSpec.model_validate(BASE_PLATE))
    drawing = svc.build(DrawingSpec(model=name))["name"]
    original = svc._session()

    def start_other_session(_):
        svc.change_begin("Other", target="mock-creo10")

    monkeypatch.setattr(svc.targets[original.target_id].adapter, "prepare_edit_measurement", start_other_session)
    result = svc.set_parameters(name, {"T": 20}, atomic=True)
    assert result["applied"] and result["rebuilt_dependents"] == [drawing]
    assert Path(result["file"]).is_relative_to(original.work)
    assert svc.models[original.id][name].spec.parameters["T"] == 20
    assert svc._session().project == "Other" and not svc._models()


def test_project_parameters_preview_and_rebuild_use_both_final_specs(svc, monkeypatch):
    from scripts.win.accept_commercial import fixture

    plate, pad, assembly = fixture("ProjectParameters")
    plate["references"] = [{"name": "CS_Seat", "origin": [0, 0, "Thickness"]}]
    assembly["parameters"]["Seat"] = 3
    assembly["components"][1]["place"]["to"] = "base.CS_Seat"
    part_name, assembly_name = plate["name"], assembly["name"]
    svc.change_begin("ProjectParameters")
    for spec in (plate, pad):
        svc.build(PartSpec.model_validate(spec))
    svc.build(AssemblySpec.model_validate(assembly))
    part_drawing = svc.build(DrawingSpec(model=part_name))["name"]
    assembly_drawing = svc.build(DrawingSpec(model=assembly_name))["name"]

    session = svc._session()
    pdf = session.work / f"{assembly_drawing}.pdf"
    pdf.write_bytes(b"original approved print")
    registered = {name: svc.get_model(name) for name in svc._models()}
    history = session.history()

    def workset():
        return {path: path.read_bytes() for path in session.work.rglob("*") if path.is_file()}

    snapshot = workset()
    updates = {assembly_name: {"Seat": 1}, part_name: {"Thickness": 12}}
    order = [part_name, assembly_name, part_drawing, assembly_drawing]
    with pytest.raises(CadError, match="cannot measure interference") as unsupported:
        svc.set_project_parameters(updates, require_clear_assemblies=True)
    assert unsupported.value.code == "CAPABILITY_UNSUPPORTED"
    preview = svc.set_project_parameters(updates, dry_run=True)
    assert preview["ok"] and not preview["applied"] and preview["planned_order"] == order
    assert preview["planned_dependents"] == [part_drawing, assembly_drawing]
    for drawing, expected in ((part_drawing, 12), (assembly_drawing, 19)):
        dims = preview["planned_models"][drawing]["plan"]["dimensions"]
        assert [row["value"] for row in dims if row["ref"] == "overall_z"] == [expected]
    assert preview["changed"] == {part_name: {"Thickness": {"old": 8, "new": 12}},
                                  assembly_name: {"Seat": {"old": 3, "new": 1}}}
    assert session.history() == history and session.checkpoints == ["begin"] and workset() == snapshot

    build = svc._build_model
    rebuilt = []
    fail = True

    def capture(session, target, models, spec, *args, **kwargs):
        result = build(session, target, models, spec, *args, **kwargs)
        if kwargs.get("restored") is None:
            rebuilt.append(result["name"])
            if result["name"] == assembly_drawing:
                assert models[assembly_name].resolved.bbox.size[2] == 19
                assert svc.get_model(assembly_name) == registered[assembly_name]
                pdf.write_bytes(b"replacement print")
                if fail:
                    result["regen"] = {"status": "errors", "errors": ["late drawing failure"], "warnings": []}
        return result

    monkeypatch.setattr(svc, "_build_model", capture)
    with pytest.raises(CadError, match=f"native regeneration failed for {assembly_drawing}"):
        svc.set_project_parameters(updates)
    assert rebuilt == order and workset() == snapshot
    assert {name: svc.get_model(name) for name in svc._models()} == registered
    assert len(session.checkpoints) == 2 and session.history()[-1]["op"] == "rollback"

    rebuilt.clear()
    fail = False
    applied = svc.set_project_parameters(updates)
    assert applied["applied"] and rebuilt == applied["rebuilt_order"] == order
    assert applied["changed"] == preview["changed"]
    assert [row["text"] for row in svc.get_model(assembly_drawing)["dimensions"] if row["ref"] == "overall_z"] == ["19"]
    assert session.history()[-1]["op"] == "set_project_parameters"
    assert applied["rollback_to"] == 2
    svc.rollback(applied["rollback_to"])
    assert workset() == snapshot and {name: svc.get_model(name) for name in svc._models()} == registered


def test_write_outside_workspace_denied(svc, tmp_path):
    src = tmp_path / "design" / "x.mprt"
    src.parent.mkdir()
    src.write_text("{}", encoding="utf-8")
    with pytest.raises(CadError) as e:
        svc.change_begin("X", sources=[str(src)])
    assert e.value.code == "POLICY_DENIED"


def test_sw_compile_plan():
    from cadmcp.adapters.solidworks.compile import compile_part
    from cadmcp.ir.resolve import resolve_part
    spec = PartSpec.model_validate(BASE_PLATE)
    ops = compile_part(spec, resolve_part(spec))
    names = [o.op for o in ops]
    assert names[0] == "new_document" and names[-1] == "save_as"
    assert names.count("extrude_cut") == 3  # 沉孔 2 次切除 + 螺纹孔
    assert "cosmetic_thread" in names
    wiz = compile_part(spec, resolve_part(spec), holes_via="wizard")
    assert [o.op for o in wiz].count("hole_wizard") == 2
    gv = [o.args["equation"] for o in ops if o.op == "add_global_variable"]
    assert '"pitch" = 160' in gv
    ext = next(o for o in ops if o.op == "extrude_boss")
    assert ext.args["depth_equation"] == '"T"'


def test_sw_sheet_flange_hole_is_blind():
    from cadmcp.adapters.solidworks.compile import compile_part
    from cadmcp.ir.resolve import resolve_part
    sm = {"name": "U", "part_no": "U", "title": "U", "material": "SPCC", "category": "sheet_metal", "surface_treatment": "镀锌",
          "base": {"type": "sheet_metal", "profile": {"shape": "rect", "width": 100, "height": 60}, "thickness": 2,
                   "flanges": [{"edge": "front", "length": 30}, {"edge": "back", "length": 30}]},
          "features": [{"feature": "hole", "name": "F", "type": "clearance", "size": "M5", "face": "front",
                        "positions": [[0, 18]]}]}
    spec = PartSpec.model_validate(sm)
    cut = next(o for o in compile_part(spec, resolve_part(spec)) if o.op == "extrude_cut" and o.args["feature"] == "F")
    assert cut.args["end"] == "blind" and cut.args["depth"] == 2


def test_revisions_on_drawings(svc, tmp_path):
    build_station(svc)
    r = svc.commit("A", by="张工")
    assert r["revision_entry"]["description"] == "首次发布"
    plan = svc.get_model(f"{BASE_PLATE['name']}_DRW")["plan"]
    assert plan["title_block"]["revision"] == "A" and plan["revisions"][0]["rev"] == "A"
    # 第二版：改参数 → 更改记录两行，最新的说明写入
    svc.change_begin("CS01")
    for spec in (BASE_PLATE, MOUNT_PLATE):
        svc.build(PartSpec.model_validate(spec))
    svc.build(AssemblySpec.model_validate(ASSEMBLY))
    for m in (BASE_PLATE["name"], MOUNT_PLATE["name"], ASSEMBLY["name"]):
        svc.build(DrawingSpec.model_validate({"model": m, "title_block": {"designer": "AI"}}))
    svc.set_parameters(BASE_PLATE["name"], {"pitch": 180})
    r = svc.commit("B", description="立柱间距 160→180")
    plan = svc.get_model(f"{BASE_PLATE['name']}_DRW")["plan"]
    assert [x["rev"] for x in plan["revisions"]] == ["A", "B"]
    assert plan["revisions"][1]["description"].startswith("更改：") and plan["revisions"][1]["by"] == ""
    assert r["unsigned_description"]["text"] == "立柱间距 160→180"
    with pytest.raises(CadError):
        svc.change_begin("CS01"); svc.build(PartSpec.model_validate(BASE_PLATE)); svc.commit("A")


def test_published_specs_preserve_automatic_and_explicit_drawing_views(svc):
    svc.change_begin("DrawingViewSelection")
    part = PartSpec.model_validate(MOUNT_PLATE)
    svc.build(part)
    automatic = DrawingSpec(model=part.name, name="AutoViews")
    explicit = DrawingSpec(model=part.name, name="ExplicitViews", views=automatic.views)
    for spec in (automatic, explicit):
        svc.build(spec)
    planned = {spec.name: [view.type for view in svc._models()[spec.name].resolved.views]
               for spec in (automatic, explicit)}
    assert "left" not in planned[automatic.name] and "left" in planned[explicit.name]

    archive = Path(svc.commit("A")["release"])
    svc.change_begin("RebuildDrawingViews")
    svc.build(part)
    for spec in (automatic, explicit):
        saved = DrawingSpec.model_validate_json((archive / f"{spec.name}.spec.json").read_bytes())
        assert ("views" in saved.model_fields_set) == ("views" in spec.model_fields_set)
        svc.build(saved)
        assert [view.type for view in svc._models()[spec.name].resolved.views] == planned[spec.name]


def test_existing_native_drawing_is_only_stamped_in_the_release(svc, monkeypatch):
    svc.change_begin("DraftRelease")
    part = Path(svc.build(PartSpec.model_validate(BASE_PLATE))["file"])
    drawing = Path(svc.build(DrawingSpec(model=part.stem))["file"])
    metadata = drawing.with_suffix(".spec.json")
    draft = json.loads(drawing.read_text(encoding="utf-8"))
    draft["custom_native_note"] = "Verify bore after deburring"
    drawing.write_text(json.dumps(draft, ensure_ascii=False), encoding="utf-8")
    digest = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in (part, drawing, metadata)}
    adapter = svc._target().adapter
    monkeypatch.setattr(adapter, "supports_release_revision", True)

    def prepare(staged, work, destination, source_paths):
        assert work == drawing.parent and destination.name == "A"
        assert (staged / drawing.name).read_bytes() == drawing.read_bytes()
        return {drawing.name: {"rewritten": 0, "internal": [part.name], "external": []}}

    def stamp(path, plan, references, *, fail=False):
        assert path.parent != drawing.parent and references == {path.parent / part.name}
        content = json.loads(path.read_text(encoding="utf-8"))
        assert content["custom_native_note"] == draft["custom_native_note"]
        content["release_revision"] = plan.title_block["revision"]
        path.write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")
        if fail:
            raise CadError("NATIVE_ERROR", "revision table verification failed")

    monkeypatch.setattr(adapter, "prepare_release", prepare)
    monkeypatch.setattr(adapter, "build_drawing", lambda *_: pytest.fail("release must preserve the existing drawing"))
    monkeypatch.setattr(adapter, "stamp_release_drawing", lambda *args: stamp(*args, fail=True))
    with pytest.raises(CadError, match="revision table verification failed"):
        svc.commit("A")
    assert {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in digest} == digest
    project = svc.policy.release_root / "DraftRelease"
    assert not (project / "A").exists() and not (project / "revisions.json").exists()

    monkeypatch.setattr(adapter, "stamp_release_drawing", stamp)
    response = svc.commit("A", description="Native review approved", by="QA")
    assert response["rewritten_references"] == 0
    release = Path(response["release"])
    archived = release / drawing.name
    assert json.loads(archived.read_text(encoding="utf-8")) == {**draft, "release_revision": "A"}
    assert {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in digest} == digest
    spec = json.loads((release / metadata.name).read_text(encoding="utf-8"))
    assert spec["title_block"] == {"designer": "QA", "revision": "A"}
    assert spec["revisions"][0]["description"] == "首次发布" and spec["revisions"][0]["by"] == ""
    assert response["unsigned_description"]["text"] == "Native review approved"
    manifest = json.loads((release / "change_report.json").read_text(encoding="utf-8"))
    record = manifest["release_references"][drawing.name]
    assert record["revision_stamped"] == "A" and record["work_sha256"] == digest[drawing]
    assert record["sha256"] == manifest["native_sha256"][drawing.name] == hashlib.sha256(archived.read_bytes()).hexdigest()


def test_per_assembly_quantities_expand_shared_assemblies_and_arrays(svc):
    svc.change_begin("Quantity")
    part = svc.build(PartSpec.model_validate(BASE_PLATE))["name"]
    svc.build(AssemblySpec(name="Cell", part_no="CELL", title="Cell", components=[
        dict(id="P", source="part:"+part, array=dict(count=2, step=[500,0,0]))]))
    svc.build(AssemblySpec(name="Plant", part_no="PLANT", title="Plant", components=[
        dict(id="S", source="asm:Cell", array=dict(count=3, step=[0,500,0])),
        dict(id="P", source="part:"+part, place=dict(offset=[-500,0,0]))]))
    args = dict(names=["Plant"], include_subassemblies=True, quantity_per_assembly=True)
    draft = svc.build_missing_drawings(**args, dry_run=True)
    assert draft["quantity_basis"] == dict(root="Plant", registered_instances={"Plant": 1, "Cell": 3, part: 7},
                                           title_print_verified=False)
    assert {r["model"]:r["spec"]["title_block"]["Quantity"] for r in draft["planned"]} == {
        part: "7", "Plant": "1", "Cell": "3"}
    with pytest.raises(CadError, match="conflicts"):
        svc.build_missing_drawings(**args, overrides=[DrawingSpec(model=part, title_block={"Quantity":"2"})])
    assert not any(m.kind == "drawing" for m in svc._models().values())
    result = svc.build_missing_drawings(**args)
    assert set(result["created"]) == {"Plant", "Cell", part}
    assert svc._get(part+"_DRW").spec.title_block["Quantity"] == "7"
    assert svc.build_missing_drawings(**args)["created"] == {}


def test_per_assembly_requires_one_current_root(svc):
    base, mount, station = build_station(svc, drawings=False)
    for names in (None, [], [base["name"]], [base["name"], station["name"]]):
        with pytest.raises(CadError, match="exactly one"):
            svc.build_missing_drawings(names=names, quantity_per_assembly=True, dry_run=True)
    svc._get(mount["name"]).edited_outside_spec = True
    with pytest.raises(CadError, match="stale"):
        svc.build_missing_drawings(names=[station["name"]], quantity_per_assembly=True, dry_run=True)


def test_mcp_quantity_preview_does_not_overwrite_saved_drawings(svc):
    import anyio
    from cadmcp.gateway.server import init

    base, mount, station = build_station(svc, drawings=False)
    existing = Path(svc.build(DrawingSpec(model=base["name"], title_block={"Quantity": "100"}))["file"])
    before = existing.read_bytes()
    api = init(svc)

    async def call():
        result = await api.call_tool("cad_build_missing_drawings",
                                     {"names":[station["name"]], "quantity_per_assembly":True, "dry_run":True})
        return result.structured_content

    draft = anyio.run(call)
    quantities = draft["quantity_basis"]["registered_instances"]
    assert base["name"] in quantities and existing.read_bytes() == before
    assert {r["model"] for r in draft["planned"]} == {station["name"], mount["name"]}
    for row in draft["planned"]:
        block = row["spec"]["title_block"]
        assert block["designer"] == "AI" and block["Quantity"] == str(quantities[row["model"]])
