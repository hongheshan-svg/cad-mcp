"""真机验证标准接口 v1：在指定 CAD 目标上依次跑
1. 适配器契约测试套件（建板/轴/装配/工程图、inspect、导出 STEP/PDF/DXF/SVG，核对能力声明与行为一致）；
2. 经 REST（/v1，与 MCP 同一套工具）走统一原语：cad_doc_read → cad_doc_set（真改一个尺寸并回读核对）→
   cad_doc_structure → cad_doc_export；
结果写 <output>/report.json 与 report.md。所有 CAD 调用都在同一个工作线程（COM 单线程套间），与 cadmcp serve 一致。

用法（Windows，在仓库根目录）：
  uv run python scripts\\win\\verify_interface.py --node-config D:\\cadmcp\\node.yaml --target sw2024 ^
      --workspace D:\\cadmcp\\workspaces --output D:\\cadmcp\\native\\iface-sw2024
开发机上不给 --node-config 时用模拟目标（mock-sw2024），先把流程跑通。"""
from __future__ import annotations

import argparse
import json
import platform
import subprocess
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from cadmcp import interface  # noqa: E402
from cadmcp.gateway import server as srv  # noqa: E402
from cadmcp.gateway.service import CadService  # noqa: E402
from cadmcp.sdk import check_adapter  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--node-config")
    ap.add_argument("--target", default="mock-sw2024")
    ap.add_argument("--workspace", required=True)
    ap.add_argument("--output", required=True, type=Path)
    a = ap.parse_args(argv)
    out = a.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    report: dict = {"started": datetime.now(timezone.utc).isoformat(), "target": a.target,
                    "interface": interface.INTERFACE_VERSION, "machine": platform.platform(),
                    "commit": _commit(), "steps": []}

    def step(name: str, fn):
        t = time.monotonic()
        rec = {"name": name}
        try:
            rec.update(fn() or {})
            rec.setdefault("status", "pass")
        except Exception as exc:  # noqa: BLE001
            rec.update(status="fail", error=f"{type(exc).__name__}: {exc}", trace=traceback.format_exc(limit=4))
        rec["seconds"] = round(time.monotonic() - t, 1)
        report["steps"].append(rec)
        print(f"[{rec['status']}] {name} ({rec['seconds']}s) {rec.get('error') or rec.get('detail') or ''}", flush=True)
        return rec

    def make_service():
        return CadService.from_config(a.node_config, None, a.workspace, owner=("verify", ""))

    with srv.serve_on_worker(make_service) as server:
        svc = srv.svc()
        if a.target not in svc.targets:
            print(f"目标 {a.target} 不可用：{svc.target_errors.get(a.target, '未配置')}", file=sys.stderr)
            return 2
        svc.active_target = a.target
        adapter = svc.targets[a.target].adapter
        report["adapter"] = adapter.info()
        contract_dir = out / "contract"

        def contract():
            r = srv._run_on_service_thread(lambda: check_adapter(lambda: adapter, contract_dir))
            (out / "contract.txt").write_text(r.text(), encoding="utf-8")
            return {"status": "pass" if r.ok else "fail", "detail": f"{len(r.failures)} 项失败；{r.summary()}",
                    "checks": r.checks}
        step("适配器契约测试", contract)

        work = next(iter(sorted((contract_dir / "ws").glob("*/work"))), None)
        if work is None:
            step("统一原语（REST）", lambda: {"status": "skip", "detail": "契约测试没有生成可用文件"})
        else:
            _primitives(step, server, svc, work, adapter, out)

    report["finished"] = datetime.now(timezone.utc).isoformat()
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    (out / "report.md").write_text(_markdown(report), encoding="utf-8")
    failed = [s["name"] for s in report["steps"] if s["status"] == "fail"]
    print(f"完成：{len(report['steps']) - len(failed)} 步通过/跳过，{len(failed)} 步失败 → {out / 'report.md'}")
    return 1 if failed else 0


def _primitives(step, server, svc, work: Path, adapter, out: Path) -> None:
    from starlette.testclient import TestClient

    from cadmcp.gateway.http_auth import build_http_app

    svc.policy.read_allow.append(work.resolve())
    ext = adapter.ext
    files = {k: f"SDK_PLATE{ext['part']}" if k == "plate" else f"SDK_ASM{ext['assembly']}" if k == "asm"
             else f"SDK_PLATE_DRW{ext['drawing']}" for k in ("plate", "asm", "drawing")}
    caps = adapter.capabilities()
    with TestClient(build_http_app(server, "127.0.0.1", None, []), base_url="http://127.0.0.1:8765") as c:
        def tool(name, **args):
            r = c.post(f"/v1/tools/{name}", json=args)
            body = r.json()
            if not body.get("ok"):
                raise RuntimeError(f"{name} → HTTP {r.status_code} {body.get('error')}")
            return body

        def begin():
            r = tool("cad_change_begin", project="IFACE_VERIFY", sources=[str(work)], existing="new")
            return {"detail": f"复制 {len(r.get('copied_sources', []))} 个文件", "copied": r.get("copied_sources")}
        rec = step("REST：cad_change_begin（复制契约生成的文件）", begin)
        if rec["status"] == "fail":
            return
        copied = rec.get("copied") or []

        def name_of(key):
            want = files[key].lower()
            hit = next((f for f in copied if f.lower().endswith(want)), None)
            if hit is None:
                raise _Skip(f"没有 {files[key]}")
            return hit

        state = {}

        def read():
            r = tool("cad_doc_read", file=name_of("plate"))
            state["params"] = r["parameters"]
            (out / "doc_read.json").write_text(json.dumps(r, ensure_ascii=False, indent=1), encoding="utf-8")
            kinds = {}
            for p in r["parameters"]:
                kinds[p["kind"]] = kinds.get(p["kind"], 0) + 1
            return {"detail": f"kind={r['document']['kind']} 参数 {kinds}"}
        guarded(step, "REST：cad_doc_read 统一文档模型", read)

        def set_():
            p = next((p for p in state.get("params", []) if p["kind"] == "dimension" and p.get("editable")
                      and isinstance(p["value"], (int, float)) and p["value"] > 5), None)
            if p is None:
                raise _Skip("没有可改的尺寸")
            new = round(p["value"] + 5, 3)
            r = tool("cad_doc_set", file=name_of("plate"), values={p["name"]: new})
            after = {q["name"]: q["value"] for q in tool("cad_doc_read", file=name_of("plate"))["parameters"]}
            got = after.get(p["name"])
            if got is None or abs(float(got) - new) > 1e-3:
                raise AssertionError(f"{p['name']} 改成 {new}，回读是 {got}")
            return {"detail": f"{p['name']}: {p['value']} → {new}，回读一致；更新引用 {len(r.get('dependents', []) or [])} 个"}
        guarded(step, "REST：cad_doc_set 按名改尺寸并回读", set_)

        def structure():
            r = tool("cad_doc_structure", file=name_of("asm"))
            if r["unique_parts"] < 2:
                raise AssertionError(f"装配应有 2 种零件，读到 {r['components']}")
            return {"detail": f"{r['unique_parts']} 种零件，共 {r['total']} 件"}
        guarded(step, "REST：cad_doc_structure 装配组成", structure)

        for fmt, key in (("step", "plate"), ("pdf", "drawing"), ("dxf", "drawing")):
            def export(fmt=fmt, key=key):
                if caps.get(f"export.{fmt}", "none") == "none":
                    raise _Skip(f"目标声明不支持 export.{fmt}")
                r = tool("cad_doc_export", file=name_of(key), format=fmt)
                size = Path(r["file"]).stat().st_size
                if size == 0:
                    raise AssertionError(f"{r['file']} 是空文件")
                return {"detail": f"{Path(r['file']).name} {size} 字节"}
            guarded(step, f"REST：cad_doc_export {fmt}", export)


class _Skip(Exception):
    pass


def guarded(step, name, fn):
    def run():
        try:
            return fn()
        except _Skip as s:
            return {"status": "skip", "detail": str(s)}
    return step(name, run)


def _commit() -> str:
    try:
        return subprocess.run(["git", "log", "--oneline", "-1"], cwd=ROOT, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=10).stdout.strip()
    except Exception:  # noqa: BLE001
        return ""


def _markdown(r: dict) -> str:
    mark = {"pass": "✔", "fail": "✘", "skip": "–"}
    lines = [f"# 标准接口真机验证：{r['target']}", "",
             f"- 接口版本 {r['interface']}；提交 {r['commit']}；机器 {r['machine']}",
             f"- 适配器 {json.dumps(r.get('adapter', {}), ensure_ascii=False)}", ""]
    for s in r["steps"]:
        lines.append(f"- {mark[s['status']]} {s['name']}（{s['seconds']}s）{s.get('error') or s.get('detail') or ''}")
        for c in s.get("checks", []):
            lines.append(f"    - {mark[c['status']]} {c['name']}" + (f"：{c['detail']}" if c["detail"] else ""))
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    sys.exit(main())
