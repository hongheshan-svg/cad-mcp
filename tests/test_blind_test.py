"""盲测工具：虚构小项目走完 prepare → lock → score → report。"""
from __future__ import annotations

import csv
import importlib.util
import json
import shutil
import zipfile
from pathlib import Path

import pytest
import yaml

from cadmcp.bom_export import write_xlsx
from cadmcp.design.inputs import sha256
from cadmcp.design.store import Project

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("blind_test_script", ROOT / "scripts" / "blind_test.py")
blind = importlib.util.module_from_spec(spec)
spec.loader.exec_module(blind)

HEADER = ["图号/编码", "名称", "规格", "属性", "总数", "单位"]
MANIFEST = {"inputs": {"product": ["product.step"], "process": ["process.xlsx"]},
            "answers": {"bom": ["原设计/BOM.xlsx"], "drawings": ["原设计/图纸/*.pdf"],
                        "summary": ["原设计/摘要.yaml"]}}


@pytest.fixture
def project(tmp_path):
    folder = tmp_path / "project"
    (folder / "原设计" / "图纸").mkdir(parents=True)
    for name in ("product.step", "process.xlsx"):
        shutil.copy(ROOT / "examples" / "acceptance" / name, folder / name)
    write_xlsx(folder / "原设计" / "BOM.xlsx", [("BOM", [HEADER, ["X-1", "底板", "180×120×15", "自制", 1, "件"],
                                                          ["X-2", "支柱", "Φ25×60", "自制", 4, "件"],
                                                          ["X-3", "气缸", "虚构-20", "外购", 1, "件"]])])
    for name in ("总装图样.pdf", "底板图样.pdf"):
        (folder / "原设计" / "图纸" / name).write_bytes(b"%PDF fake " + name.encode())
    (folder / "原设计" / "摘要.yaml").write_text(yaml.safe_dump({
        "mechanisms": [{"name": "支撑架", "type": "支撑", "processes": [10, 20]}], "hours": 16,
        "outline_mm": [180, 120, 90], "drawings": 2}, allow_unicode=True), encoding="utf-8")
    (folder / "忘了列的说明.txt").write_text("秘密", encoding="utf-8")
    (folder / "blind.yaml").write_text(yaml.safe_dump(MANIFEST, allow_unicode=True), encoding="utf-8")
    return folder


def run(*args, answer="y"):
    return blind.main([str(a) for a in args], lambda _: answer)


def design_and_release(tmp_path, inputs: Path):
    design = tmp_path / "design" / "Fake"
    design.mkdir(parents=True)
    store = Project(design)
    store.save("inputs", {"files": [{"id": f"F{i}", "path": str(p), "sha256": sha256(p)}
                                    for i, p in enumerate(sorted(inputs.iterdir()), 1)]}, {})
    store.save("requirements", {"processes": [{"id": "P10", "action": "放件"}, {"id": "P20", "action": "目检"}]}, {})
    store.save("concept", {"instances": [{"id": "frame", "template": "module/frame", "serves": [{"process": "P10"}]}]}, {})
    release = tmp_path / "release"
    (release / "bom").mkdir(parents=True)
    write_xlsx(release / "bom" / "Frame_BOM.xlsx", [
        ("多级BOM", [HEADER, ["A-0", "架子", "", "自制", 1, "套"]]),
        ("汇总BOM", [HEADER, ["A-1", "底板", "180x120x15", "自制", 1, "件"], ["A-2", "支柱", "Φ25×60", "自制", 2, "件"],
                    ["A-3", "螺钉", "M8×25", "标准件", 4, "件"]])])
    (release / "change_report.json").write_text(json.dumps({"models": [{"name": "Frame_Dwg", "kind": "drawing"}]}),
                                                encoding="utf-8")
    return design, release


def rows(path: Path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def test_full_blind_run(tmp_path, project, capsys):
    out = tmp_path / "blind"
    assert run("prepare", project, "--output", out) == 0
    assert sorted(p.name for p in (out / "ai_inputs").iterdir()) == ["process.xlsx", "product.step"]
    sealed = {r["file"]: r for r in json.loads((out / "sealed.json").read_text(encoding="utf-8"))["files"]}
    assert sealed["忘了列的说明.txt"]["group"] == "unlisted" and sealed["原设计/BOM.xlsx"]["group"] == "bom"
    assert set(sealed["原设计/BOM.xlsx"]) == {"file", "size", "sha256", "group"}

    design, release = design_and_release(tmp_path, out / "ai_inputs")
    shutil.copy(project / "product.step", release / "总装.step")  # 外形从发布的 STEP 量
    assert run("score", out) == 1  # 没锁定不能解封
    assert "还没有锁定" in capsys.readouterr().err
    assert run("lock", out, "--design", design, "--release", release, "--ai-hours", 2, "--human-hours", 1) == 0
    assert run("lock", out, "--design", design) == 1

    concept = (design / "concept.json").read_bytes()
    (design / "concept.json").write_bytes(concept + b" ")
    assert run("score", out) == 1
    assert "design/concept.json" in capsys.readouterr().err
    (design / "concept.json").write_bytes(concept)

    assert run("score", out) == 0
    table = rows(out / "score" / "评分表.csv")
    by = {(r["类别"], r["项目"]): r for r in table}
    assert all(not r["评定"] for r in table)
    assert by["BOM-自制", "底板"]["程序初判"] == "一致"
    assert "数量不同" in by["BOM-自制", "支柱"]["依据"]
    assert by["BOM-外购", "气缸"]["AI设计"] == "" and by["BOM-标准件", "螺钉"]["工程师原设计"] == ""
    assert by["工序覆盖", "P20 目检"]["程序初判"] == "有差异"
    assert by["图纸", "图纸张数"]["AI设计"] == "1"
    outline = by["尺寸", "整机外形 mm"]
    if importlib.util.find_spec("OCP"):
        assert outline["AI设计"] == "60 × 40 × 20" and outline["程序初判"] == "有差异"
    else:
        assert outline["程序初判"] == "无法自动判断"
    assert run("score", out) == 1  # 不覆盖工程师填的表

    assert run("report", out) == 2  # 一项未评
    for index, row in enumerate(table):
        row["评定"] = "要修改" if index == 0 else "做不了" if row["项目"] == "气缸" else "能直接用"
        if row["评定"] != "能直接用":
            row["原因分类"], row["修改工时h"] = "缺外购件", "1.5"
    filled = out / "score" / "评分表.csv"
    with filled.open("w", encoding="gbk", newline="") as stream:  # 中文版 Excel 另存常见
        writer = csv.DictWriter(stream, table[0].keys())
        writer.writeheader()
        writer.writerows(table)
    assert run("report", out) == 0
    result = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert sum(v["count"] for v in result["overall"].values()) == len(table)
    assert result["gaps"][0]["reason"] == "缺外购件" and result["gaps"][0]["count"] == 2
    assert result["time"]["人工修改 h（评分表合计）"] == 3.0 and result["time"]["工程师原设计 h"] == 16
    assert "不得提交进任何代码仓库" in (out / "report.md").read_text(encoding="utf-8")

    table[0]["评定"] = "还行"
    with filled.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, table[0].keys())
        writer.writeheader()
        writer.writerows(table)
    assert run("report", out) == 1


def test_embedded_content_needs_confirmation(tmp_path, project):
    with zipfile.ZipFile(project / "process.xlsx", "a") as archive:
        archive.writestr("xl/media/image1.png", b"png")
        archive.writestr("xl/extra.xml", "<a>见 总装图样</a>")
    out = tmp_path / "blind"
    assert run("prepare", project, "--output", out, answer="") == 2
    findings = json.loads((out / "blind.json").read_text(encoding="utf-8"))["findings"]
    text = " ".join(f["finding"] for f in findings)
    assert "嵌入图片" in text and "总装图样" in text
    design, _ = design_and_release(tmp_path, out / "ai_inputs")
    assert run("lock", out, "--design", design) == 1
    assert run("confirm", out) == 0
    assert run("lock", out, "--design", design) == 0


def test_design_that_read_other_files_is_rejected(tmp_path, project):
    out = tmp_path / "blind"
    assert run("prepare", project, "--output", out) == 0
    design, _ = design_and_release(tmp_path, project / "原设计" / "图纸")
    assert run("lock", out, "--design", design) == 1


def test_refuses_git_worktree_and_bad_manifest(tmp_path, project):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    assert run("prepare", project, "--output", repo / "blind") == 1
    assert run("prepare", project, "--output", ROOT / "blind-out") == 1
    assert not (repo / "blind").exists() and not (ROOT / "blind-out").exists()
    (project / "blind.yaml").write_text(
        yaml.safe_dump({"inputs": {"product": ["*.step"], "process": ["process.xlsx"]}}), encoding="utf-8")
    assert run("prepare", project, "--output", tmp_path / "b") == 1


def test_node_config_must_not_reach_answers(tmp_path, project):
    out = tmp_path / "blind"

    def node(allow: Path) -> Path:
        policy = tmp_path / "policy.yaml"
        policy.write_text(yaml.safe_dump({"read_allow": [str(allow)]}, allow_unicode=True), encoding="utf-8")
        path = tmp_path / "node.yaml"
        path.write_text(yaml.safe_dump({"workspace_root": str(tmp_path / "ws" / "w"), "policy": str(policy)},
                                       allow_unicode=True), encoding="utf-8")
        return path

    assert run("prepare", project, "--output", out, "--node-config", node(tmp_path)) == 1
    assert run("prepare", project, "--output", out, "--node-config", node(out / "ai_inputs")) == 0
