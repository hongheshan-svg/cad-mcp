"""原生操作计划：IR → 一串与 CAD API 一一对应的操作（纯数据，可在任何平台测试）。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..expr import names_in


@dataclass
class NativeOp:
    op: str
    args: dict[str, Any] = field(default_factory=dict)
    why: str = ""
    ref: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"op": self.op, "args": self.args, **({"why": self.why} if self.why else {}),
                **({"ref": self.ref} if self.ref else {})}


def drawing_operation_failures(ops: list[NativeOp], log: list[dict[str, Any]],
                               required: set[str]) -> list[dict[str, Any]]:
    """Identify failed output operations while retaining the drawing for inspection."""
    problems = []
    for record in log:
        if record["ok"] or record["op"] not in required:
            continue
        op = ops[record["i"]]
        context = {key: op.args[key] for key in ("view", "parent", "replaces", "label", "table", "item")
                   if op.args.get(key)}
        if ref := op.ref or op.args.get("ref"):
            context["ref"] = ref
        problems.append({"op": op.op, **context, "error": record["error"]})
    return problems


def to_sw_equation(expr: str | float) -> str:
    """'L - 2*e' → '"L" - 2*"e"'（SW 方程式中全局变量需加引号）。"""
    if not isinstance(expr, str):
        return f"{expr:g}"
    names = names_in(expr)
    return re.sub(r"\b([A-Za-z_]\w*)\b", lambda m: f'"{m.group(1)}"' if m.group(1) in names else m.group(1), expr)
