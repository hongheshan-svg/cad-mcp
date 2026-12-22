"""记录一次 fuzz 运行每个样例执行过的 cadmcp 代码行（供 replay.py --record 建影响表）。

  python scripts/_trace_run.py <输出.json> <fuzz 脚本> <参数...>

用 sys.monitoring（Python 3.12+）的 LINE 事件：每处只上报第一次，随即对它关掉事件；fuzz 脚本每出一个样例前
调 _fuzzhook.sample(n)，这里收起上一个样例的行集、restart_events 重新打开，几乎不拖慢运行。
模块体（导入时执行）的行记在 "pre" 里（与具体样例无关：改了就整组重跑）。
输出 {"pre": {相对路径: [行号]}, "samples": {样例号: {相对路径: [行号]}}}。fuzz 脚本的标准输出照常输出。"""
from __future__ import annotations

import json
import runpy
import sys
from pathlib import Path

import _fuzzhook

ROOT = Path(__file__).resolve().parents[1]
SRC = str(ROOT / "src" / "cadmcp")


def _pack(seen: set[tuple[str, int]]) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    for f, n in seen:
        out.setdefault(Path(f).relative_to(ROOT).as_posix(), []).append(n)
    return {f: sorted(v) for f, v in sorted(out.items())}


def main() -> None:
    out, script, *args = sys.argv[1:]
    pre: set[tuple[str, int]] = set()
    cur: list = [None, set()]  # [当前样例号, 行集]
    samples: dict[int, set[tuple[str, int]]] = {}
    mon = sys.monitoring
    tool = mon.COVERAGE_ID

    def line(code, lineno):
        if code.co_filename.startswith(SRC):
            (pre if code.co_name == "<module>" or cur[0] is None else cur[1]).add((code.co_filename, lineno))
        return mon.DISABLE

    def on_sample(n: int) -> None:
        if cur[0] is not None:
            samples[cur[0]] = cur[1]
        cur[0], cur[1] = n, set()
        mon.restart_events()

    _fuzzhook.on_sample = on_sample
    sys.argv = [script, *args]
    mon.use_tool_id(tool, "cadmcp-replay")
    mon.register_callback(tool, mon.events.LINE, line)
    mon.set_events(tool, mon.events.LINE)
    try:
        runpy.run_path(script, run_name="__main__")
    finally:
        mon.set_events(tool, 0)
        mon.free_tool_id(tool)
        if cur[0] is not None:
            samples[cur[0]] = cur[1]
        Path(out).write_text(json.dumps({"pre": _pack(pre), "samples": {n: _pack(v) for n, v in samples.items()}}),
                             encoding="utf-8")


if __name__ == "__main__":
    main()
