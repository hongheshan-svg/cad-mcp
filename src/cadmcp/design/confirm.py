"""未决项逐条确认：分类、稳定键、签署记录里的确认集合及其比对。与交互无关，交互在 approval.py。

pending 分三类：拦截（带 blocks，签不了）、固定的能力限制说明（LIMIT，合并一次确认）、其余一律逐条确认。
没登记过的 code 归入逐条确认，不得默认放过。新增 pending code 须登记到 CONFIRM 或 LIMIT。"""
from __future__ import annotations

from typing import Any

from ..registry.model import digest

MAX_CONFIRM = 20

# 平台固定查不了的事项：措辞与本项目的几何无关
LIMIT = frozenset({
    "not_checked", "takt_assumption", "capability_unchecked", "acceptance_unchecked", "datum_pose_unchecked",
    "assembly_pose_unchecked", "motion_unchecked", "keepout_mapping_unchecked", "sweep_adjacent_only",
    "products_not_mutually_checked", "access_all_states",
})
CONFIRM = frozenset({
    "envelope_unresolved", "sweep_unresolved", "sweep_not_checked", "stroke_unsolved", "keepout_unresolved",
    "access_unresolved", "access_contact", "access_not_checked", "thread_overlap_unexplained", "thread_one_sided",
    "thread_unchecked", "holes_unpaired", "hole_unused", "targets_missing", "access_missing", "flow_missing",
    "takt_missing", "pairs_truncated", "listing_truncated", "port_unpaired", "datum_missing",
    "acceptance_missing", "input_missing", "applicability_unknown", "product_geometry_unverified", "support_off_face",
    "locator_fit_unresolved", "capability_unresolved", "acceptance_unresolved", "takt_time_missing", "takt_parallel",
    "tool_space_blocked", "motion_overlap", "custom_unchecked", "calc_geometry_unlinked",
    "calc_strength_missing", "calc_load_shared",
})
BLOCKING = frozenset({"open_item", "assembly_blocked"})  # 发出时带 blocks
# 级别是 warning、但来源数值没核实的，同样逐条确认。cell_bound、cell_converted 只列异常清单
CONFIRM_WARNINGS = frozenset({"calculation_unverified", "cell_unverified"})


def classify(finding: dict[str, Any]) -> str | None:
    """blocking / limit / confirm；不需要确认的返回 None。"""
    if finding["level"] == "warning" and finding["code"] in CONFIRM_WARNINGS:
        return "confirm"
    if finding["level"] != "pending":
        return None
    if finding.get("blocks"):
        return "blocking"
    return "limit" if finding["code"] in LIMIT else "confirm"


def _identity(finding: dict[str, Any]) -> list:
    """同一件事的身份（不含数值）：用来把“减一条加一条”认成“改了一条”。"""
    if "objects" in finding:
        return [finding["code"], sorted(finding["objects"])]
    return [finding["code"], finding["path"]]


def key(finding: dict[str, Any]) -> str:
    """稳定键：code + 排序后的对象对 + 状态 + 重叠量（0.1 mm）；没有对象字段的用路径和说明原文。"""
    if "objects" in finding:
        overlap = finding.get("overlap_mm")
        rest = [finding.get("states") or [], None if overlap is None else [f"{v:.1f}" for v in overlap]]
    else:
        rest = [finding["message"]]
    return digest([*_identity(finding), *rest])[:16]


def text(finding: dict[str, Any]) -> str:
    out = f"[{finding['code']}] {finding['path']}：{finding['message']}"
    if overlap := finding.get("overlap_mm"):
        out += f"，三向重叠 {[round(v, 1) for v in overlap]} mm"
    return out


def required(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """须确认的条目 {key, kind, code, identity, text}，按键去重。"""
    out: dict[str, dict] = {}
    for f in findings:
        if (kind := classify(f)) in ("confirm", "limit"):
            out.setdefault(key(f), dict(key=key(f), kind=kind, code=f["code"], path=f["path"],
                                        identity=digest(_identity(f))[:16], text=text(f)))
    return list(out.values())


def differences(signed: list[dict[str, Any]], current: list[dict[str, Any]]) -> list[str]:
    """签署时确认过的集合与现在须确认的集合之差；空表示没变。"""
    old = {r["key"]: r for r in signed}
    new = {r["key"]: r for r in current}
    added = [r for k, r in new.items() if k not in old]
    removed = [r for k, r in old.items() if k not in new]
    out = []
    for row in added:
        before = next((r for r in removed if r.get("identity") == row["identity"]), None)
        if before is None:
            out.append(f"确认项新增：{row['text']}")
        else:
            removed.remove(before)
            out.append(f"确认项改变：{before['text']} → {row['text']}")
    return out + [f"确认项减少：{r['text']}" for r in removed]
