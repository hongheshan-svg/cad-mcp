"""scripts/native_batch_check.py：用构造的小输出目录覆盖汇总、分级与退出码（不依赖真 CAD）。
样例按两类目标实际的输出来造：真实目标只有 pdf/dxf（svg/json 答复不支持），模拟目标只有 svg/json。"""
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest
from fake_pdf import drawing_pdf_pages

from cadmcp import render_svg
from cadmcp.detailing import check_drawing, plan_part_drawing
from cadmcp.errors import NATIVE_ERROR, CadError
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("native_batch_check", ROOT / "scripts" / "native_batch_check.py")
nbc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(nbc)

SHEET = (210, 297)
REGEN = {"status": "ok", "errors": [], "warnings": []}
DXF = "0\nSECTION\n2\nENTITIES\n0\nLINE\n8\n0\n10\n0\n20\n0\n11\n5\n21\n5\n0\nENDSEC\n0\nEOF\n"
UNSUPPORTED = "cad_export: {'ok': False, 'error': {'code': 'CAPABILITY_UNSUPPORTED', 'message': 'export %s is unsupported'}}"
D024 = {"rule": "D024", "severity": "error", "message": "原生出图操作 dim 失败", "native_operation": {"op": "dim", "error": "x"}}


def _make_item(root, item_id, *, mock=False, drawing_findings=(), part_findings=(), regen=REGEN, dxf=True, export_errors=None,
               pdf_sheet=SHEET, spec=None):
    d = root / item_id
    d.mkdir(parents=True)
    rules = {"findings": list(drawing_findings)}
    (d / "spec.json").write_text(json.dumps(spec or {}), encoding="utf-8")
    (d / "part.json").write_text(json.dumps({"regen": REGEN, "rules": {"findings": list(part_findings)}}), encoding="utf-8")
    (d / "drawing.json").write_text(json.dumps({"regen": regen, "rules": rules, "sheet": "A4", "dimensions": 10,
                                                "views": ["front"]}), encoding="utf-8")
    contents = ({"svg": b"<svg></svg>", "json": b"{}"} if mock
                else {"pdf": drawing_pdf_pages((pdf_sheet, False)), **({"dxf": DXF.encode()} if dxf else {})})
    errors = {fmt: UNSUPPORTED % fmt for fmt in (("pdf", "dxf") if mock else ("svg", "json"))} | (export_errors or {})
    for fmt, content in contents.items():
        (d / f"export.{fmt}").write_bytes(content)
    return {"id": item_id, "status": "ok", "seconds": 1.0, "files": {fmt: f"export.{fmt}" for fmt in contents if fmt not in errors},
            "export_errors": errors}


def _write(out, recs, adapter="com", **target):
    out.mkdir(exist_ok=True)
    (out / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")
    (out / "target.json").write_text(json.dumps({"target": {"id": "t", "adapter": adapter}, **target}), encoding="utf-8")
    return out


def _levels(rep):
    return {i["id"]: i["level"] for i in rep["items"]}


def _batch(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    _write(out, [
        _make_item(out, "plate-good"),
        _make_item(out, "plate-opfail", drawing_findings=[
            D024, {"rule": "D005", "severity": "error", "message": "3 个尺寸/标注未渲染到图纸：['a']", "missing_count": 3}]),
        _make_item(out, "shaft-nodxf", dxf=False),
        {"id": "shaft-crash", "status": "crash", "error": "Traceback boom", "seconds": 2.0},
    ])
    batch = tmp_path / "batch"
    batch.mkdir()
    items = [{"id": i, "kind": i.split("-")[0], "mode": "NONE", "source": "fuzz"}
             for i in ("plate-good", "plate-opfail", "shaft-nodxf", "shaft-crash", "shaft-unrun")]
    (batch / "manifest.json").write_text(json.dumps({"items": items}), encoding="utf-8")
    return out, batch


def test_summary_levels_and_rule_stats(tmp_path):
    out, batch = _batch(tmp_path)
    rep = nbc.build_report(out, batch, None)
    assert _levels(rep) == {"plate-good": "ok", "plate-opfail": "fail", "shaft-nodxf": "missing",
                            "shaft-crash": "fail", "shaft-unrun": "notrun"}
    assert rep["by_level"] == {"ok": 1, "warn": 0, "fail": 2, "missing": 1, "notrun": 1}
    assert rep["rules"]["D024"]["error"] == 1 and rep["native_op_failures"] == {"dim": 1}
    assert rep["dims"] == {"planned": 30, "native_missing": 3, "items_with_missing": 1}
    assert rep["checks"] == {"EXPORT_MISSING": {"missing": 1}, "NOT_RUN": {"notrun": 1}, "RUN_CRASH": {"fail": 1}}
    assert rep["groups"]["plate/none"]["ok"] == 1 and rep["groups"]["shaft/none"]["notrun"] == 1
    good = next(i for i in rep["items"] if i["id"] == "plate-good")  # 真实目标没有 svg/json：不算缺项
    assert good["exports"] == {"pdf": "ok", "dxf": "ok", "svg": "unsupported", "json": "unsupported"}
    assert good["pdf_pages"] == 1 and good["dxf_entities"] == 1


def test_exit_codes(tmp_path):
    out, batch = _batch(tmp_path)
    assert nbc.main([str(out), "--batch", str(batch), "--json", str(tmp_path / "r.json")]) == 1
    assert json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))["total"] == 5
    clean = tmp_path / "clean"
    clean.mkdir()
    _write(clean, [_make_item(clean, "plate-good")])
    assert nbc.main([str(clean)]) == 0
    assert nbc.main([str(tmp_path / "nothing")]) == 2
    assert nbc.main([str(clean), "--batch", str(tmp_path / "nothing")]) == 2  # 指定的批次目录不对：不能悄悄当作没有清单
    assert nbc.main([str(_write(tmp_path / "empty", []))]) == 2  # 一项都没有不能算通过


def test_bad_exports_and_unrun_flag(tmp_path):
    out, batch = _batch(tmp_path)
    (out / "plate-good" / "export.pdf").write_bytes(b"not a pdf")
    (out / "plate-opfail" / "export.dxf").write_text(DXF[:-6], encoding="utf-8")  # 写到一半：没有 EOF
    rep = nbc.build_report(out, batch, None)
    codes = {i["id"]: [p["code"] for p in i["problems"]] for i in rep["items"]}
    assert _levels(rep)["plate-good"] == "fail" and codes["plate-good"] == ["PDF_BAD"]
    assert "DXF_BAD" in codes["plate-opfail"]
    only_unrun = _write(tmp_path / "u", [])
    assert nbc.main([str(only_unrun), "--batch", str(batch)]) == 1
    assert nbc.main([str(only_unrun), "--batch", str(batch), "--allow-unrun"]) == 0


def test_export_failure_and_unsupported_format(tmp_path):
    out = tmp_path / "o"
    out.mkdir()
    _write(out, [
        # 目标支持的格式导出报错：算失败，不是只计数
        _make_item(out, "a-exporterror", export_errors={"dxf": "cad_export: {'ok': False, 'error': {'code': 'NATIVE_ERROR'}}"}),
        _make_item(out, "b-nodxf-opfail", dxf=False, drawing_findings=[D024]),  # 既缺文件又有操作失败：归失败
        _make_item(out, "c-creo", export_errors={"dxf": UNSUPPORTED % "dxf"}),  # Creo 没有 dxf 导出
        _make_item(out, "d-sheet", pdf_sheet=(420, 297)),  # 规划 A4，PDF 是 A3
    ])
    rep = nbc.build_report(out, None, None)
    assert _levels(rep) == {"a-exporterror": "fail", "b-nodxf-opfail": "fail", "c-creo": "ok", "d-sheet": "warn"}
    assert rep["checks"] == {"EXPORT_ERROR": {"fail": 1}, "EXPORT_MISSING": {"missing": 1}, "PDF_SHEET": {"warn": 1}}
    assert _levels(nbc.build_report(out, None, ("pdf", "dxf")))["c-creo"] == "missing"


def test_mock_target_does_not_require_native_exports(tmp_path):
    out = tmp_path / "m"
    out.mkdir()
    _write(out, [_make_item(out, "plate-a", mock=True)], adapter="mock")
    assert nbc.build_report(out, None, None)["by_level"]["ok"] == 1
    assert nbc.build_report(out, None, ("pdf",))["by_level"]["missing"] == 1


def test_regen_warnings_are_counted(tmp_path, capsys):
    """非关键原生操作失败只进再生警告：级别是警告，但汇总里要数得出来，终端里排在规则警告前面。"""
    out = tmp_path / "w"
    out.mkdir()
    noise = [{"rule": "D002", "severity": "warning", "message": "标题栏未填设计人"}] * 2
    _write(out, [_make_item(out, "shaft-a", drawing_findings=noise,
                            regen={"status": "warnings", "errors": [], "warnings": ["center_marks: OpFailed: x"]})])
    rep = nbc.build_report(out, None, None)
    assert _levels(rep) == {"shaft-a": "warn"} and rep["checks"] == {"REGEN": {"warn": 1}}
    assert nbc.main([str(out)]) == 0 and nbc.main([str(out), "--strict"]) == 1
    assert "REGEN: 再生有 1 条警告" in capsys.readouterr().out
    assert rep["regen_warnings"] == {"items": 1, "notes": 1, "by_op": {"center_marks": 1}}


def test_regen_warning_op_names_for_both_cads():
    """按操作名计数：SW 是“op: 错误”，Creo 是“tk.x.y 失败（…）：错误”（全角冒号）；Creo 的提示性警告没有操作名。"""
    assert nbc.regen_op("center_marks: OpFailed: view 2: no edges") == "center_marks"
    assert nbc.regen_op("tk.drw.center_marks 失败：ProError -2") == "tk.drw.center_marks"
    assert nbc.regen_op("tk.feat.cosmetic_thread 失败（不影响几何）：boom: x") == "tk.feat.cosmetic_thread"
    assert nbc.regen_op("ext.cadmcp.gdt 失败（CREOSON 扩展 cadmcp 未部署？）：404") == "ext.cadmcp.gdt"
    assert nbc.regen_op("投影角 first：需模板 projection_type 与之一致，creopyson 无法设置") == "其他"
    assert nbc.regen_op("TOOLKIT 出图未生成：dim ×3") == "其他" and nbc.regen_op("?") == "其他"


def test_manifest_recorded_in_output(tmp_path):
    """输出目录自带清单（native_batch.py 写进 target.json）：不给 --batch 也能发现未跑的项。"""
    out = tmp_path / "o"
    out.mkdir()
    rec = _make_item(out, "plate-a")
    _write(out, [rec], items=[{"id": "plate-a", "kind": "plate"}, {"id": "plate-b", "kind": "plate"}], batch="D:\\batches\\x")
    rep = nbc.build_report(out, None, None)
    assert rep["manifest_found"] and _levels(rep) == {"plate-a": "ok", "plate-b": "notrun"}
    assert nbc.main([str(out)]) == 1
    assert not nbc.build_report(_write(out, [rec], batch="D:\\batches\\x"), None, None)["manifest_found"]


def _rec_with_findings(root, item_id, findings, notes=(), **kw):
    regen = {"status": "warnings", "errors": [], "warnings": list(notes)} if notes else REGEN
    return _make_item(root, item_id, drawing_findings=findings, regen=regen, **kw)


D002 = {"rule": "D002", "severity": "warning", "message": "标题栏未填设计人"}
R006 = {"rule": "R006", "severity": "error", "message": "两孔重叠"}


def _d005(n):
    return {"rule": "D005", "severity": "error", "message": f"{n} 个尺寸/标注未渲染到图纸：['a']", "missing_count": n}


def test_baseline_cancels_only_identical_spec_level_findings(tmp_path, capsys):
    """基线（模拟目标）里已有的、由规格决定的规则结果不计级别；原生执行的结果（D005/D024/再生警告等）
    和消息有任何不同的结果都保留；基线缺项/没跑成功/规格不同的不抵消。"""
    d023 = lambda n: {"rule": "D023", "severity": "warning", "message": f"{n} 处尺寸线共线重叠，如 'a' 与 'b'"}  # noqa: E731
    note = "center_marks: OpFailed: view 1"
    base = tmp_path / "base"
    base.mkdir()
    _write(base, [
        _rec_with_findings(base, "a-same", [D002], part_findings=[R006, R006], mock=True),
        _rec_with_findings(base, "b-d005", [D002, _d005(3)], mock=True),
        _rec_with_findings(base, "c-number", [d023(3)], mock=True),
        _rec_with_findings(base, "d-count", [], part_findings=[R006], mock=True),
        _rec_with_findings(base, "e-regen", [D002], [note], mock=True),
        {"id": "g-basefail", "status": "crash", "error": "x", "seconds": 1.0},
        _rec_with_findings(base, "h-otherspec", [D002], mock=True, spec={"name": "old"}),
        _rec_with_findings(base, "i-src", [], part_findings=[D002], mock=True),
        _rec_with_findings(base, "j-d024", [D002], mock=True),
    ], adapter="mock")
    out = tmp_path / "out"
    out.mkdir()
    _write(out, [
        _rec_with_findings(out, "a-same", [D002], part_findings=[R006, R006]),  # 全部逐字相同：抵消
        _rec_with_findings(out, "b-d005", [D002, _d005(3)]),  # D005 与基线一模一样也不抵消：原生回读的结果
        _rec_with_findings(out, "c-number", [d023(5)]),  # 只有数字不同：不是同一条
        _rec_with_findings(out, "d-count", [], part_findings=[R006, R006]),  # 基线 1 条、真机 2 条：只抵消 1 条
        _rec_with_findings(out, "e-regen", [D002], [note]),  # 再生警告不抵消（哪怕基线是另一次真机结果）
        _rec_with_findings(out, "f-nobase", [D002]),  # 基线里没有这一项
        _rec_with_findings(out, "g-basefail", [D002]),  # 基线这一项没跑成功
        _rec_with_findings(out, "h-otherspec", [D002], spec={"name": "new"}),  # 规格不同：不是同一批次
        _rec_with_findings(out, "i-src", [D002]),  # 同码同消息但来源不同（零件 vs 工程图）：不抵消
        _rec_with_findings(out, "j-d024", [D002, D024]),  # D024 是真机新增
    ])
    plain = nbc.build_report(out, None, None)
    assert _levels(plain)["a-same"] == "warn" and _levels(plain)["b-d005"] == "fail"  # 没给基线：行为不变
    assert plain["baseline"] is None
    rep = nbc.build_report(out, None, None, baseline=base)
    assert _levels(rep) == {"a-same": "ok", "b-d005": "fail", "c-number": "warn", "d-count": "warn", "e-regen": "warn",
                            "f-nobase": "warn", "g-basefail": "warn", "h-otherspec": "warn", "i-src": "warn", "j-d024": "fail"}
    b = rep["baseline"]
    assert b["compared"] == 7 and set(b["no_baseline"]) == {"f-nobase", "g-basefail", "h-otherspec"}
    assert "规格" in b["no_baseline"]["h-otherspec"]
    assert b["cancelled"] == {"D002": 4, "R006": 3}  # a: D002 + R006×2，b/e/j: D002，d: R006×1
    assert b["new"] == {"D005": 1, "D023": 1, "R006": 1, "REGEN": 1, "D002": 1, "D024": 1}  # 只数对照过的项（i-src 的 D002）
    items = {i["id"]: i for i in rep["items"]}
    assert all(p.get("baseline") for p in items["a-same"]["problems"])
    assert [p["code"] for p in items["b-d005"]["problems"] if not p.get("baseline")] == ["D005"]
    assert [bool(p.get("baseline")) for p in items["d-count"]["problems"]] == [True, False]
    assert rep["regen_warnings"] == {"items": 1, "notes": 1, "by_op": {"center_marks": 1}}  # 再生警告照数，不被基线吃掉
    assert rep["checks"]["REGEN"] == {"warn": 1}
    assert nbc.main([str(out), "--baseline", str(base)]) == 1
    text = capsys.readouterr().out
    assert "基线已有" in text and "真机新增" in text and "没有抵消" in text
    assert nbc.main([str(out), "--baseline", str(tmp_path / "nothing")]) == 2


def test_baseline_never_cancels_native_rules(tmp_path):
    """NATIVE_RULES 里的每个码：基线里有逐字相同的一条也不抵消；两个脚本的集合一致。"""
    assert nbc.NATIVE_RULES == _native_batch().NATIVE_RULES
    for n, code in enumerate(sorted(nbc.NATIVE_RULES)):
        finding = {"rule": code, "severity": "warning", "message": "同一句话"}
        kw = {"part_findings": [finding]} if code == "M001" else {"drawing_findings": [finding, D002]}
        base, out = tmp_path / f"b{n}", tmp_path / f"o{n}"
        base.mkdir()
        out.mkdir()
        _write(base, [_make_item(base, "x", mock=True, **kw)], adapter="mock")
        _write(out, [_make_item(out, "x", **kw)])
        rep = nbc.build_report(out, None, None, baseline=base)
        assert _levels(rep) == {"x": "warn"} and rep["baseline"]["new"] == {code: 1}, code


def test_baseline_with_findings_from_check_drawing(tmp_path):
    """用平台真实产生的规则结果对照：基线 = 模拟目标的回读（render_svg），真机 = SolidWorks 形状的回读
    （只有尺寸个数 + 原生操作失败）。规划相同的那部分逐字相同、全抵消；D005/D024 留下；
    依赖回读才出现的规则码都在 NATIVE_RULES 里（D009/D022 是模拟目标预览的排布问题，真机不报）。"""
    spec = json.loads((ROOT / "examples" / "native_batch" / "smoke" / "specs" / "plate-none-138-84.json").read_text(encoding="utf-8"))
    part = resolve_part(PartSpec.model_validate(spec))
    plan = plan_part_drawing(DrawingSpec(model="P"), part)
    mock_findings = check_drawing(plan, render_svg.render(plan, part)[1])
    assert not [f for f in mock_findings if f["rule"] in nbc.NATIVE_RULES]  # 模拟目标：尺寸都画出来了
    assert [f for f in mock_findings if f["severity"] == "warning"]  # 有规格带来的警告可抵消（D002 等）
    plan_only = {f["rule"] for f in check_drawing(plan, None)}
    counted = sum(1 for d in plan.dims if d.kind in ("linear", "ordinate"))
    failure = {"op": "ordinate_dimensions", "view": "front", "error": "OpFailed: no edge at (1.0, 2.0)"}
    native_bad = check_drawing(plan, {"dim_count": 1, "notes": [], "operation_failures": [failure], "gdt_fallback": ["Ra 3.2"],
                                      "sections": [], "hole_table_rows": [], "revision_rows": 99})
    assert {"D005", "D024", "D019"} <= {f["rule"] for f in native_bad}
    assert {f["rule"] for f in native_bad} - plan_only <= nbc.NATIVE_RULES
    base = tmp_path / "base"
    base.mkdir()
    _write(base, [_make_item(base, "p", mock=True, drawing_findings=mock_findings)], adapter="mock")
    for name, rendered, level, new in (
            ("good", {"dim_count": counted, "notes": [], "operation_failures": []}, "ok", {}),
            ("short", {"dim_count": counted - 2, "notes": [], "operation_failures": []}, "warn", {"D005": 1}),
            ("opfail", {"dim_count": 1, "notes": [], "operation_failures": [failure]}, "fail", {"D005": 1, "D024": 1})):
        out = tmp_path / name
        out.mkdir()
        _write(out, [_make_item(out, "p", drawing_findings=check_drawing(plan, rendered))])
        rep = nbc.build_report(out, None, None, baseline=base)
        assert (_levels(rep), rep["baseline"]["new"]) == ({"p": level}, new), name


def test_oplog_paths_in_report(tmp_path, capsys):
    out = tmp_path / "o"
    out.mkdir()
    rec = _rec_with_findings(out, "shaft-a", [], ["center_marks: OpFailed: x"])
    (out / "shaft-a" / "oplog-drawing.json").write_text("[]", encoding="utf-8")
    rec["oplogs"] = {"drawing": "oplog-drawing.json"}
    rec2 = _make_item(out, "shaft-b")
    rec2["oplog_errors"] = {"part": "FileNotFoundError: x"}
    _write(out, [rec, rec2])
    rep = nbc.build_report(out, None, None)
    a = next(i for i in rep["items"] if i["id"] == "shaft-a")
    assert a["oplogs"] == {"drawing": "shaft-a/oplog-drawing.json"}
    assert nbc.main([str(out)]) == 0
    assert "原生操作日志（drawing）：shaft-a/oplog-drawing.json" in capsys.readouterr().out


def _native_batch():
    spec = importlib.util.spec_from_file_location("native_batch_win", ROOT / "scripts" / "win" / "native_batch.py")
    nb = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(nb)
    return nb


def test_native_batch_copies_oplog_only_for_problem_items(tmp_path):
    """只带回原生执行有问题的项的日志：再生警告/失败、依赖原生回读的规则结果（警告也算）、工程图规则报错；
    零件规格本身的规则报错、与原生无关的警告不带。"""
    nb = _native_batch()
    log = tmp_path / "w" / "P.regen.oplog.json"
    log.parent.mkdir()
    log.write_text("[1]", encoding="utf-8")

    def copied(body, tag):
        out = tmp_path / f"item{len(list(tmp_path.iterdir()))}"
        out.mkdir()
        rec: dict = {}
        nb.save_oplog({"regen": {"status": "ok", "warnings": [], "oplog": str(log)}, **body}, tag, out, rec)
        assert bool(rec) == bool(list(out.iterdir()))
        return rec.get("oplogs")

    def rules(*findings):
        return {"rules": {"findings": list(findings)}}

    assert copied(rules(), "part") is None  # 没问题：不复制
    assert copied(rules(R006), "part") is None  # 零件规格的规则报错：与原生执行无关
    assert copied(rules(D002), "drawing") is None  # 规格带来的警告
    assert copied(rules({"rule": "M001", "severity": "warning"}), "part") == {"part": "oplog-part.json"}  # 实测质量偏差
    assert copied(rules({"rule": "D005", "severity": "warning"}), "drawing") == {"drawing": "oplog-drawing.json"}  # 真机 D005 是警告
    assert copied(rules({"rule": "D001", "severity": "error"}), "drawing") == {"drawing": "oplog-drawing.json"}  # 工程图报错 = 失败
    assert copied({"regen": {"status": "warnings", "warnings": ["fillet: x"], "oplog": str(log)}}, "part") == {"part": "oplog-part.json"}
    assert copied({"regen": {"status": "ok", "oplog": None}, **rules(D024)}, "drawing") is None  # 模拟目标没有日志
    out = tmp_path / "gone"
    out.mkdir()
    rec: dict = {}
    nb.save_oplog({"regen": {"status": "errors", "oplog": str(tmp_path / "gone.json")}}, "failed", out, rec)  # 复制失败：只记录
    assert "failed" in rec["oplog_errors"] and "oplogs" not in rec


def _call_error(nb, hint):
    """工具报错的真实形状：CadError.to_dict() 经 MCP 返回，call() 把它的 repr 放进错误文字、原样挂在 body 上。"""
    body = CadError(NATIVE_ERROR, "SolidWorks build of P failed at op extrude", hint=hint, native_code="OpFailed: x").to_dict()
    return nb.CallError(f"cad_build_part: {body}", body)


def test_failed_oplog_path_from_error_hint():
    """失败项的日志路径取自 error.hint 原文：盘符路径、带空格/中文/引号的路径、网络路径都原样取出。"""
    nb = _native_batch()
    for path in (r"D:\cadmcp\workspaces\c-1\work\P.oplog.json", r"C:\Users\Zhang San\CAD 工作区\work\P.oplog.json",
                 r"\\nas\cad share\ws\P_DRW.oplog.json", r"D:\O'Brien\ws\P.regen.oplog.json", "/tmp/a b/P.oplog.json"):
        assert nb._failed_oplog(_call_error(nb, f"查看 {path}；把该文件发回开发组")) == path
        assert nb._failed_oplog(_call_error(nb, f"查看 {path}；再生失败的特征：['F1', 'F2']。已删除 a.oplog.json")) == path  # Creo
    assert nb._failed_oplog(_call_error(nb, "内部错误，已记录；可重试或回滚")) is None
    assert nb._failed_oplog(_call_error(nb, None)) is None
    assert nb._failed_oplog(nb.CallError("cad_build_part: [TextContent(...)]")) is None  # 没有结构化返回
    assert nb._failed_oplog(RuntimeError("查看 D:\\w\\P.oplog.json")) is None


class _FakeClient:
    """只够 run_item 用的 MCP 客户端：按工具名返回预先排好的结构化结果。"""

    def __init__(self, replies):
        self.replies = replies
        self.calls = []

    async def call_tool(self, tool, args):
        self.calls.append(tool)
        return SimpleNamespace(structured_content=self.replies[tool], is_error=False, content=[])


def test_run_item_brings_back_failed_oplog_and_retry_clears_it(tmp_path):
    """整项跑一遍（假 MCP 客户端）：建模报错 → 按错误提示把日志带回（工作区路径带空格）；
    重跑成功且没有原生问题 → 上一次留下的日志清掉，记录里不再有 oplogs。"""
    nb = _native_batch()
    work = tmp_path / "CAD 工作区" / "work"
    work.mkdir(parents=True)
    (work / "P.oplog.json").write_text('[{"op": "extrude", "ok": false}]', encoding="utf-8")
    out = tmp_path / "out" / "plate-a"
    unsupported = CadError("CAPABILITY_UNSUPPORTED", "no export").to_dict()
    failing = _FakeClient({"cad_build_part": CadError(NATIVE_ERROR, "SolidWorks build of P failed at op extrude",
                                                      hint=f"查看 {work / 'P.oplog.json'}；把该文件发回开发组").to_dict()})
    rec = anyio.run(nb.run_item, failing, {"id": "plate-a"}, {"name": "P"}, out, 30)
    assert rec["status"] == "error" and rec["oplogs"] == {"failed": "oplog-failed.json"}
    assert json.loads((out / "oplog-failed.json").read_text(encoding="utf-8"))[0]["op"] == "extrude"
    clean = {"ok": True, "name": "P", "regen": {"status": "ok", "errors": [], "warnings": [], "oplog": str(work / "P.oplog.json")},
             "rules": {"findings": [{"rule": "R006", "severity": "error", "message": "两孔重叠"}]}}
    drawing_log = work / "P_DRW.oplog.json"
    drawing_log.write_text("[]", encoding="utf-8")
    drawing = {"ok": True, "name": "P_DRW", "regen": {"status": "ok", "errors": [], "warnings": [], "oplog": str(drawing_log)},
               "rules": {"findings": [D002]}, "sheet": "A4", "dimensions": 3}
    passing = _FakeClient({"cad_build_part": clean, "cad_build_drawing": drawing, "cad_export": unsupported})
    rec = anyio.run(nb.run_item, passing, {"id": "plate-a"}, {"name": "P"}, out, 30)
    assert rec["status"] == "ok" and "oplogs" not in rec and "oplog_errors" not in rec
    assert not list(out.glob("oplog-*"))  # 上一次的 oplog-failed.json 不留给这一次
    assert passing.calls.count("cad_export") == 4 and set(rec["export_errors"]) == {"pdf", "dxf", "svg", "json"}
    # 真机出图缺尺寸（D005 只是警告、再生状态 ok）：日志也要带回
    short = {**drawing, "rules": {"findings": [D002, {"rule": "D005", "severity": "warning", "message": "图纸上尺寸 1 个，方案要求 3 个，请人工核对",
                                                     "missing_count": 2}]}}
    rec = anyio.run(nb.run_item, _FakeClient({"cad_build_part": clean, "cad_build_drawing": short, "cad_export": unsupported}),
                    {"id": "plate-a"}, {"name": "P"}, out, 30)
    assert rec["oplogs"] == {"drawing": "oplog-drawing.json"} and (out / "oplog-drawing.json").read_text(encoding="utf-8") == "[]"


@pytest.mark.parametrize("name", ["native_batch", "accept_commercial"])
def test_win_scripts_start_the_same_cadmcp(name, tmp_path):
    """MCP 客户端不传 PYTHONPATH：脚本自己补这一项，子进程才不会改用环境里装的另一份代码。"""
    import cadmcp
    from mcp.client.stdio import get_default_environment

    spec = importlib.util.spec_from_file_location(f"win_{name}", ROOT / "scripts" / "win" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    env = module.server_env()
    assert set(env) == {"PYTHONPATH"}
    done = subprocess.run([sys.executable, "-c", "import cadmcp; print(cadmcp.__file__)"], cwd=tmp_path,
                          env=get_default_environment() | env, capture_output=True, text=True, timeout=60)
    assert done.stdout.strip() == cadmcp.__file__, done.stderr


def test_every_win_client_passes_the_environment():
    for path in (ROOT / "scripts" / "win").glob("*.py"):
        for call in re.findall(r"StdioServerParameters\((?:[^()]|\([^()]*\))*\)", path.read_text(encoding="utf-8")):
            assert "env=" in call, (path.name, call)
