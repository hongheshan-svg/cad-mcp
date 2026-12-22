"""fuzz 脚本在每个样例生成完、出图之前调用 sample(n, spec)：

- 环境变量 FUZZ_ONLY="3,17,88" 时只出这些样例的图（replay.py --affected 只重跑执行过改动处的样例；
  规格仍按顺序全部生成，随机数序列不变）；
- FUZZ_SPECS=<文件> 时把每个样例的规格按行写成 JSON（{"n": 样例号, "spec": 规格}），供 replay.py --probe 预筛；
  再加 FUZZ_SPECS_ONLY=1 时只导出规格、不出图（几秒跑完一个组合）；
- replay.py --record 时 _trace_run 设置 on_sample，按样例分段记录执行过的代码行。"""
from __future__ import annotations

import json
import os

_ONLY = {int(x) for x in os.environ.get("FUZZ_ONLY", "").split(",") if x.strip()} or None
_SPECS = os.environ.get("FUZZ_SPECS")
_SPECS_ONLY = os.environ.get("FUZZ_SPECS_ONLY") == "1"
_out = None
on_sample = None


def sample(n: int, spec=None) -> bool:
    global _out
    if _SPECS:
        if _out is None:
            _out = open(_SPECS, "w", encoding="utf-8")  # noqa: SIM115（进程结束时关闭）
        _out.write(json.dumps({"n": n, "spec": spec}, ensure_ascii=False, default=str) + "\n")
        _out.flush()
        if _SPECS_ONLY:
            return False
    if on_sample is not None:
        on_sample(n)
    return _ONLY is None or n in _ONLY
