"""词法检索：英文按词、中文按二元组，不依赖向量库。"""
from __future__ import annotations

import re
from typing import Any

from .model import Entry

_RUNS = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]+")


def tokens(text: str) -> set[str]:
    out: set[str] = set()
    for run in _RUNS.findall(text.lower()):
        if run.isascii() or len(run) == 1:
            out.add(run)
        else:
            out.update(run[i:i + 2] for i in range(len(run) - 1))
    return out


def score(query: str, entry: Entry) -> int:
    wanted = tokens(query)
    strong = " ".join([entry.id, entry.title, *entry.tags, *entry.functions, *entry.rules]).lower()
    weak = entry.summary.lower()
    # 单个汉字按子串匹配，其余按词元匹配。
    have_strong, have_weak = tokens(strong), tokens(weak)

    def hit(t: str, have: set[str], text: str) -> bool:
        return t in have or (len(t) == 1 and not t.isascii() and t in text)

    points = [3 if hit(t, have_strong, strong) else 1 if hit(t, have_weak, weak) else 0 for t in wanted]
    # 查询有多个词元时，只碰上一个且不到半数（如“转角支架”只中“支架”）不算命中。
    matched = sum(1 for p in points if p)
    return sum(points) if matched >= 2 or matched * 2 >= len(wanted) else 0


def applicability(entry: Entry, facts: dict[str, Any]) -> dict[str, Any]:
    """逐条判定。applicable：False 明确不适用，None 缺变量，True 条件全部满足。"""
    from ..expr import evaluate_condition

    checks, reasons, unknown = [], [], False
    for kind, conditions, blocking in (("applies_when", entry.applies_when, False),
                                       ("excludes_when", entry.excludes_when, True)):
        for condition in conditions:
            result = evaluate_condition(condition, facts)
            checks.append({"kind": kind, "condition": condition, "result": result})
            if result is None:
                unknown = True
            elif result == blocking:
                reasons.append(f"{'命中排除条件' if blocking else '不满足适用条件'} {condition}")
    out: dict[str, Any] = {"applicable": False if reasons else None if unknown else True, "checks": checks}
    if reasons:
        out["reason"] = "；".join(reasons)
    return out
