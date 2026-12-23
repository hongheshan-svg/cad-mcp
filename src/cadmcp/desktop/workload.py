"""“工作量”页：从正式发布的归档统计已完成的工作量。只读 change_report.json 和同目录的 spec，不改任何文件。

口径：新做 = 某个零件 / 装配 / 图纸第一次发布；改版 = 再次发布且内容有变化（只换版本号重发的不计）。
没有发布的不算完成；模拟目标的发布单独计数。"""
from __future__ import annotations

import json
import logging
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import yaml

from ..policy import Policy
from ..textfile import read_user_text

log = logging.getLogger("cadmcp")
KINDS = {"part": "零件", "assembly": "装配", "drawing": "图纸"}
SIMULATED = {".mprt", ".masm", ".mdrw"}
SUFFIXES = {".sldprt": "part", ".sldasm": "assembly", ".slddrw": "drawing", ".prt": "part", ".asm": "assembly", ".drw": "drawing"}
PERIODS = (("全部", "all"), ("本月", "month"), ("近 30 天", "30d"), ("今年", "year"))


@dataclass(frozen=True)
class Release:
    project: str
    revision: str
    day: str  # YYYY-MM-DD
    simulated: bool
    new: Counter = field(default_factory=Counter)      # 按 KINDS 计数
    revised: Counter = field(default_factory=Counter)


@dataclass
class Totals:
    projects: set[str] = field(default_factory=set)
    releases: int = 0
    new: Counter = field(default_factory=Counter)
    revised: Counter = field(default_factory=Counter)

    def add(self, r: Release) -> None:
        self.projects.add(r.project)
        self.releases += 1
        self.new.update(r.new)
        self.revised.update(r.revised)

    def cells(self) -> list[str]:
        """发布次数、新做零件 / 装配 / 图纸、改版零件 / 装配 / 图纸。"""
        return [str(n) for n in (self.releases, *(self.new[k] for k in KINDS), *(self.revised[k] for k in KINDS))]


def _policy(node_config: str, workspace: str) -> Policy:
    cfg = (yaml.safe_load(read_user_text(node_config)) if node_config else {}) or {}
    return Policy.load(cfg.get("policy"), workspace or cfg.get("workspace_root"))


def release_root(node_config: str = "", workspace: str = "") -> Path:
    return _policy(node_config, workspace).release_root


def release_projects(node_config: str = "", workspace: str = "") -> list[Path]:
    """各指定输出目录里本平台创建的 发布/<项目> 目录。"""
    return _policy(node_config, workspace).release_areas()


def _content(folder: Path, name: str) -> dict[str, Any] | None:
    try:
        spec = json.loads((folder / f"{name}.spec.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(spec, dict):
        for key in ("title_block", "revisions"):  # 发布时填写的版本、日期、签名和更改记录
            spec.pop(key, None)
        return spec
    return None


def _file(path: Any) -> str:
    """不分大小写的文件名；Creo 的版本后缀（.prt.5）去掉。"""
    return re.sub(r"\.\d+$", "", Path(str(path).replace("\\", "/")).name.casefold())


def _edited(report: dict[str, Any]) -> set[str]:
    """直接修改过的原生文件，以及随之更新的图纸。"""
    files = set()
    for e in report.get("edits") or []:
        rows = [e, *(e.get("refreshed") or []), *(e.get("additional_part_edits") or {}).values()]
        files.update(_file(r["file"]) for r in rows if r.get("file"))
    return files


def _day(report: dict[str, Any], manifest: Path) -> str:
    for entry in reversed(report.get("revision_history") or []):
        if entry.get("rev") == report.get("revision") and entry.get("date"):
            return str(entry["date"])[:10]
    times = [str(h["t"]) for h in report.get("history") or [] if h.get("t")]
    return times[-1][:10] if times else date.fromtimestamp(manifest.stat().st_mtime).isoformat()


def _started(report: dict[str, Any]) -> str:
    times = [str(h["t"]) for h in report.get("history") or [] if h.get("t")]
    return times[-1] if times else ""


def scan(root: Path, projects: Iterable[Path] = ()) -> tuple[list[Release], int]:
    """所有发布（按时间先后）和读不出来的归档个数。"""
    found, bad = [], 0
    manifests = list(root.glob("*/*/change_report.json")) if root.is_dir() else []
    manifests += [manifest for project in projects for manifest in project.glob("*/change_report.json")]
    for manifest in manifests:
        if manifest.parent.name.startswith("."):  # 正在写入的临时目录
            continue
        try:
            report = json.loads(manifest.read_text(encoding="utf-8"))
            models = [(m["kind"], m["name"]) for m in report["models"] if m["kind"] in KINDS]
            found.append(((_day(report, manifest), _started(report)), manifest, report, models, _edited(report)))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            log.warning("工作量统计：发布归档读不出来 %s", manifest)
            bad += 1
    found.sort(key=lambda row: (row[0], str(row[1])))
    seen: dict[tuple[str, str, str], dict[str, Any] | None] = {}
    releases = []
    for (day, _), manifest, report, models, edited in found:
        folder, project = manifest.parent, manifest.parent.parent.name
        files = list((report.get("published_files") or {}).values()) + list(report.get("native_sha256") or {})
        simulated = any(Path(str(f)).suffix.casefold() in SIMULATED for f in files)
        built = {(h.get("args") or {}).get("name") for h in report.get("history") or []}
        published = report.get("published_files") or {}
        new, revised, changed = Counter(), Counter(), set()
        # 先看零件和装配：模型变了，它的图纸也算改版
        for kind, name in sorted(set(models), key=lambda m: m[0] == "drawing"):
            key, content = (str(simulated), project, f"{kind}:{name}"), _content(folder, name)
            touched = _file(published.get(name, "")) in edited
            if key not in seen:
                if report.get("base_delivery") and name not in built:
                    pass  # 从别处接收的旧版本里原有的，不是这里做的
                else:
                    new[kind] += 1
            elif touched or content != seen[key] or (kind == "drawing" and (content or {}).get("model") in changed):
                revised[kind] += 1
                changed.add(name)
            seen[key] = content
        for file in edited - {_file(f) for f in published.values()}:  # 直接改已有的 SolidWorks / Creo 文件
            if kind := SUFFIXES.get(Path(file).suffix):
                revised[kind] += 1
        releases.append(Release(project, str(report.get("revision", folder.name)), day, simulated, new, revised))
    return releases, bad


def since(period: str, today: date) -> str:
    return {"month": today.replace(day=1), "30d": today - timedelta(days=29),
            "year": today.replace(month=1, day=1)}.get(period, date.min).isoformat()


def summarize(releases: Iterable[Release], start: str = "") -> tuple[Totals, dict[str, Totals], dict[str, Totals], int]:
    """合计、按月（新的在前）、按项目（最近发布的在前）、没有计入的模拟发布次数。"""
    total, months, projects, simulated = Totals(), {}, {}, 0
    for r in sorted(releases, key=lambda r: r.day, reverse=True):
        if r.day < start:
            continue
        if r.simulated:
            simulated += 1
            continue
        for t in (total, months.setdefault(r.day[:7], Totals()), projects.setdefault(r.project, Totals())):
            t.add(r)
    return total, months, projects, simulated
