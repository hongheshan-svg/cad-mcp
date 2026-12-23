"""真实项目盲测：只给 AI 产品 STEP 和工艺表，设计完成并锁定后才解封工程师的原设计做对比。步骤见 docs/BLIND_TEST.md。

  uv run python scripts/blind_test.py prepare <项目文件夹>        按清单把资料分成“可给 AI 的输入”和“封存的答案”
  uv run python scripts/blind_test.py confirm <盲测目录>          确认输入里没有带入答案
  uv run python scripts/blind_test.py lock <盲测目录> --design <设计项目目录> [--release <发布目录>]
  uv run python scripts/blind_test.py score <盲测目录>            校验锁定后解封对比，生成逐项评分表
  uv run python scripts/blind_test.py report <盲测目录>           按工程师填好的评分表出汇总

盲测目录放在仓库外，内容只留在本机。封存不是安全边界：本脚本不让 CadMCP 服务读到答案（可用 --node-config 核对），
但管不住 AI 客户端自带的读文件、终端工具，盲测时须另行关闭或限制。
程序只给“一致 / 有差异 / 无法自动判断”的初判，“能直接用”只能由工程师填。
退出码：0 完成，1 拒绝或失败，2 有待人工处理的事项。
"""
from __future__ import annotations

import argparse
import csv
import fnmatch
import hashlib
import json
import posixpath
import re
import shutil
import sys
import unicodedata
import zipfile
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cadmcp.design import workbook
from cadmcp.design.inputs import sha256
from cadmcp.errors import CadError
from cadmcp.policy import Policy

MANIFEST = "blind.yaml"
STATE, SEALED, LOCK = "blind.json", "sealed.json", "lock.json"
INPUTS = "ai_inputs"
SHEET = "评分表.csv"
PRIVATE_NOTE = "内部资料：含项目信息，只留在本机，不得提交进任何代码仓库。"

PRODUCT_TYPES = {".step", ".stp"}
PROCESS_TYPES = {".xlsx", ".xlsm", ".xls", ".pptx", ".txt", ".md"}
ANSWER_GROUPS = ("drawings", "models", "bom", "summary", "other")

VERDICTS = ("能直接用", "要修改", "做不了")
REASONS = ("缺模板", "缺外购件", "尺寸错", "强度没校核", "图面问题", "输入不足", "方案不合理", "其他")
COLUMNS = ("编号", "类别", "项目", "工程师原设计", "AI设计", "程序初判", "依据", "评定", "原因分类", "修改工时h", "备注")
SAME, DIFFERENT, UNKNOWN = "一致", "有差异", "无法自动判断"

BOM_ALIASES = {
    "name": ("名称", "零件名称", "品名", "物料名称", "name"),
    "spec": ("规格", "规格型号", "型号", "型号规格", "spec"),
    "qty": ("总数", "总数量", "数量", "用量", "qty"),
    "kind": ("属性", "物料属性", "类别", "类型", "kind"),
    "unit": ("单位", "计量单位", "unit"),
}
KINDS = {"自制": ("自制", "加工", "机加", "钣金", "外协", "焊接"), "外购": ("外购", "采购"), "标准件": ("标准",)}


class Refused(Exception):
    pass


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refused(f"读不了 {path.name}：{exc}") from None


def write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def inside(path: Path, roots: list[Path]) -> bool:
    return any(path == r or r in path.parents for r in roots)


def outside_git(path: Path) -> Path:
    """盲测目录含项目资料：拒绝写进仓库或任何 git 工作区。"""
    path = path.resolve()
    for folder in (path, *path.parents):
        if (folder / ".git").exists() or folder == ROOT:
            raise Refused(f"拒绝写进 git 工作区：{path}（{folder} 是工作区）。用 --output 指定仓库外的目录")
    return path


def blind_dir(path: Path) -> tuple[Path, dict[str, Any]]:
    root = outside_git(path)
    if not (root / STATE).is_file():
        raise Refused(f"{root} 不是盲测目录（没有 {STATE}），先运行 prepare")
    return root, read_json(root / STATE)


def tree(folder: Path) -> list[Path]:
    """目录下的文件和链接；不进入链接指向的目录。"""
    out = []
    for item in sorted(folder.iterdir()):
        if item.is_dir() and not item.is_symlink():
            out += tree(item)
        else:
            out.append(item)
    return out


def file_row(path: Path, base: Path) -> dict[str, Any]:
    name = path.relative_to(base).as_posix()
    if path.is_symlink():  # 链接不跟随，只记名字
        return {"file": name, "link": True, "size": None, "sha256": None}
    return {"file": name, "size": path.stat().st_size, "sha256": sha256(path)}


# ---------------- 清单和输入 ----------------
def as_list(value: Any, where: str) -> list[str]:
    value = [] if value is None else [value] if isinstance(value, str) else value
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise Refused(f"清单 {where} 须为文件名或文件名列表")
    return [v.replace("\\", "/") for v in value]


def load_manifest(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise Refused(f"读不了清单 {path}：{exc}") from None
    if not isinstance(data, dict) or not isinstance(data.get("inputs"), dict):
        raise Refused("清单须有 inputs（product、process）")
    if unknown := set(data) - {"inputs", "answers"} | set(data["inputs"]) - {"product", "process"}:
        raise Refused(f"清单里有不认识的项：{sorted(unknown)}")
    answers = data.get("answers") or {}
    if not isinstance(answers, dict) or set(answers) - set(ANSWER_GROUPS):
        raise Refused(f"清单 answers 只能含 {'、'.join(ANSWER_GROUPS)}")
    out = {"inputs": {k: as_list(data["inputs"].get(k), f"inputs.{k}") for k in ("product", "process")},
           "answers": {k: as_list(answers.get(k), f"answers.{k}") for k in ANSWER_GROUPS}}
    if not out["inputs"]["product"] or not out["inputs"]["process"]:
        raise Refused("inputs.product 和 inputs.process 都要至少一个文件")
    return out


def select_inputs(project: Path, manifest: dict[str, Any]) -> list[tuple[str, Path]]:
    """输入只认清单里逐个写明的文件，不接受通配符。"""
    chosen = []
    for role, types in (("product", PRODUCT_TYPES), ("process", PROCESS_TYPES)):
        for name in manifest["inputs"][role]:
            path = project / name
            if not path.is_file():
                raise Refused(f"输入文件不存在（输入须逐个写文件名，不能用通配符）：{name}")
            if path.is_symlink() or not inside(path.resolve(), [project]):
                raise Refused(f"输入不能是链接或项目文件夹以外的文件：{name}")
            if path.suffix.casefold() not in types:
                raise Refused(f"{name}：{role} 只支持 {' '.join(sorted(types))}，先另存为支持的格式")
            chosen.append((role, path.resolve()))
    if len({p.name.casefold() for _, p in chosen}) != len(chosen):
        raise Refused("输入里有重名文件")
    return chosen


def answer_group(name: str, manifest: dict[str, Any]) -> str:
    for group in ANSWER_GROUPS:
        for pattern in manifest["answers"][group]:
            if name == pattern or fnmatch.fnmatchcase(name, pattern):
                return group
    return "unlisted"


# ---------------- 输入里带没带答案 ----------------
def zip_findings(path: Path) -> tuple[list[str], list[str]]:
    """Office 文件里的嵌入内容，以及其中的文字（用来查是否提到封存文件）。"""
    found: list[str] = []
    texts: list[str] = []
    marks = (("/media/", "嵌入图片"), ("/embeddings/", "嵌入附件"), ("/externallinks/", "外部链接"),
             ("comments", "批注"), ("/drawings/drawing", "图示/图片框"), ("vbaproject", "宏"),
             ("/notesslides/", "备注页"), ("customxml/", "自定义数据"))
    with zipfile.ZipFile(path) as archive:
        total = 0
        for info in archive.infolist():
            low = "/" + info.filename.casefold()
            for mark, label in marks:
                if mark in low and "/_rels/" not in low:
                    found.append(f"{label}：{posixpath.basename(info.filename)}（{info.file_size} 字节）")
                    break
            if low.endswith((".xml", ".rels")):
                total += info.file_size
                if total > 64 << 20:
                    found.append("内容过大，没有查完")
                    break
                text = archive.read(info).decode("utf-8", errors="replace")
                texts.append(text)
                if low.endswith("workbook.xml"):
                    found += [f"隐藏工作表：{m}" for m in
                              re.findall(r'<(?:\w+:)?sheet [^>]*name="([^"]*)"[^>]*state="(?:hidden|veryHidden)"', text)]
                if low.endswith(".rels"):
                    found += [f"指向外部的链接：{m}" for m in
                              re.findall(r'Target="([^"]*)"[^>]*TargetMode="External"', text)]
                if re.search(r'<(?:\w+:)?(?:row|col) [^>]*hidden="(?:1|true)"', text):
                    found.append(f"有隐藏的行或列：{posixpath.basename(info.filename)}")
    return found, texts


def check_input(role: str, path: Path, sealed: list[dict[str, Any]]) -> list[str]:
    found: list[str] = []
    texts: list[str] = []
    suffix = path.suffix.casefold()
    if suffix in (".xlsx", ".xlsm", ".pptx"):
        try:
            found, texts = zip_findings(path)
        except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError) as exc:
            found = [f"打不开，没有检查：{exc}"]
    elif suffix == ".xls":
        found = ["旧版 .xls 查不了嵌入内容和隐藏表，请人工打开检查，或另存为 .xlsx"]
    else:
        raw = path.read_bytes()
        texts = [raw.decode("utf-8", errors="replace"), raw.decode("gb18030", errors="replace")]
    if role == "product":
        solids = sum(t.count("MANIFOLD_SOLID_BREP(") for t in texts[:1])
        parts = sum(len(re.findall(r"\bPRODUCT\s*\(", t)) for t in texts[:1])
        if parts > 1 or solids > 1:
            found.append(f"产品 STEP 里有 {parts} 个零件名、{solids} 个实体，确认没有夹具或设备混在里面")
    digest = sha256(path)
    blob = unicodedata.normalize("NFKC", "\n".join(texts)).casefold()
    for row in sealed:
        if row["sha256"] == digest:
            found.append(f"与封存文件内容完全相同：{row['file']}")
        stem = unicodedata.normalize("NFKC", Path(row["file"]).stem).casefold()
        if len(stem) >= 4 and stem in blob:
            found.append(f"内容里提到了封存文件名：{Path(row['file']).stem}")
    return list(dict.fromkeys(found))


def check_read_scope(node: Path, root: Path, project: Path) -> None:
    """节点配置允许 CadMCP 读的范围里，不能有项目资料和盲测目录里除 ai_inputs 外的内容。"""
    cfg = yaml.safe_load(node.read_text(encoding="utf-8-sig")) or {}
    policy = Policy.load(cfg.get("policy"), cfg.get("workspace_root"))
    for allowed in [*policy.read_allow, policy.workspace_root, policy.release_root]:
        allowed = Path(allowed).resolve()
        for secret, label in ((project, "项目资料文件夹"), (root, "盲测目录")):
            overlap = inside(secret, [allowed]) or inside(allowed, [secret]) and not inside(allowed, [root / INPUTS])
            if overlap:
                raise Refused(f"节点配置允许读取 {allowed}，会读到{label}。把 read_allow 改为只含 {root / INPUTS}")


def confirm_findings(root: Path, state: dict[str, Any], pause: Callable[[str], str]) -> int:
    findings = state["findings"]
    if findings:
        print("\n输入里有可能带入答案的内容，请打开原文件逐项核对：")
        for row in findings:
            print(f"  [{row['file']}] {row['finding']}")
        try:
            answer = pause("以上内容都不含答案就输入 y；否则回车退出，清理输入后重新 prepare：")
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if answer.strip().casefold() != "y":
            print(f"尚未确认。核对后运行：confirm {root}")
            return 2
    state.update(confirmed=True, confirmed_at=now())
    write_json(root / STATE, state)
    return 0


# ---------------- prepare ----------------
def prepare(args: argparse.Namespace, pause: Callable[[str], str]) -> int:
    project = args.project.resolve()
    manifest_path = (args.manifest or project / MANIFEST).resolve()
    if not project.is_dir():
        raise Refused(f"没有项目文件夹 {project}")
    manifest = load_manifest(manifest_path)
    root = outside_git(args.output or Path.home() / "cadmcp" / "blind" / datetime.now().strftime("%Y%m%d%H%M%S"))
    if inside(root, [project]) or inside(project, [root]):
        raise Refused("盲测目录和项目文件夹不能互相包含")
    if root.exists() and any(root.iterdir()):
        raise Refused(f"{root} 不是空目录，换一个 --output")

    inputs = select_inputs(project, manifest)
    taken = {p for _, p in inputs}
    sealed = []
    for path in tree(project):
        if path == manifest_path or not path.is_symlink() and path in taken:
            continue
        row = file_row(path, project)
        sealed.append(row | {"group": answer_group(row["file"], manifest)})
    for group in ANSWER_GROUPS:
        for pattern in manifest["answers"][group]:
            if not any(r["file"] == pattern or fnmatch.fnmatchcase(r["file"], pattern) for r in sealed):
                raise Refused(f"清单 answers.{group} 的 {pattern} 没有匹配到文件")
    if args.node_config:
        check_read_scope(args.node_config, root, project)

    (root / INPUTS).mkdir(parents=True, exist_ok=True)
    copied, findings = [], []
    for role, source in inputs:
        target = root / INPUTS / source.name
        shutil.copyfile(source, target)
        copied.append(file_row(target, root / INPUTS) | {"role": role})
        findings += [{"file": source.name, "finding": f} for f in check_input(role, target, sealed)]
    write_json(root / SEALED, {"note": PRIVATE_NOTE, "files": sealed})
    state = {"note": PRIVATE_NOTE, "created": now(), "project": str(project), "inputs": copied, "findings": findings,
             "confirmed": False, "read_scope_checked": bool(args.node_config)}
    write_json(root / STATE, state)

    print(f"盲测目录：{root}")
    print(f"给 AI 的输入（{len(copied)} 个）：" + "、".join(r["file"] for r in copied))
    print(f"封存 {len(sealed)} 个文件（只记名字、大小、哈希），其中清单未列出 "
          f"{sum(r['group'] == 'unlisted' for r in sealed)} 个")
    if not args.node_config:
        print(f"未核对读取范围。节点策略文件应写成：\nread_allow:\n  - {(root / INPUTS).as_posix()}")
    return confirm_findings(root, state, pause)


def confirm(args: argparse.Namespace, pause: Callable[[str], str]) -> int:
    root, state = blind_dir(args.blind)
    return confirm_findings(root, state, pause)


# ---------------- lock ----------------
def snapshot(folder: Path) -> dict[str, str]:
    return {p.relative_to(folder).as_posix(): sha256(p) for p in tree(folder)
            if not p.is_symlink() and p.name != ".lock" and not p.name.startswith(".tmp-")}


def combined(files: dict[str, dict[str, str]]) -> str:
    return hashlib.sha256(json.dumps(files, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def project_span_hours(design: Path) -> float | None:
    stamps = []
    for path in design.glob("history/*.json"):
        try:
            stamps.append(datetime.fromisoformat(json.loads(path.read_text(encoding="utf-8"))["saved_at"]))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return round((max(stamps) - min(stamps)).total_seconds() / 3600, 2) if len(stamps) > 1 else None


def lock(args: argparse.Namespace, pause: Callable[[str], str]) -> int:
    root, state = blind_dir(args.blind)
    if not state["confirmed"]:
        raise Refused("输入检查还没有确认，先运行 confirm")
    if (root / LOCK).exists():
        raise Refused("已经锁定过。锁定不能重做：要改设计就另开一次盲测")
    design = args.design.resolve()
    if not (design / "inputs.json").is_file():
        raise Refused(f"{design} 不是设计项目目录（没有 inputs.json）")
    given = {r["sha256"] for r in state["inputs"]}
    used = read_json(design / "inputs.json")["value"]["files"]
    for row in used:
        if row["sha256"] not in given or not inside(Path(row["path"]).resolve(), [root / INPUTS]):
            raise Refused(f"设计项目读过盲测输入以外的文件，本次盲测无效：{Path(row['path']).name}")
    folders = {"design": design}
    if args.release:
        if not (args.release / "change_report.json").is_file():
            raise Refused(f"{args.release} 不是发布目录（没有 change_report.json）")
        folders["release"] = args.release.resolve()
    if args.ai_bom:
        if not args.ai_bom.is_file():
            raise Refused(f"没有文件 {args.ai_bom}")
        shutil.copyfile(args.ai_bom, root / f"ai_bom{args.ai_bom.suffix.casefold()}")
    files = {k: snapshot(v) for k, v in folders.items()}
    write_json(root / LOCK, {
        "note": PRIVATE_NOTE, "locked_at": now(), "digest": combined(files), "files": files,
        "folders": {k: str(v) for k, v in folders.items()},
        "ai_bom": f"ai_bom{args.ai_bom.suffix.casefold()}" if args.ai_bom else None,
        "ai_bom_sha256": sha256(args.ai_bom) if args.ai_bom else None,
        "time": {"project_span_hours": project_span_hours(design), "ai_hours": args.ai_hours,
                 "human_hours": args.human_hours}})
    print(f"已锁定，摘要 {combined(files)[:16]}。之后设计项目、发布目录有任何改动，score 和 report 都会报出来。")
    return 0


def verify_lock(root: Path) -> dict[str, Any]:
    if not (root / LOCK).is_file():
        raise Refused("设计还没有锁定，不能解封。先运行 lock")
    locked = read_json(root / LOCK)
    changed = []
    for label, before in locked["files"].items():
        folder = Path(locked["folders"][label])
        after = snapshot(folder) if folder.is_dir() else {}
        changed += [f"{label}/{name}" for name in sorted(before.keys() | after.keys()) if before.get(name) != after.get(name)]
    if name := locked["ai_bom"]:
        if not (root / name).is_file() or sha256(root / name) != locked["ai_bom_sha256"]:
            changed.append(name)
    if combined(locked["files"]) != locked["digest"]:
        changed.append(LOCK)
    if changed:
        raise Refused("锁定后设计有改动：" + "、".join(changed[:20]) + (f" 等 {len(changed)} 项" if len(changed) > 20 else ""))
    return locked


# ---------------- 读答案和 AI 设计 ----------------
def table_rows(path: Path) -> list[tuple[str, list[list[str]]]]:
    """[(表名, 行)]；支持 csv、xlsx、xlsm、xls。"""
    if path.suffix.casefold() == ".csv":
        data = path.read_bytes()
        for encoding in ("utf-8-sig", "gb18030"):  # 中文版 Excel 另存的 CSV 常是 GBK
            try:
                return [(path.stem, list(csv.reader(data.decode(encoding).splitlines(keepends=True))))]
            except UnicodeDecodeError:
                continue
        raise ValueError("CSV 不是 UTF-8 或 GBK")
    data = path.read_bytes()
    if data.startswith(b"\xd0\xcf\x11\xe0"):
        from cadmcp.design.workbook_xls import load
    else:
        load = workbook._load
    out = []
    for sheet in load(data)["sheets"]:
        cells = sheet.get("cells") or {}
        if cells:
            wide = max(c for _, c in cells)
            out.append((sheet["name"], [[cells.get((r, c), {}).get("text", "") for c in range(1, wide + 1)]
                                        for r in sorted({r for r, _ in cells})]))
    return out


def norm(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").casefold().replace("×", "x").replace("*", "x")
    return re.sub(r"[\s\-_/，,]+", "", text.replace("φ", "d").replace("ø", "d"))


def number(text: str) -> float | None:
    found = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*\D{0,3}", str(text))
    return float(found[1]) if found else None


def bom_rows(path: Path) -> list[dict[str, Any]]:
    """按表头找名称、规格、数量列；有“汇总”表优先用它。子装配（单位 套）不计。"""
    sheets = sorted(table_rows(path), key=lambda s: "汇总" not in s[0])
    for _, rows in sheets:
        for index, row in enumerate(rows[:20]):
            header = [norm(c) for c in row]
            columns = {key: next((header.index(norm(a)) for a in aliases if norm(a) in header), None)
                       for key, aliases in BOM_ALIASES.items()}
            if columns["name"] is None or columns["qty"] is None:
                continue
            out: dict[tuple, dict[str, Any]] = {}
            for line in rows[index + 1:]:
                get = {k: (line[i].strip() if i is not None and i < len(line) else "") for k, i in columns.items()}
                if not get["name"] or get["unit"] == "套":
                    continue
                kind = next((k for k, words in KINDS.items() if any(w in get["kind"] for w in words)), get["kind"])
                key = (norm(get["name"]), norm(get["spec"]), kind)
                entry = out.setdefault(key, {"name": get["name"], "spec": get["spec"], "kind": kind, "qty": 0.0})
                qty = number(get["qty"])
                entry["qty"] = None if qty is None or entry["qty"] is None else entry["qty"] + qty
            return list(out.values())
    raise ValueError("找不到含“名称”和“数量”的表头")


def bom_text(row: dict[str, Any] | None) -> str:
    if row is None:
        return ""
    qty = "?" if row["qty"] is None else f"{row['qty']:g}"
    return " ".join(filter(None, [row["name"], row["spec"], f"×{qty}", row["kind"]]))


def match_bom(theirs: list[dict], ours: list[dict]) -> list[tuple[dict | None, dict | None, str, str]]:
    """按名称、规格、数量配对，不看图号。返回 (工程师, AI, 初判, 依据)。"""
    left = list(ours)
    pairs: list[tuple[dict | None, dict | None, str, str]] = []
    todo = list(theirs)
    rules = (("名称和规格相同", lambda a, b: norm(a["name"]) == norm(b["name"]) and norm(a["spec"]) == norm(b["spec"])),
             ("规格相同、名称不同", lambda a, b: norm(a["spec"]) != "" and norm(a["spec"]) == norm(b["spec"])),
             ("名称相同、规格不同", lambda a, b: norm(a["name"]) == norm(b["name"])))
    for basis, same in rules:
        rest = []
        for a in todo:
            b = next((b for b in left if same(a, b)), None)
            if b is None:
                rest.append(a)
                continue
            left.remove(b)
            notes = [basis]
            if a["qty"] is None or b["qty"] is None:
                notes.append("数量读不出")
            elif a["qty"] != b["qty"]:
                notes.append("数量不同")
            if a["kind"] and b["kind"] and a["kind"] != b["kind"]:
                notes.append("属性不同")
            pairs.append((a, b, SAME if notes == ["名称和规格相同"] else DIFFERENT, "，".join(notes)))
        todo = rest
    pairs += [(a, None, DIFFERENT, "AI 的 BOM 里没有配上") for a in todo]
    pairs += [(None, b, DIFFERENT, "工程师的 BOM 里没有配上") for b in left]
    return pairs


def step_bbox(path: Path) -> list[float]:
    from cadmcp.design.inputs import _shape_facts
    from cadmcp.geom import step_io

    return _shape_facts(step_io.read_step(path).shape)["bbox_mm"]


def largest_bbox(paths: list[Path], problems: list[str]) -> tuple[list[float] | None, str]:
    best, source = None, ""
    for path in paths:
        try:
            box = step_bbox(path)
        except (CadError, ImportError, ValueError, RuntimeError, OSError) as exc:
            problems.append(f"读不了 {path.name} 的外形：{exc}")
            continue
        if best is None or box[0] * box[1] * box[2] > best[0] * best[1] * best[2]:
            best, source = box, path.name
    return best, source


def answer_files(state: dict[str, Any], sealed: list[dict[str, Any]], group: str) -> list[Path]:
    return [Path(state["project"]) / r["file"] for r in sealed if r["group"] == group and not r.get("link")]


def engineer_design(state: dict, sealed: list[dict], problems: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {"summary": {}, "bom": None}
    for path in answer_files(state, sealed, "summary"):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
            if not isinstance(data, dict):
                raise ValueError("须是键值结构")
            out["summary"] |= data
        except (OSError, ValueError, yaml.YAMLError) as exc:
            problems.append(f"读不了方案摘要 {path.name}：{exc}")
    for path in answer_files(state, sealed, "bom"):
        try:
            out["bom"] = (out["bom"] or []) + bom_rows(path)
        except Exception as exc:  # noqa: BLE001  工程师的表格式不一：读不出就交人工
            problems.append(f"读不了工程师 BOM {path.name}：{exc}")
    drawings = answer_files(state, sealed, "drawings")
    out["drawing_files"] = [p.relative_to(state["project"]).as_posix() for p in drawings]
    box = out["summary"].get("outline_mm")
    if box:
        out["bbox"], out["bbox_source"] = [float(v) for v in box], "方案摘要"
    else:
        steps = [p for p in answer_files(state, sealed, "models") if p.suffix.casefold() in PRODUCT_TYPES]
        out["bbox"], out["bbox_source"] = largest_bbox(steps, problems)
    return out


def ai_design(root: Path, locked: dict, problems: list[str]) -> dict[str, Any]:
    design = Path(locked["folders"]["design"])

    def value(kind: str) -> dict[str, Any]:
        path = design / f"{kind}.json"
        return read_json(path)["value"] if path.is_file() else {}

    out: dict[str, Any] = {"processes": value("requirements").get("processes", []),
                           "mechanisms": value("concept").get("instances", []),
                           "drawings": None, "bom": None, "bom_source": "", "bbox": None, "bbox_source": ""}
    bom = root / locked["ai_bom"] if locked["ai_bom"] else None
    if "release" in locked["folders"]:
        release = Path(locked["folders"]["release"])
        report = read_json(release / "change_report.json")
        out["drawings"] = [m["name"] for m in report.get("models", []) if m.get("kind") == "drawing"]
        out["bbox"], out["bbox_source"] = largest_bbox(
            [release / n for n in locked["files"]["release"] if Path(n).suffix.casefold() in PRODUCT_TYPES], problems)
        if bom is None:  # 总装的明细表行数最多；子装配的是它的子集
            found = []
            for name in locked["files"]["release"]:
                if re.search(r"(?:^|/)bom/.*_BOM\.xlsx$|_BOM_summary\.csv$", name):
                    try:
                        found.append((len(bom_rows(release / name)), name))
                    except Exception as exc:  # noqa: BLE001
                        problems.append(f"读不了 AI 的 BOM {name}：{exc}")
            if found:
                bom = release / max(found)[1]
    if bom is not None:
        try:
            out["bom"], out["bom_source"] = bom_rows(bom), bom.name
        except Exception as exc:  # noqa: BLE001
            problems.append(f"读不了 AI 的 BOM {bom.name}：{exc}")
    return out


def pid(value: Any) -> str:
    """工序号只按数字比：工程师写 10，AI 写 P10。"""
    digits = re.sub(r"\D", "", str(value))
    return str(int(digits)) if digits else str(value)


def compare(theirs: dict, ours: dict) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []

    def add(category: str, title: str, engineer: str, ai: str, verdict: str, basis: str) -> None:
        items.append(dict(zip(COLUMNS, (f"{len(items) + 1:03}", category, title, engineer, ai, verdict, basis,
                                        "", "", "", ""), strict=True)))

    summary = theirs["summary"]
    mechanisms = summary.get("mechanisms") or []
    served: dict[str, list[str]] = {}
    for m in ours["mechanisms"]:
        for s in m.get("serves", []):
            served.setdefault(pid(s["process"]), []).append(f"{m['id']}（{m['template']}）")
    wanted: dict[str, list[str]] = {pid(p): [] for p in summary.get("processes") or []}
    for m in mechanisms:
        for p in m.get("processes") or []:
            wanted.setdefault(pid(p), []).append(str(m.get("name", "")))
    actions = {pid(p["id"]): f"{p['id']} {p['action']}" for p in ours["processes"]}
    for key in dict.fromkeys([*wanted, *actions]):
        covered = served.get(key, [])
        known = key in wanted
        verdict = DIFFERENT if not covered or known and key not in actions else SAME if known else UNKNOWN
        basis = ("AI 没有机构承担本工序" if not covered else "工程师方案摘要里也有本工序，AI 有机构承担（是否合用须看设计）"
                 if known else "方案摘要没有列本工序")
        add("工序覆盖", actions.get(key, f"工序 {key}"), "、".join(wanted.get(key, [])), "、".join(covered), verdict, basis)

    total = sum(int(m.get("count", 1)) for m in mechanisms)
    add("机构", "机构数量", str(total) if mechanisms else "", str(len(ours["mechanisms"])),
        UNKNOWN if not mechanisms else SAME if total == len(ours["mechanisms"]) else DIFFERENT, "AI 按方案里的机构实例计数")
    for m in mechanisms:
        keys = {pid(p) for p in m.get("processes") or []}
        near = dict.fromkeys(x for k in keys for x in served.get(k, []))
        add("机构", f"{m.get('name', '')}（{m.get('type', '类型未写')}）", f"×{m.get('count', 1)}", "、".join(near),
            UNKNOWN if near else DIFFERENT, "列出的是 AI 服务同一工序的机构，类型是否对应须人工看" if near else "AI 在这些工序上没有机构")
    if not mechanisms:
        for m in ours["mechanisms"]:
            add("机构", f"{m['id']}（{m['template']}）", "", m.get("reason", ""), UNKNOWN, "工程师机构清单没有给")

    if theirs["bom"] is None or ours["bom"] is None:
        who = "、".join(n for n, v in (("工程师", theirs["bom"]), ("AI", ours["bom"])) if v is None)
        add("BOM", "整份 BOM", f"{len(theirs['bom'])} 行" if theirs["bom"] else "",
            f"{len(ours['bom'])} 行" if ours["bom"] else "", UNKNOWN, f"没有读到{who}的 BOM，请人工对照")
    else:
        for a, b, verdict, basis in match_bom(theirs["bom"], ours["bom"]):
            kind = (a or b)["kind"]
            add(f"BOM-{kind or '未分类'}", (a or b)["name"], bom_text(a), bom_text(b), verdict, basis)

    def box_text(box: list[float] | None) -> str:
        return " × ".join(f"{v:g}" for v in box) if box else ""

    a_box, b_box = theirs["bbox"], ours["bbox"]
    if a_box and b_box:
        close = all(abs(x - y) <= max(1.0, 0.01 * x) for x, y in zip(sorted(a_box), sorted(b_box), strict=True))
        verdict, basis = SAME if close else DIFFERENT, "三向尺寸排序后比较，容差 1 mm 或 1%"
    else:
        verdict, basis = UNKNOWN, "有一方读不到整机外形"
    sources = f"（来源：{theirs['bbox_source'] or '无'} / {ours['bbox_source'] or '无'}）"
    add("尺寸", "整机外形 mm", box_text(a_box), box_text(b_box), verdict, basis + sources)
    for dim in summary.get("key_dimensions") or []:
        add("尺寸", str(dim.get("name", "")), str(dim.get("value_mm", "")), "", UNKNOWN, "请对照 AI 图纸填写")

    count = summary.get("drawings", len(theirs["drawing_files"]) or None)
    mine = None if ours["drawings"] is None else len(ours["drawings"])
    add("图纸", "图纸张数", "" if count is None else str(count), "" if mine is None else str(mine),
        UNKNOWN if count is None or mine is None else SAME if count == mine else DIFFERENT,
        "工程师侧取方案摘要，没写就按图纸文件数（多页文件只算 1）")
    for name in theirs["drawing_files"]:
        add("图纸", name, name, "、".join(ours["drawings"] or []), UNKNOWN, "AI 的图纸里有没有能顶替这张的")
    return items


def cell(value: str) -> str:
    """Excel 打开 CSV 时不把内容当公式。"""
    return "'" + value if value[:1] in ("=", "+", "-", "@") else value


# ---------------- score ----------------
def score(args: argparse.Namespace, pause: Callable[[str], str]) -> int:
    root, state = blind_dir(args.blind)
    locked = verify_lock(root)
    out = root / "score"
    sheet = out / SHEET
    if sheet.exists():
        raise Refused(f"评分表已经生成过：{sheet}。为免覆盖工程师填的内容，不重新生成；确实要重做请先把它改名")
    sealed = read_json(root / SEALED)["files"]
    project = Path(state["project"])
    for row in sealed:
        path = project / row["file"]
        if not row.get("link") and (not path.is_file() or sha256(path) != row["sha256"]):
            raise Refused(f"封存的文件在 prepare 之后变了或不见了：{row['file']}")

    state.setdefault("unsealed_at", now())
    write_json(root / STATE, state)
    problems: list[str] = []
    theirs, ours = engineer_design(state, sealed, problems), ai_design(root, locked, problems)
    items = compare(theirs, ours)
    out.mkdir(exist_ok=True)
    with sheet.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(COLUMNS)
        writer.writerows([cell(item[c]) for c in COLUMNS] for item in items)
    write_json(out / "auto.json", {"note": PRIVATE_NOTE, "lock_digest": locked["digest"], "items": items,
                                   "problems": problems, "engineer_hours": theirs["summary"].get("hours")})
    for text in problems:
        print(f"注意：{text}")
    print(f"评分表（{len(items)} 项）：{sheet}")
    print(f"请工程师逐行填“评定”（{' / '.join(VERDICTS)}）；后两种还要填“原因分类”（{' / '.join(REASONS)}）和“修改工时h”。")
    print("漏掉的项目可以在表尾加行。填完运行 report。")
    return 0


# ---------------- report ----------------
def read_sheet(path: Path) -> list[dict[str, str]]:
    rows = table_rows(path)[0][1]
    header = [c.strip() for c in rows[0]] if rows else []
    if missing := [c for c in ("类别", "项目", "评定", "原因分类", "修改工时h") if c not in header]:
        raise Refused(f"评分表缺列：{'、'.join(missing)}")
    out = []
    for line in rows[1:]:
        row = {name: (line[i].strip() if i < len(line) else "") for i, name in enumerate(header)}
        if any(row.values()):
            out.append(row)
    return out


def share(rows: list[dict[str, str]]) -> dict[str, Any]:
    counts = Counter(r["评定"] for r in rows)
    return {v: {"count": counts[v], "percent": round(100 * counts[v] / len(rows), 1) if rows else 0.0} for v in VERDICTS}


def report(args: argparse.Namespace, pause: Callable[[str], str]) -> int:
    root, state = blind_dir(args.blind)
    locked = verify_lock(root)
    if not (root / "score" / "auto.json").is_file():
        raise Refused("还没有运行 score")
    auto = read_json(root / "score" / "auto.json")
    rows = read_sheet(args.sheet or root / "score" / SHEET)
    removed = {i["编号"] for i in auto["items"]} - {r.get("编号") for r in rows}
    bad, unrated, hours = [], [], {}
    for number_, row in enumerate(rows, 2):
        label = f"第 {number_} 行 {row['项目']}"
        if not row["评定"]:
            unrated.append(label)
            continue
        if row["评定"] not in VERDICTS:
            bad.append(f"{label}：评定只能填 {' / '.join(VERDICTS)}")
        elif row["评定"] != "能直接用" and row["原因分类"] not in REASONS:
            bad.append(f"{label}：原因分类只能填 {' / '.join(REASONS)}")
        if row["修改工时h"]:
            try:
                hours[number_] = float(row["修改工时h"])
                if hours[number_] < 0:
                    raise ValueError
            except ValueError:
                bad.append(f"{label}：修改工时须是不小于 0 的数字")
        row["_hours"] = str(hours.get(number_, 0))
    if bad:
        raise Refused("评分表填写有问题：\n  " + "\n  ".join(bad))

    rated = [r for r in rows if r["评定"]]
    gaps: dict[str, dict[str, Any]] = {}
    for row in rated:
        if row["评定"] == "能直接用":
            continue
        gap = gaps.setdefault(row["原因分类"], {"reason": row["原因分类"], "count": 0, "cannot": 0, "hours": 0.0, "items": []})
        gap["count"] += 1
        gap["cannot"] += row["评定"] == "做不了"
        gap["hours"] += float(row["_hours"])
        gap["items"].append({"category": row["类别"], "item": row["项目"], "verdict": row["评定"], "note": row.get("备注", "")})
    ordered = sorted(gaps.values(), key=lambda g: (-g["count"], -g["cannot"], -g["hours"], g["reason"]))
    time = locked["time"]
    times = {"AI 用时 h": args.ai_hours if args.ai_hours is not None else time["ai_hours"],
             "人工审批和操作 h": args.human_hours if args.human_hours is not None else time["human_hours"],
             "人工修改 h（评分表合计）": round(sum(hours.values()), 2),
             "工程师原设计 h": auto["engineer_hours"],
             "设计项目首末记录间隔 h（含等待）": time["project_span_hours"]}
    result = {"note": PRIVATE_NOTE, "created": now(), "lock_digest": locked["digest"], "items": len(rows),
              "rated": len(rated), "unrated": unrated, "removed_items": sorted(removed), "overall": share(rated),
              "by_category": {c: share([r for r in rated if r["类别"] == c])
                              for c in dict.fromkeys(r["类别"] for r in rated)},
              "gaps": ordered, "time": times, "input_findings": state["findings"],
              "read_scope_checked": state["read_scope_checked"], "problems": auto["problems"]}
    write_json(root / "report.json", result)

    lines = ["# 盲测结果", "", f"> {PRIVATE_NOTE}", ""]
    if unrated or removed:
        lines += [f"**结果不完整**：{len(unrated)} 项未评，{len(removed)} 项被从评分表删掉。占比只按已评的 {len(rated)} 项算。", ""]
    lines += [f"- 评分项 {len(rows)}，已评 {len(rated)}（按项数计，不按工作量加权）",
              f"- 锁定摘要 {locked['digest'][:16]}",
              f"- 读取范围：{'已按节点配置核对' if state['read_scope_checked'] else '未核对'}；AI 客户端自带工具的限制由操作者保证",
              f"- 输入检查提示 {len(state['findings'])} 项（均经人工确认）", "", "## 三类占比", "",
              "| 范围 | " + " | ".join(VERDICTS) + " |", "|---" * (len(VERDICTS) + 1) + "|"]
    for label, data in [("全部", result["overall"]), *result["by_category"].items()]:
        lines.append(f"| {label} | " + " | ".join(f"{data[v]['count']}（{data[v]['percent']}%）" for v in VERDICTS) + " |")
    lines += ["", "## 缺口清单（按项数排序）", ""]
    for gap in ordered:
        lines += [f"### {gap['reason']}：{gap['count']} 项（做不了 {gap['cannot']}，修改工时 {gap['hours']:g} h）", ""]
        lines += [f"- [{i['verdict']}] {i['category']} / {i['item']}" + (f"：{i['note']}" if i["note"] else "")
                  for i in gap["items"]]
        lines.append("")
    if not ordered:
        lines += ["没有要修改或做不了的项。", ""]
    lines += ["## 用时", ""] + [f"- {k}：{'未填' if v is None else v}" for k, v in times.items()]
    if auto["problems"]:
        lines += ["", "## 程序没读出来的内容", ""] + [f"- {p}" for p in auto["problems"]]
    (root / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"报告：{root / 'report.md'}、{root / 'report.json'}")
    if unrated or removed:
        print(f"还有 {len(unrated)} 项未评、{len(removed)} 项被删，结果不完整")
        return 2
    return 0


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare", help="分开输入和答案")
    p.add_argument("project", type=Path, help="项目资料文件夹")
    p.add_argument("--manifest", type=Path, help=f"清单，缺省 <项目文件夹>/{MANIFEST}")
    p.add_argument("--output", type=Path, help="盲测目录（仓库外的空目录）；缺省 ~/cadmcp/blind/<时间>")
    p.add_argument("--node-config", type=Path, help="盲测用的节点配置：核对它读不到答案")
    for name, text in (("confirm", "确认输入检查"), ("lock", "锁定设计"), ("score", "解封对比"), ("report", "出汇总")):
        p = sub.add_parser(name, help=text)
        p.add_argument("blind", type=Path, help="盲测目录")
        if name == "lock":
            p.add_argument("--design", type=Path, required=True, help="设计项目目录（含 inputs.json）")
            p.add_argument("--release", type=Path, help="发布目录（含 change_report.json）；AI 没做到发布就不给")
            p.add_argument("--ai-bom", type=Path, help="发布目录里没有明细表时，另给 AI 的 BOM（xlsx/csv）")
        if name == "report":
            p.add_argument("--sheet", type=Path, help="填好的评分表（csv 或 xlsx），缺省 score/评分表.csv")
        if name in ("lock", "report"):
            p.add_argument("--ai-hours", type=float, help="AI 设计用时（小时）")
            p.add_argument("--human-hours", type=float, help="人工审批和操作用时（小时，不含事后修改）")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None, pause: Callable[[str], str] = input) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = parse(argv)
    commands = {"prepare": prepare, "confirm": confirm, "lock": lock, "score": score, "report": report}
    try:
        return commands[args.command](args, pause)
    except Refused as exc:
        print(f"拒绝：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
