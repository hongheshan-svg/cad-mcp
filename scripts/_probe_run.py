"""replay.py --probe 的执行端：对一批样例规格调用探针 probe(spec, kind)，结果写成 JSON。

  python scripts/_probe_run.py <探针.py> <样例.jsonl> <输出.json>

样例每行 {"key": 组合|样例号, "kind": 类别, "spec": 规格}。replay.py 用 PYTHONPATH 指向旧版源码再跑一遍，
两次结果不同（或任一次抛异常）的样例才完整重跑。探针只算被改函数的结果（不出图），要快：
每个样例限时 PROBE_TIMEOUT 秒（缺省 2），超时记成每个进程各不相同的结果，即按“有变”处理（宁可多跑不漏）。"""
from __future__ import annotations

import json
import os
import runpy
import signal
import sys


class _Timeout(Exception):
    pass


def _alarm(*_):
    raise _Timeout


def main() -> None:
    probe_file, src, out = sys.argv[1:]
    probe = runpy.run_path(probe_file)["probe"]
    res: dict[str, str] = {}
    lim = float(os.environ.get("PROBE_TIMEOUT", "2"))
    signal.signal(signal.SIGALRM, _alarm)
    with open(src, encoding="utf-8") as fh:
        for line in fh:
            e = json.loads(line)
            signal.setitimer(signal.ITIMER_REAL, lim)
            try:
                v = json.dumps(probe(e["spec"], e["kind"]), sort_keys=True, default=repr)
            except _Timeout:
                v = f"TIMEOUT {os.getpid()}"
            except Exception as ex:  # noqa: BLE001  规格不合法等：新旧版异常相同也算没变
                v = f"ERR {type(ex).__name__}: {ex}"
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
            res[e["key"]] = v
    import cadmcp
    res["__src__"] = cadmcp.__file__
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(res, fh)


if __name__ == "__main__":
    main()
