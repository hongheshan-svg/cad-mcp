"""检查真机批量出图的结果：把 Windows 节点跑完的输出目录（scripts/win/native_batch.py 的 --output）拷回开发机后用。

用法：uv run python scripts/native_batch_check.py <输出目录> [--batch 批次目录] [--json 报告.json]
          [--baseline 模拟目标输出目录] [--require pdf,dxf] [--strict] [--part-errors-fail] [--allow-unrun] [--limit-lines 20]
  --batch   批次目录（native_batch_make.py 打的）。缺省用输出目录 target.json 里记的清单；没记清单的旧输出按其中记的
            批次路径找，都找不到就只按结果记录检查并提示——这时发现不了“未跑”的项。
  --json    机器可读报告（汇总、按类型/模式分组、规则码统计、检查项统计、每项明细）。
  --baseline 基线：同一批次在模拟目标（mock）上跑出的输出目录。真机结果里与基线同一项完全相同的规则结果
            （按“规则码 + 来源 + 消息原文”比较，同一条出现几次抵消几次）算“基线已有”，不计入该项级别，
            只让真机新增的问题决定级别；报告里分开列“基线已有”和“真机新增”。
            只抵消由规格/出图规划决定的规则结果。原生执行的结果永不抵消，哪怕基线里有一模一样的一条：
            再生警告/失败，以及依赖原生回读的规则码（NATIVE_RULES：D005 尺寸未渲染、D024 原生操作失败、
            D011~D014、D016、D017、D019、D020、M001）。消息不做数字归一：同一规格的规则消息本来逐字相同，
            数字不同（缺 3 个 vs 缺 5 个、比例或处数不同）说明真机的规划或结果与模拟目标不一样，正是要看的。
            基线目录里缺该项、该项没跑成功、缺 spec/part/drawing.json 或规格与真机不同（不是同一批次）时，
            这一项不做抵消并提示。没给时行为不变。
            推荐流程：同一批次先在开发机用模拟目标跑一遍作基线
              uv run python scripts/win/native_batch.py --workspace W --batch 批次 --output 基线目录   （不带 --node-config）
            再在 Windows 真机跑同一批次，拷回后：
              uv run python scripts/native_batch_check.py 真机输出 --baseline 基线目录
  --require 目标答复“不支持”也必须有的原生导出格式（缺省：模拟目标无，真实目标 pdf；none = 都不强求）。
            其余格式目标支持才检查：模拟目标没有 pdf/dxf，真实目标没有 svg/json，Creo 没有 dxf。
  --part-errors-fail  零件规则报错也算失败（缺省只算警告：随机规格本身常有规则问题，不是出图失败）。
  --strict  有警告也算不通过。 --allow-unrun  有未跑的项不算不通过。
检查内容（逐项）：
  运行状态（ok/error/timeout/crash）、零件与工程图的再生状态（非关键原生操作失败只记在再生警告里，算警告）、
  规则结果（rules.findings，按规则码统计；D005 尺寸未渲染、D024 原生出图操作失败、D016/D017 等都在这里）、
  导出：目标支持的格式都要有且非空（PDF 能打开渲染、非空白，DXF 结构完整，SVG/JSON 可读），导出调用报错算失败、
  对照（规划取自 drawing.json，真实目标也有）：规划尺寸数 vs D005 报的原生缺失数、PDF 图幅/页数 vs 规划图幅/页数。
非关键原生操作（center_marks、fillet、chamfer、cosmetic_thread 等）失败只进再生警告、不产生 D024：算警告，
  汇总里单独计数（“非关键原生操作警告”，按操作名；Creo 的提示性警告没有操作名，归“其他”），排在检查项统计和规则码统计前面。
原生操作日志：native_batch.py 对有问题的项把日志复制进该项目录（oplog-*），问题项的报告里给出相对路径（oplogs）。
结果分级（一项取最重的，基线已有的问题不算）：ok / warn（只有警告）/ missing（该有的文件缺）/ fail（运行失败、规则报错、原生操作或导出失败）
  / notrun（批次里有、结果里没有）。
退出码：有 fail / missing（以及未跑，除非 --allow-unrun）退出 1；--strict 时 warn 也退出 1；输出目录不可用或没有任何项退出 2。"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

LEVELS = ("ok", "warn", "missing", "fail", "notrun")  # 由轻到重
RANK = {lv: n for n, lv in enumerate(LEVELS)}
EXPORTS = ("pdf", "dxf", "svg", "json")  # pdf/dxf：CAD 原生导出；svg/json：模拟目标的预览与规划
# 依赖原生执行/回读的规则码：说的是“原生图纸/模型与规划不符”，只有真机上才有意义，永不与基线抵消。
#   D005 尺寸未渲染、D011/D012 明细表与序号、D013/D014 切割清单与焊缝符号、D016 剖视图未生成、D017 孔表、
#   D019 精度符号退回注释、D020 修订表、D024 原生出图操作失败（detailing.check_drawing 里取 rendered 的分支）；
#   M001 CAD 实测质量偏差（gateway）。新增依赖原生回读的规则时加进来，scripts/win/native_batch.py 里同名集合一起改。
#   （D009/D022 是模拟目标预览算出的排布问题，真机不报，不在此列。）
NATIVE_RULES = frozenset({"D005", "D011", "D012", "D013", "D014", "D016", "D017", "D019", "D020", "D024", "M001"})
_OP_NAME = re.compile(r"\s*([A-Za-z_][\w.]*)\s*(?=[:：]|失败)")  # SW “op: 错误”；Creo “tk.x.y 失败（…）：错误”


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_results(path: Path) -> dict[str, dict]:
    """results.jsonl：同一项多条记录（--retry-failed 重跑）时以最后一条为准。"""
    out: dict[str, dict] = {}
    if not path.is_file():
        return out
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            print(f"警告：results.jsonl 第 {n} 行不是合法 JSON，已跳过", file=sys.stderr)
            continue
        if isinstance(rec, dict) and "id" in rec:
            out[rec["id"]] = rec
    return out


def manifest_items(batch: Path | None, target: dict) -> list[dict] | None:
    """批次清单：--batch 指定的 > 输出目录里记的 > 输出目录记的批次路径（同一台机器，或仓库内的相对路径）。找不到返回 None。"""
    if batch is not None:
        return load_json(batch / "manifest.json")["items"]
    if isinstance(target.get("items"), list):
        return target["items"]
    recorded = target.get("batch") or ""
    for path in (Path(recorded), ROOT / recorded.replace("\\", "/")) if recorded else ():
        if (path / "manifest.json").is_file():
            return load_json(path / "manifest.json")["items"]
    return None


class Item:
    def __init__(self, item_id: str, meta: dict):
        self.id = item_id
        self.meta = meta
        self.problems: list[dict] = []
        self.info: dict = {}

    def add(self, level: str, code: str, message: str, **extra):
        self.problems.append({"level": level, "code": code, "message": message, **extra})

    @property
    def level(self) -> str:
        """基线已有的问题（baseline=True）不计入级别。"""
        return max((p["level"] for p in self.problems if not p.get("baseline")), key=RANK.__getitem__, default="ok")

    @property
    def group(self) -> str:
        kind = self.meta.get("kind", "?")
        mode = self.meta.get("mode")
        return f"{kind}/{mode.lower()}" if mode else kind

    def to_dict(self) -> dict:
        return {"id": self.id, "level": self.level, "kind": self.meta.get("kind"), "mode": self.meta.get("mode"),
                "source": self.meta.get("source"), "problems": self.problems, **self.info}


def regen_op(note) -> str:
    """再生警告里的原生操作名；没有操作名的提示性警告（Creo 的模板/扩展说明等）归“其他”。"""
    m = _OP_NAME.match(str(note))
    return m.group(1) if m else "其他"


def baseline_key(p: dict) -> tuple | None:
    """可与基线抵消的问题的比较键：只有不依赖原生回读的规则结果，按消息原文比（不归一数字）；其余返回 None。"""
    if p.get("rule") and p["code"] not in NATIVE_RULES:
        return p["code"], p.get("src"), p["message"]
    return None


def baseline_signature(base: Path, out_dir: Path, item_id: str, results: dict[str, dict]) -> tuple[Counter | None, str]:
    """基线里这一项的比较键计数；基线缺项/没跑成功/缺文件/规格不同返回 (None, 原因)。"""
    rec = results.get(item_id)
    if rec is None:
        return None, "基线里没有这一项（未跑）"
    if rec.get("status") != "ok":
        return None, f"基线这一项运行未成功（{rec.get('status')}）"
    try:
        same_spec = load_json(base / item_id / "spec.json") == load_json(out_dir / item_id / "spec.json")
    except (OSError, ValueError):
        return None, "基线或真机缺少 spec.json，无法确认是同一规格"
    if not same_spec:
        return None, "基线这一项的规格与真机不同（不是同一批次）"
    scratch = Item(item_id, {})
    counters = {"rules": defaultdict(Counter), "rule_items": defaultdict(set), "ops": Counter()}
    for src in ("part", "drawing"):
        try:
            body = load_json(base / item_id / f"{src}.json")
        except (OSError, ValueError):
            return None, f"基线缺少或无法解析 {src}.json"
        _findings(scratch, src, body, counters, "warn")
    return Counter(k for p in scratch.problems if (k := baseline_key(p)) is not None), ""


def apply_baseline(item: Item, sig: Counter) -> None:
    """用基线抵消这一项的问题：基线里有同一条的标 baseline=True（基线有几条抵消几条）。"""
    for p in item.problems:
        k = baseline_key(p)
        if k is not None and sig[k] > 0:
            sig[k] -= 1
            p["baseline"] = True


def _nonempty(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def check_export_file(fmt: str, path: Path, plan_sheet: tuple[float, float] | None, pages_expected: int | None) -> tuple[list, dict]:
    """返回 (问题列表[(级别, 码, 说明)], 信息)。"""
    problems: list[tuple[str, str, str]] = []
    info: dict = {}
    if fmt == "pdf":
        from cadmcp.pdf_delivery import SHEET_TOLERANCE_MM, has_pdf_signature, inspect_native_drawing_pdf
        if not has_pdf_signature(path):
            return [("fail", "PDF_BAD", "export.pdf 不是有效的 PDF 文件（无 %PDF- 头或为空）")], info
        try:
            got = inspect_native_drawing_pdf(path, None)
        except ValueError as exc:
            return [("fail", "PDF_BAD", str(exc)[:300])], info
        info = {"pdf_pages": got["page_count"], "pdf_sheets_mm": [s["size_mm"] for s in got["sheets"]]}
        if pages_expected and got["page_count"] != pages_expected:
            problems.append(("warn", "PDF_PAGES", f"PDF {got['page_count']} 页，规划 {pages_expected} 页"))
        if plan_sheet:
            first = got["sheets"][0]["size_mm"]  # 横竖放不计：两边各自排序后比
            same = all(abs(a - b) <= SHEET_TOLERANCE_MM for a, b in zip(sorted(first), sorted(plan_sheet), strict=True))
            if not same:
                problems.append(("warn", "PDF_SHEET", f"PDF 首页 {first[0]:g}×{first[1]:g} mm，规划图幅 "
                                                       f"{plan_sheet[0]:g}×{plan_sheet[1]:g} mm"))
    elif fmt == "dxf":
        from cadmcp.adapters.dxf import read_ascii_dxf
        try:
            _, entities = read_ascii_dxf(path)
        except ValueError as exc:
            return [("fail", "DXF_BAD", f"export.dxf 结构不完整：{exc}")], info
        info = {"dxf_entities": len(entities)}
        if not entities:
            problems.append(("warn", "DXF_EMPTY", "export.dxf 的模型空间没有图元（空图，或导出到了图纸空间）"))
    elif fmt == "svg":
        if b"<svg" not in path.read_bytes()[:4096]:
            problems.append(("fail", "SVG_BAD", "export.svg 不是 SVG"))
    elif fmt == "json":
        try:
            load_json(path)
        except ValueError as exc:
            problems.append(("fail", "JSON_BAD", f"export.json 无法解析：{exc}"))
    return problems, info


def _findings(item: Item, src: str, body: dict, counters: dict, error_level: str):
    """工具返回（src = part / drawing）里的再生状态与规则结果 → 问题；规则报错记成 error_level。"""
    label = "零件：" if src == "part" else ""
    regen = body.get("regen") or {}
    if regen.get("status") == "errors":
        item.add("fail", "REGEN", f"{label}再生失败：{(regen.get('errors') or ['?'])[:2]}"[:300], src=src)
    elif regen.get("status") == "warnings":
        notes = regen.get("warnings") or ["?"]
        item.add("warn", "REGEN", f"{label}再生有 {len(notes)} 条警告（非关键原生操作失败等）：{notes[:2]}"[:300],
                 src=src, warnings=notes)
    for f in (body.get("rules") or {}).get("findings", []):
        code = f.get("rule", "?")
        counters["rules"][code][f.get("severity", "?")] += 1
        counters["rule_items"][code].add(item.id)
        if f.get("severity") not in ("error", "warning"):
            continue  # info 只计数
        item.add(error_level if f["severity"] == "error" else "warn", code, f"{label}{f.get('message', '')}"[:300],
                 src=src, rule=True)
        if code == "D024":
            op = f.get("native_operation") or {}
            counters["ops"][str(op.get("op", "?"))] += 1
            item.info.setdefault("native_op_failures", []).append(
                {k: op.get(k) for k in ("op", "view", "ref", "label", "error") if k in op})
        elif code == "D005" and "missing_count" in f:
            item.info["native_dims_missing"] = f["missing_count"]


def check_item(item_id: str, meta: dict, rec: dict | None, out_dir: Path, require: tuple[str, ...], counters: dict,
               part_errors_fail: bool = False) -> Item:
    from cadmcp.detailing import SHEETS
    from cadmcp.errors import CAPABILITY_UNSUPPORTED

    item = Item(item_id, meta)
    if rec is None:
        item.add("notrun", "NOT_RUN", "批次里有这一项，结果里没有记录")
        return item
    item.info["seconds"] = rec.get("seconds")
    if rec.get("oplogs"):  # 原生操作日志（有问题的项由 native_batch.py 复制进项目录）
        item.info["oplogs"] = {k: f"{item_id}/{v}" for k, v in rec["oplogs"].items()}
    if rec.get("oplog_errors"):
        item.info["oplog_errors"] = rec["oplog_errors"]
    if rec.get("status") != "ok":
        item.add("fail", f"RUN_{str(rec.get('status')).upper()}", (rec.get("error") or "")[-300:] or "运行未成功")
        return item
    d = out_dir / item_id
    bodies: dict[str, dict] = {}
    for name in ("spec", "part", "drawing"):
        p = d / f"{name}.json"
        if not _nonempty(p):
            item.add("missing", "FILE_MISSING", f"缺少 {name}.json")
            continue
        try:
            bodies[name] = load_json(p)
        except ValueError as exc:
            item.add("fail", "JSON_BAD", f"{name}.json 无法解析：{exc}")
    if "part" in bodies:
        _findings(item, "part", bodies["part"], counters, "fail" if part_errors_fail else "warn")
    drawing = bodies.get("drawing") or {}
    if drawing:
        _findings(item, "drawing", drawing, counters, "fail")
        if drawing.get("dimensions") is not None:
            item.info["planned_dims"] = drawing["dimensions"]
    plan_sheet = SHEETS.get(drawing.get("sheet"))
    pages_expected = 1 + len(drawing.get("preview_pages") or []) if drawing else None  # preview_pages 只列续页

    files = rec.get("files") or {}
    errors = rec.get("export_errors") or {}
    exports = item.info["exports"] = {}
    for fmt in EXPORTS:
        if fmt not in files:
            err = errors.get(fmt)
            unsupported = err is not None and CAPABILITY_UNSUPPORTED in err
            if unsupported and fmt not in require:
                exports[fmt] = "unsupported"  # 目标没有这种导出，不算问题
            elif err is None or unsupported:
                exports[fmt] = "unsupported" if unsupported else "absent"
                item.add("missing", "EXPORT_MISSING", f"没有 {fmt} 导出：" + ("目标答复不支持，但这种格式必须有" if unsupported
                                                                        else "结果记录里没有"))
            else:
                exports[fmt] = "error"
                item.add("fail", "EXPORT_ERROR", f"导出 {fmt} 失败：{err[:200]}")
            continue
        path = d / files[fmt]
        if not _nonempty(path):
            exports[fmt] = "empty" if path.is_file() else "absent"
            item.add("missing", "EXPORT_MISSING", f"{fmt} 导出文件{'为空' if path.is_file() else '不存在'}：{path.name}")
            continue
        exports[fmt] = "ok"
        probs, info = check_export_file(fmt, path, plan_sheet, pages_expected)
        item.info.update(info)
        for level, code, msg in probs:
            item.add(level, code, msg)
            if level == "fail":
                exports[fmt] = "bad"
    return item


def build_report(out_dir: Path, batch: Path | None, require: tuple[str, ...] | None, part_errors_fail: bool = False,
                 baseline: Path | None = None) -> dict:
    results = read_results(out_dir / "results.jsonl")
    target = load_json(out_dir / "target.json") if (out_dir / "target.json").is_file() else {}
    listed = manifest_items(batch, target)
    metas = {it["id"]: it for it in listed or ()}
    ids = list(metas) + [i for i in results if i not in metas]
    if require is None:
        require = () if (target.get("target") or {}).get("adapter") == "mock" else ("pdf",)
    counters = {"rules": defaultdict(Counter), "rule_items": defaultdict(set), "ops": Counter()}
    items = [check_item(i, metas.get(i, {"kind": "?", "source": "not-in-manifest"}), results.get(i), out_dir, require, counters, part_errors_fail)
             for i in ids]
    base_info = None
    if baseline is not None:
        base_results = read_results(baseline / "results.jsonl")
        base_info = {"dir": str(baseline), "compared": 0, "no_baseline": {}, "cancelled": Counter(), "new": Counter()}
        for it in items:
            if results.get(it.id) is None or results[it.id].get("status") != "ok":
                continue  # 真机这一项没跑成功：没有规则结果可抵消
            sig, why = baseline_signature(baseline, out_dir, it.id, base_results)
            if sig is None:
                base_info["no_baseline"][it.id] = why
                it.info["baseline"] = why
                continue
            base_info["compared"] += 1
            apply_baseline(it, sig)
            for p in it.problems:  # 真机新增：对照过的项里没被抵消的规则结果和再生问题
                if p.get("baseline"):
                    base_info["cancelled"][p["code"]] += 1
                elif p.get("rule") or p["code"] == "REGEN":
                    base_info["new"][p["code"]] += 1
    regen_ops: Counter = Counter()  # 非关键原生操作（只进再生警告、不产生 D024）：按操作名计数；不与基线抵消
    regen_items = set()
    for it in items:
        for p in it.problems:
            if p["code"] == "REGEN" and p["level"] == "warn":
                regen_items.add(it.id)
                regen_ops.update(regen_op(note) for note in p["warnings"])
    checks: dict[str, Counter] = defaultdict(Counter)  # 规则以外的检查项：码 → 级别 → 涉及项数
    groups: dict[str, dict] = {}
    for it in items:
        if listed is not None and it.id not in metas:
            it.add("warn", "NOT_IN_MANIFEST", "结果里有、批次清单里没有的项")
        for code, level in {(p["code"], p["level"]) for p in it.problems if not p.get("rule") and not p.get("baseline")}:
            checks[code][level] += 1
        g = groups.setdefault(it.group, {"total": 0, **{lv: 0 for lv in LEVELS}})
        g["total"] += 1
        g[it.level] += 1
    by_level = Counter(i.level for i in items)
    secs = [(i.info["seconds"], i.id) for i in items if isinstance(i.info.get("seconds"), (int, float))]
    return {
        "output": str(out_dir), "batch": str(batch) if batch else None, "manifest_found": listed is not None,
        "target": target.get("target"),
        "require_exports": list(require), "total": len(items), "by_level": {lv: by_level.get(lv, 0) for lv in LEVELS},
        "groups": dict(sorted(groups.items())),
        "regen_warnings": {"items": len(regen_items), "notes": sum(regen_ops.values()), "by_op": dict(regen_ops.most_common())},
        "baseline": None if base_info is None else {
            **base_info, "cancelled": dict(base_info["cancelled"]), "new": dict(base_info["new"])},
        "rules": {c: {"error": v.get("error", 0), "warning": v.get("warning", 0), "items": len(counters["rule_items"][c])}
                  for c, v in sorted(counters["rules"].items())},
        "checks": {c: dict(v) for c, v in sorted(checks.items())},
        "native_op_failures": dict(counters["ops"].most_common()),
        "dims": {"planned": sum(i.info.get("planned_dims", 0) for i in items),
                 "native_missing": sum(i.info.get("native_dims_missing", 0) for i in items),
                 "items_with_missing": sum(1 for i in items if i.info.get("native_dims_missing"))},
        "seconds": {"total": round(sum(s for s, _ in secs), 1), "max": max(secs, default=(0, ""))[0],
                    "slowest": [{"id": i, "seconds": s} for s, i in sorted(secs, reverse=True)[:3]]},
        "items": [i.to_dict() for i in items],
    }


def print_summary(rep: dict, lines: int) -> None:
    t = rep["target"] or {}
    print(f"批次结果：{rep['output']}")
    print(f"目标：{t.get('id', '?')}（{t.get('adapter', '?')}）  必须有的导出：{','.join(rep['require_exports']) or '无'}（其余格式目标支持才检查）")
    if not rep["manifest_found"]:
        print("注意：没找到批次清单，只按结果记录检查，发现不了未跑的项（用 --batch 指定批次目录）")
    lv = rep["by_level"]
    print(f"共 {rep['total']} 项：成功 {lv['ok']}，警告 {lv['warn']}，失败 {lv['fail']}，缺项 {lv['missing']}，未跑 {lv['notrun']}")
    b = rep.get("baseline")
    if b:
        print(f"基线：{b['dir']}，对照 {b['compared']} 项；基线已有（不计级别）：" + (
            "，".join(f"{c}×{n}" for c, n in b["cancelled"].items()) or "无") + "；真机新增（按问题条数）：" + (
            "，".join(f"{c}×{n}" for c, n in b["new"].items()) or "无"))
        if b["no_baseline"]:
            shown = list(b["no_baseline"].items())[:5]
            print(f"  基线缺项、没跑成功或规格不同，这 {len(b['no_baseline'])} 项没有抵消：" + "；".join(f"{i}（{w}）" for i, w in shown)
                  + ("…" if len(b["no_baseline"]) > 5 else ""))
    print("\n按类型/模式：")
    for g, v in rep["groups"].items():
        print(f"  {g:<18} {v['total']:>3} 项  成功 {v['ok']} 警告 {v['warn']} 失败 {v['fail']} 缺项 {v['missing']} 未跑 {v['notrun']}")
    rw = rep["regen_warnings"]
    if rw["notes"]:
        print(f"\n非关键原生操作警告（只进再生警告，不算失败；{rw['items']} 项 {rw['notes']} 条）按操作："
              + "，".join(f"{k}×{v}" for k, v in rw["by_op"].items()))
    if rep["checks"]:
        print("\n检查项统计（运行、再生、导出文件；涉及项数）：")
        for c, v in rep["checks"].items():
            print(f"  {c}  " + "  ".join(f"{level} {n}" for level, n in v.items()))
    if rep["rules"]:
        print("\n规则码统计（报错/警告/涉及项数）：")
        for c, v in rep["rules"].items():
            print(f"  {c}  error {v['error']}  warning {v['warning']}  {v['items']} 项")
    d = rep["dims"]
    if d["planned"]:
        print(f"\n尺寸：规划 {d['planned']} 个，D005 报原生缺失 {d['native_missing']} 个（{d['items_with_missing']} 项）")
    if rep["native_op_failures"]:
        print("原生出图操作失败（D024）按操作：" + "，".join(f"{k}×{v}" for k, v in rep["native_op_failures"].items()))
    s = rep["seconds"]
    if s["slowest"]:
        print(f"耗时：合计 {s['total']}s，最慢 " + "，".join(f"{x['id']} {x['seconds']}s" for x in s["slowest"]))
    bad = [i for i in rep["items"] if i["level"] != "ok"]
    if bad:
        print(f"\n有问题的项（{len(bad)}）：")
        for i in sorted(bad, key=lambda x: -RANK[x["level"]])[:lines]:
            # 同级里先列检查项（运行、再生、导出），再列工程图规则，零件规则最后
            top = sorted((p for p in i["problems"] if p["level"] == i["level"] and not p.get("baseline")),
                         key=lambda p: (bool(p.get("rule")), p.get("src") == "part"))[:2]
            print(f"  [{i['level']}] {i['id']}")
            for p in top:
                print(f"      {p['code']}: {p['message'][:140]}")
            for tag, path in (i.get("oplogs") or {}).items():
                print(f"      原生操作日志（{tag}）：{path}")
            for tag, err in (i.get("oplog_errors") or {}).items():
                print(f"      原生操作日志（{tag}）复制失败：{err[:100]}")
        if len(bad) > lines:
            print(f"  …另有 {len(bad) - lines} 项见 --json 报告")


def exit_code(rep: dict, strict: bool, allow_unrun: bool) -> int:
    lv = rep["by_level"]
    if not rep["total"]:
        return 2
    if lv["fail"] or lv["missing"] or (lv["notrun"] and not allow_unrun) or (strict and lv["warn"]):
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("output", type=Path, help="native_batch.py 的输出目录（含 results.jsonl）")
    ap.add_argument("--batch", type=Path, help="批次目录（缺省用输出目录 target.json 里记的清单）")
    ap.add_argument("--json", type=Path, dest="json_out", help="写机器可读报告")
    ap.add_argument("--baseline", type=Path, help="基线：同一批次在模拟目标上跑出的输出目录；与基线完全相同的规则结果不计入级别（原生执行的结果不抵消）")
    ap.add_argument("--require", help="目标答复不支持也必须有的原生导出格式，逗号分隔；none = 都不强求（缺省：模拟目标无，真实目标 pdf）")
    ap.add_argument("--part-errors-fail", action="store_true", help="零件规则（R/G/S/C 类）报错也算失败（缺省只算警告，工程图规则 D 类报错始终算失败）")
    ap.add_argument("--strict", action="store_true", help="警告也算不通过")
    ap.add_argument("--allow-unrun", action="store_true", help="未跑的项不算不通过")
    ap.add_argument("--limit-lines", type=int, default=20, help="终端最多列几个问题项")
    a = ap.parse_args(argv)
    if not (a.output / "results.jsonl").is_file():
        print(f"{a.output} 里没有 results.jsonl，不是 native_batch.py 的输出目录", file=sys.stderr)
        return 2
    if a.batch is not None and not (a.batch / "manifest.json").is_file():
        print(f"{a.batch} 里没有 manifest.json，不是批次目录", file=sys.stderr)
        return 2
    if a.baseline is not None and not (a.baseline / "results.jsonl").is_file():
        print(f"{a.baseline} 里没有 results.jsonl，不是 native_batch.py 的输出目录（--baseline）", file=sys.stderr)
        return 2
    require = None if a.require is None else tuple(x for x in a.require.split(",") if x and x != "none")
    rep = build_report(a.output, a.batch, require, a.part_errors_fail, a.baseline)
    print_summary(rep, a.limit_lines)
    if not rep["total"]:
        print("结果记录和批次清单里都没有任何项", file=sys.stderr)
    if a.json_out:
        a.json_out.parent.mkdir(parents=True, exist_ok=True)
        a.json_out.write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\n报告 → {a.json_out}")
    return exit_code(rep, a.strict, a.allow_unrun)


if __name__ == "__main__":
    raise SystemExit(main())
