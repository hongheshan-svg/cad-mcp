"""真机批量出图：读 scripts/native_batch_make.py 打的批次，经 MCP（与 accept_commercial 同一条 stdio 路径）
在指定 CAD 目标上逐个建模 → 出工程图 → 导出 PDF/DXF 与平台预览（SVG、规划 JSON），结果逐项写入输出目录。
中断后用同样的命令重跑会跳过已完成的项。跑完把整个输出目录拷回开发机，用 scripts/native_batch_check.py 检查。

用法（Windows，在仓库根目录）：
  uv run python scripts\\win\\native_batch.py --node-config D:\\cadmcp\\node.yaml --target sw2024 ^
      --workspace D:\\cadmcp\\workspaces --batch D:\\cadmcp\\batches\\sw-001 --output D:\\cadmcp\\native\\sw-001
开发机上不给 --node-config 时用模拟目标（mock-sw2024），用来先把流程跑通。
推荐流程：同一批次先在开发机不带 --node-config 跑一遍（模拟目标）当基线，再到 Windows 上真机跑，
检查时 native_batch_check.py 用 --baseline 指向模拟目标的输出目录，只看真机新增的问题。
原生执行有问题的项会把原生操作日志（regen.oplog 指向的文件，在 Windows 工作区）复制进该项目录
（oplog-part.* / oplog-drawing.*；工具直接报错的是 oplog-failed.*），拷回开发机时一并带走。算“有问题”的：
再生警告或再生失败、工程图规则报错、依赖原生回读的规则结果（NATIVE_RULES，警告也算，如 D005 尺寸数不够）、
工具调用报错。零件规格本身的规则报错（两孔重叠之类）与原生执行无关，不复制。没问题的项不复制，复制失败只记录不中断；
--retry-failed 重跑某项时先清掉该项上一次留下的日志。"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[2]
EXPORTS = ("pdf", "dxf", "svg", "json")  # pdf/dxf：CAD 原生导出；svg/json：平台预览与规划（对照用）
# 依赖原生执行/回读的规则码（有它就带回原生操作日志）：与 scripts/native_batch_check.py 的 NATIVE_RULES 保持一致（测试核对）
NATIVE_RULES = frozenset({"D005", "D011", "D012", "D013", "D014", "D016", "D017", "D019", "D020", "D024", "M001"})


def _text_body(response):
    """带缩略图的工具只返回文字和图片，没有结构化结果。"""
    try:
        return json.loads(next(c.text for c in response.content if getattr(c, "type", "") == "text"))
    except (StopIteration, ValueError):
        return None


def server_env() -> dict[str, str]:
    """只给服务子进程多传 PYTHONPATH（MCP 客户端默认不传），让它与本进程用同一份 cadmcp。"""
    source = Path(importlib.util.find_spec("cadmcp").origin).resolve().parents[1]
    return {"PYTHONPATH": os.pathsep.join(filter(None, [str(source), os.environ.get("PYTHONPATH")]))}


class CallError(RuntimeError):
    def __init__(self, message: str, body=None):
        super().__init__(message)
        self.body = body  # 工具的结构化返回（{"ok": False, "error": {...}}）；没有时为 None


def _failed_oplog(exc: Exception) -> str | None:
    """工具报错时日志路径只在错误提示里（error.hint：“查看 <路径>；…”）。从结构化返回取原文，不从整段错误文字里找：
    那是字典的 repr，反斜杠成对（\\\\server 这类网络路径会错），路径带空格时也分不出边界。日志文件名都以 .oplog.json 结尾。"""
    body = getattr(exc, "body", None)
    error = body.get("error") if isinstance(body, dict) else None
    hint = error.get("hint") if isinstance(error, dict) else None
    m = re.search(r"查看 (.+?\.oplog\.json)", hint) if isinstance(hint, str) else None
    return m.group(1) if m else None


async def call(client, tool: str, **args) -> dict:
    response = await client.call_tool(tool, args)
    body = response.structured_content or _text_body(response)
    if response.is_error or not isinstance(body, dict) or not body.get("ok"):
        raise CallError(f"{tool}: {body if body is not None else response.content}", body)
    return body


def _slim(body: dict) -> dict:
    """工具返回里只留检查要用的（规则结果、出图检查、文件、图幅），去掉大段几何。"""
    keep = ("name", "file", "regen", "rules", "findings", "sheet", "scale", "views", "planned_views", "drawing_check",
            "check", "warnings", "size_mm", "mass_kg", "preview",
            "dimensions", "preview_pages")
    return {k: v for k, v in body.items() if k in keep}


def _has_problem(body: dict, tag: str) -> bool:
    """原生执行有没有问题：再生警告/失败；依赖原生回读的规则结果（警告也算）；工程图规则报错。
    零件规格本身的规则报错（随机规格里很常见）与原生执行无关，不算。"""
    regen = body.get("regen") or {}
    if regen.get("warnings") or regen.get("errors") or regen.get("status") in ("errors", "warnings"):
        return True
    for f in (body.get("rules") or {}).get("findings", []):
        if f.get("rule") in NATIVE_RULES and f.get("severity") in ("error", "warning"):
            return True
        if tag != "part" and f.get("severity") == "error":
            return True
    return False


def save_oplog(body: dict, tag: str, out: Path, rec: dict) -> None:
    """有问题的项：把 regen.oplog 指向的原生操作日志复制进项目录；复制失败只记录，不中断。"""
    try:
        oplog = (body.get("regen") or {}).get("oplog")
        if not oplog or not _has_problem(body, tag):
            return
        src = Path(oplog)
        dst = out / f"oplog-{tag}{src.suffix or '.json'}"
        shutil.copyfile(src, dst)
        rec.setdefault("oplogs", {})[tag] = dst.name
    except Exception as exc:  # noqa: BLE001
        rec.setdefault("oplog_errors", {})[tag] = f"{type(exc).__name__}: {exc}"[:300]


async def run_item(client, item: dict, spec: dict, out: Path, timeout: float) -> dict:
    rec: dict = {"id": item["id"], "started": datetime.now(timezone.utc).isoformat(), "steps": {}}
    t0 = time.monotonic()
    out.mkdir(parents=True, exist_ok=True)
    for stale in out.glob("oplog-*"):  # --retry-failed 重跑：上一次留下的日志不属于这一次的结果
        try:
            stale.unlink()
        except OSError:
            pass
    (out / "spec.json").write_text(json.dumps(spec, ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        with anyio.fail_after(timeout):
            t = time.monotonic()
            part = await call(client, "cad_build_part", spec=spec)
            rec["steps"]["build_part"] = round(time.monotonic() - t, 1)
            (out / "part.json").write_text(json.dumps(_slim(part), ensure_ascii=False, indent=1, default=str), encoding="utf-8")
            save_oplog(part, "part", out, rec)
            t = time.monotonic()
            drawing = await call(client, "cad_build_drawing", spec={"model": part["name"]})
            rec["steps"]["build_drawing"] = round(time.monotonic() - t, 1)
            (out / "drawing.json").write_text(json.dumps(_slim(drawing), ensure_ascii=False, indent=1, default=str),
                                              encoding="utf-8")
            save_oplog(drawing, "drawing", out, rec)
            rec["files"] = {}
            for fmt in EXPORTS:
                t = time.monotonic()
                try:
                    ex = await call(client, "cad_export", name=drawing["name"], format=fmt)
                except CallError as exc:  # 某种格式不支持不算整项失败
                    rec.setdefault("export_errors", {})[fmt] = str(exc)[:500]
                    continue
                src = Path(ex["file"])
                dst = out / f"export.{fmt}"  # 工具返回另存为 part.json / drawing.json，不重名
                shutil.copyfile(src, dst)
                rec["files"][fmt] = dst.name
                rec["steps"][f"export_{fmt}"] = round(time.monotonic() - t, 1)
        rec["status"] = "ok"
    except TimeoutError:
        rec["status"] = "timeout"
    except CallError as exc:
        rec["status"] = "error"
        rec["error"] = str(exc)[:2000]
        if (path := _failed_oplog(exc)) is not None:
            save_oplog({"regen": {"oplog": path, "status": "errors"}}, "failed", out, rec)
    except Exception:  # noqa: BLE001  单项出错不中断整批
        rec["status"] = "crash"
        rec["error"] = traceback.format_exc()[-2000:]
    rec["seconds"] = round(time.monotonic() - t0, 1)
    return rec


async def run(a) -> int:
    manifest = json.loads((a.batch / "manifest.json").read_text(encoding="utf-8"))
    items = manifest["items"][: a.limit] if a.limit else manifest["items"]
    a.output.mkdir(parents=True, exist_ok=True)
    results = a.output / "results.jsonl"
    done = set()
    if results.is_file():
        for line in results.read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            if r.get("status") == "ok" or not a.retry_failed:
                done.add(r["id"])
    command = ["-m", "cadmcp.cli", "serve", "--stdio", "--workspace", str(a.workspace.resolve())]
    if a.node_config:
        command[4:4] = ["--node-config", str(a.node_config.resolve())]
    params = StdioServerParameters(command=sys.executable, args=command, cwd=ROOT, env=server_env())
    todo = [it for it in items if it["id"] not in done]
    print(f"{len(items)} 项，已完成 {len(items) - len(todo)}，本次跑 {len(todo)}", flush=True)
    async with stdio_client(params) as pipes, ClientSession(*pipes) as client:
        await client.initialize()
        listed = await call(client, "cad_list_targets")
        target = next((t for t in listed["targets"] if t["id"] == a.target), None)
        if target is None:
            print(f"目标 {a.target} 不可用：{listed.get('unavailable', {}).get(a.target, '未配置')}", flush=True)
            return 2
        # 清单随输出一起带走：拷回开发机后批次路径多半对不上，检查脚本靠它发现“未跑”的项、按类型分组
        info = {"target": target, "batch": str(a.batch), "items": items, "time": datetime.now(timezone.utc).isoformat()}
        (a.output / "target.json").write_text(json.dumps(info, ensure_ascii=False, indent=1), encoding="utf-8")
        await call(client, "cad_change_begin", project="nb" + uuid4().hex[:8], target=a.target)
        bad = 0
        for i, it in enumerate(todo, 1):
            spec = json.loads((a.batch / "specs" / f"{it['id']}.json").read_text(encoding="utf-8"))
            rec = await run_item(client, it, spec, a.output / it["id"], a.timeout)
            bad += rec["status"] != "ok"
            with results.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            print(f"[{i}/{len(todo)}] {it['id']} {rec['status']} {rec['seconds']}s"
                  + (f"  {rec.get('error', '')[:120]}" if rec["status"] != "ok" else ""), flush=True)
    print(f"完成：{len(todo) - bad} 成功，{bad} 失败；结果 {results}", flush=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--node-config", type=Path, help="节点配置（省略 = 本机模拟目标，用于先跑通流程）")
    ap.add_argument("--target", default="mock-sw2024")
    ap.add_argument("--workspace", type=Path, required=True)
    ap.add_argument("--batch", type=Path, required=True, help="native_batch_make.py 生成的批次目录")
    ap.add_argument("--output", type=Path, required=True, help="结果目录（可重复使用：跳过已完成项）")
    ap.add_argument("--timeout", type=float, default=600, help="单个零件建模 + 出图 + 导出的超时秒数")
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 项（先试几个）")
    ap.add_argument("--retry-failed", action="store_true", help="重跑上次失败/超时的项")
    return anyio.run(run, ap.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
