"""按当前阶段和对象内容从能力库推荐条目，附理由。"""
from __future__ import annotations

from typing import Any

from ..registry import catalog as registry


def suggest(stage: str, requirements: dict | None, concept: dict | None, limit: int = 8) -> list[dict[str, Any]]:
    functions: dict[str, list[str]] = {}
    for p in (requirements or {}).get("processes", []):
        for f in p["functions"]:
            functions.setdefault(f, []).append(p["id"])
    covered = {s["function"] for m in (concept or {}).get("instances", []) for s in m["serves"]}
    rows = []
    for entry in registry.catalog().entries.values():
        if entry.status == "retired":
            continue
        matched = [f for f in entry.functions if f in functions] if stage in ("stations", "concept", "detail") else []
        reasons = [f"功能 {f} 对应工序 {functions[f]}" + ("" if f in covered else "，尚无机构承担") for f in matched]
        points = 3 * len(matched) + sum(f not in covered for f in matched)
        if entry.kind == "module" and matched:
            points += 4
        if stage in entry.stages:
            points += 1
            reasons.append(f"适用于 {stage} 阶段")
        if entry.id == f"data/design-{stage}":
            points += 20
            reasons = [f"提交 {stage} 的完整字段定义"]
        if points:
            rows.append((-points, entry.status != "approved", entry.id,
                         dict(id=entry.id, title=entry.title, status=entry.status, reason="；".join(reasons))))
    return [row for *_, row in sorted(rows, key=lambda r: r[:3])[:limit]]
