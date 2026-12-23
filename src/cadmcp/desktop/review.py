"""“设计审核”页背后的逻辑，不依赖 Qt。审查内容、校验和保存全部走 design/approval.py，这里只做界面适配。"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ..design import approval
from ..design.store import Project, design_root
from ..errors import CadError
from ..policy import Policy
from ..textfile import read_user_text

GATE_TITLES = {"requirements": "需求", "concept": "方案", "drawings": "图纸"}
_NEEDS = {"requirements": ("inputs", "requirements"), "concept": ("inputs", "requirements", "stations", "concept")}


def projects_root(node_config: str = "", workspace: str = "") -> Path:
    """与 cadmcp design approve 相同的取法：node.yaml 的 design_dir，否则工作区旁的 design/。"""
    cfg = yaml.safe_load(read_user_text(node_config)) if node_config else {}
    cfg = cfg or {}
    rules = Policy.load(cfg.get("policy"), workspace or cfg.get("workspace_root"))
    return design_root(cfg, rules.workspace_root)


def project_names(root: Path) -> list[str]:
    if not root.is_dir():
        return []
    return sorted({p.parent.name for pattern in ("*/inputs.json", f"*/{approval.PACKAGE}.json")
                   for p in root.glob(pattern)})


def overview(root: Path, name: str) -> dict[str, Any]:
    """一个项目三道门的状态（单件/改图发布只有图纸门）。signable = 现在打开审查不会被拒绝。"""
    try:
        project = approval.open_project(root, name, "drawings")
        if not (project.path / "inputs.json").is_file():
            return dict(name=name, gates={"drawings": _drawings(project, approval.drawing_status(project))}, error="")
        findings, derived = approval.run(project)
        statuses = approval.statuses(project, derived, findings)
        gates = {}
        for gate, needs in _NEEDS.items():
            row = dict(statuses[gate])
            ready = all(project.get(kind) for kind in needs)
            blocked = len(approval.blockers(findings, gate)) if ready else 0
            row["signable"] = (row["status"] != "valid" and ready and not blocked
                               and (gate != "concept" or statuses["requirements"]["status"] == "valid"))
            row["note"] = ("缺少对象，尚不能审查" if not ready else f"{blocked} 项错误或未决项拦截" if blocked else "")
            gates[gate] = row
        gates["drawings"] = _drawings(project, statuses["drawings"])
        return dict(name=name, gates=gates, error="")
    except CadError as exc:
        return dict(name=name, gates={}, error=exc.message)


def _drawings(project: Project, status: dict[str, Any]) -> dict[str, Any]:
    record = project.get(approval.PACKAGE)
    row = dict(status, signable=False, note="尚未生成签审包")
    if record:
        row["note"] = ""
        if row["status"] != "valid":
            try:
                approval.open_review(project, "drawings")
                row["signable"] = True
            except CadError as exc:
                row["note"] = exc.message
        row["optional"] = not record["value"]["required"]
    return row


def overviews(root: Path) -> list[dict[str, Any]]:
    return [overview(root, name) for name in project_names(root)]


def describe(row: dict[str, Any]) -> str:
    text = {"unsigned": "未签", "valid": "有效", "invalid": "已失效"}[row["status"]]
    if row["status"] == "valid":
        return f"{text}（{row['by']} {row['at'][:16].replace('T', ' ')} UTC）"
    if row["status"] == "invalid":
        return f"{text}：变化的对象 " + "、".join(row.get("changed", []))
    return text + ("，可审查签署" if row["signable"] else f"（{row['note']}）" if row["note"] else "")


@dataclass
class Opened:
    """打开一次审查：当时看到的内容。签署时拿它核对，对象变了就拒签。"""

    project: Project
    review: approval.Review
    text: str = ""

    @property
    def code(self) -> str:
        return approval.token_of(self.project, self.review)


def open_review(root: Path, name: str, gate: str) -> Opened:
    project = approval.open_project(root, name, gate)
    review = approval.open_review(project, gate)
    lines = [f"项目 {project.name}，审批门 {gate}（{GATE_TITLES[gate]}）"]
    approval.report(project, review, details=True, emit=lines.append)
    if changed := [r for r in review.pending if r.get("changed")]:
        lines.append(f"自上次签署后有变化、须重新确认：{len(changed)} 条")
        lines += [f"  {r['text']}" for r in changed]
    if carried := review.carried:
        lines.append(f"沿用上次签署的确认（内容未变）：{len(carried)} 条")
        lines += [f"  {r['text']}\n    理由：{r['reason']}（{r['by']} {r['at']}）" for r in carried]
    return Opened(project, review, "\n".join(lines))


@dataclass
class Form:
    """界面上填好的回答，按 approval.Answers 交给签署逻辑。没选的项就是空回答，会被拒签。"""

    decisions: dict[str, str] = field(default_factory=dict)  # 条目 key → “接受”/“退回”
    reasons: dict[str, str] = field(default_factory=dict)
    limits_accepted: bool = False
    code: str = ""

    def show(self, line: str) -> None:
        pass

    def decide(self, number: int, total: int, row: dict[str, Any]) -> str:
        return self.decisions.get(row["key"], "")

    def reason(self, number: int, total: int, row: dict[str, Any]) -> str:
        return self.reasons.get(row["key"], "")

    def limits(self, rows: list[dict[str, Any]]) -> str:
        return "接受" if self.limits_accepted else ""

    def token(self, token: str) -> str:
        return self.code


def drawing_files(opened: Opened) -> list[Path]:
    return approval.drawing_files(opened.project)


def sign(opened: Opened, by: str, form: Form) -> dict[str, Any]:
    """只由审核页的签署按钮调用。MCP / HTTP 层不得引用本模块。"""
    return approval.submit(opened.project, by, opened.review, form)


class Pending:
    """新出现的待签项目只提醒一次：同一项目同一道门，签过（状态有效）之后再次待签才重新提醒。"""

    def __init__(self, path: Path):
        self.path = path

    def new(self, rows: list[dict[str, Any]]) -> list[tuple[str, str]]:
        import json

        try:
            seen = set(json.loads(self.path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            seen = set()
        out, now = [], set(seen)
        for row in rows:
            for gate, state in row["gates"].items():
                key = f"{row['name']}/{gate}"
                if state["status"] == "valid":
                    now.discard(key)
                elif state["signable"] and not state.get("optional") and key not in now:
                    now.add(key)
                    out.append((row["name"], gate))
        if now != seen:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(sorted(now), ensure_ascii=False), encoding="utf-8")
        return out
