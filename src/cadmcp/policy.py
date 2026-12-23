"""策略：哪些操作允许、提交前必须通过哪些检查、哪些路径可读可写。"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from . import output_areas
from .errors import POLICY_DENIED, CadError
from .mounting_policy import MountingBaseline, parse_baselines, project_key
from .drawing_delivery import DeliveryBaseline, parse_delivery_baselines
from .textfile import read_user_text


def _mode(m: str) -> str:
    if m not in ("update", "report", "frozen"):
        raise CadError(POLICY_DENIED, f"dependents mode must be update/report/frozen, got {m!r}")
    return m


def _drawing_baselines(rows) -> dict[str, dict]:
    if not isinstance(rows, list):
        raise ValueError("expected a list of drawing study baselines")
    result = {}
    for row in rows:
        project = row.get("project") if isinstance(row, dict) else None
        if not isinstance(project, str) or not project_key(project) or project_key(project) in result:
            raise ValueError("expected a unique project per drawing study baseline")
        result[project_key(project)] = row
    return result


@dataclass
class Policy:
    workspace_root: Path
    release_root: Path
    read_allow: list[Path] = field(default_factory=list)
    allow_upgrade_save: bool = False
    commit_requires: list[str] = field(default_factory=lambda: ["regen_ok", "rules_no_error", "drawings_no_error",
                                                                 "edits_ok", "interference_clear"])
    native_call_enabled: bool = False
    # 带图纸的发布是否必须有工程师的图纸签署。None = 真实 CAD 目标要求、模拟目标不要求
    require_drawing_signature: bool | None = None
    # 加载策略文件时发现的问题，写进启动日志和发布结果
    notices: list[str] = field(default_factory=list)
    mass_tolerance: float = 0.03
    writeback_allow: list[Path] = field(default_factory=list)  # 允许把发布结果回写的原位置（共享盘/PDM 检出目录）
    max_import_dependents: int = 10000  # 修改共用件时自动纳入的引用文件上限
    # 修改共用件时对引用文件的处理，按目录区分（最长路径匹配）：update 跟着改 / report 只报告 / frozen 已定版（拒绝直接改）
    dependents_mode: str = "update"
    dependents_rules: list[tuple[Path, str]] = field(default_factory=list)
    # BOM 导出：自定义列映射 / 编码规则 / ERP 已有物料编码表（CSV：图号或库编码, ERP 编码）
    bom_profiles: dict[str, dict] = field(default_factory=dict)
    bom_code_rules: dict[str, str] = field(default_factory=dict)
    bom_code_map: Path | None = None
    step_validator_config: Path | None = None
    mounting_baselines: tuple[MountingBaseline, ...] = ()
    drawing_study_baselines: dict[str, dict] = field(default_factory=dict)
    drawing_delivery_baselines: dict[str, DeliveryBaseline] = field(default_factory=dict)

    def delivery_for(self, project: str) -> DeliveryBaseline | None:
        return self.drawing_delivery_baselines.get(project_key(project))

    def drawing_baseline_for(self, project: str) -> dict | None:
        return self.drawing_study_baselines.get(project_key(project))

    def mounting_for(self, project: str) -> tuple[MountingBaseline, ...]:
        return tuple(b for b in self.mounting_baselines if project_key(b.project) == project_key(project))

    @classmethod
    def load(cls, path: str | Path | None, workspace_root: str | Path | None = None) -> "Policy":
        data = yaml.safe_load(read_user_text(path)) if path else {}
        if not isinstance(data, dict):
            raise ValueError(f"policy file {path} is empty or not a key/value mapping 策略文件为空或内容不是键值对：{path}")
        ws = Path(workspace_root or data.get("workspace_root") or Path.home() / "cadmcp" / "workspaces")
        rel = Path(data.get("release_root") or ws.parent / "releases")
        requires = list(data.get("commit_requires", cls.__dataclass_fields__["commit_requires"].default_factory()))
        notices = []
        if data.get("disable_interference_gate") is True:
            requires = [gate for gate in requires if gate != "interference_clear"]
            notices.append("策略文件关闭了装配实体干涉门（disable_interference_gate）")
        elif "interference_clear" not in requires:
            requires.append("interference_clear")
            notices.append("策略文件的 commit_requires 没有列 interference_clear，已自动加上；"
                           "确要关闭须写 disable_interference_gate: true")
        signature = data.get("require_drawing_signature")
        if signature is not None and not isinstance(signature, bool):
            raise ValueError("require_drawing_signature must be true, false or omitted")
        if signature is False:
            notices.append("策略文件关闭了图纸签署要求（require_drawing_signature: false）")
        for notice in notices:
            logging.getLogger(__name__).warning(notice)
        return cls(
            require_drawing_signature=signature, notices=notices,
            workspace_root=ws.resolve(), release_root=rel.resolve(),
            mounting_baselines=parse_baselines(data.get("mounting_baselines", [])),
            drawing_study_baselines=_drawing_baselines(data.get("drawing_study_baselines", [])),
            drawing_delivery_baselines=parse_delivery_baselines(data.get("drawing_delivery_baselines", [])),
            read_allow=[Path(p).resolve() for p in data.get("read_allow", [])],
            allow_upgrade_save=bool(data.get("allow_upgrade_save", False)),
            commit_requires=requires,
            native_call_enabled=bool(data.get("native_call_enabled", False)),
            mass_tolerance=float(data.get("mass_tolerance", 0.03)),
            writeback_allow=[Path(p).resolve() for p in data.get("writeback_allow", [])],
            max_import_dependents=int(data.get("max_import_dependents", 10000)),
            dependents_mode=_mode(data.get("dependents_mode", "update")),
            dependents_rules=[(Path(r["dir"]).resolve(), _mode(r["mode"])) for r in data.get("dependents_rules", [])],
            bom_profiles=dict(data.get("bom_profiles", {})),
            bom_code_rules=dict(data.get("bom_code_rules", {})),
            bom_code_map=Path(data["bom_code_map"]).resolve() if data.get("bom_code_map") else None,
            step_validator_config=(Path(path).resolve().parent / data["step_validator_config"]).resolve()
            if data.get("step_validator_config") else None,
        )

    @staticmethod
    def _under(p: Path, roots: list[Path]) -> bool:
        p = p.resolve()
        return any(p == r or r in p.parents for r in roots)

    def session_areas(self) -> list[Path]:
        """指定输出目录里各会话的模型图纸、导出目录。"""
        return output_areas.existing(self.workspace_root, "sessions")

    def release_areas(self) -> list[Path]:
        """指定输出目录里本平台创建的 发布/<项目> 目录。"""
        return output_areas.existing(self.workspace_root, "releases")

    def release_roots(self) -> list[Path]:
        """所有发布根：默认的 release_root 加各输出目录的 发布/。"""
        return list(dict.fromkeys([self.release_root, *(p.parent for p in self.release_areas())]))

    def writable_roots(self) -> list[Path]:
        return [self.workspace_root, self.release_root, *self.session_areas(), *self.release_areas()]

    def check_read(self, p: Path) -> None:
        if not self._under(p, self.read_allow) and not self._under(p, self.writable_roots()):
            raise CadError(POLICY_DENIED, f"reading {p} is not allowed",
                           hint="路径需在 policy.read_allow 中（设计库/PDM 检出目录）")

    def dependents_mode_for(self, p: Path) -> str:
        p = p.resolve()
        best = None
        for d, mode in self.dependents_rules:
            if (p == d or d in p.parents) and (best is None or len(d.parts) > len(best[0].parts)):
                best = (d, mode)
        return best[1] if best else self.dependents_mode

    def check_writeback(self, p: Path) -> None:
        if not self._under(p, self.writeback_allow):
            raise CadError(POLICY_DENIED, f"writing back to {p} is not allowed",
                           hint="管理员在 policy.writeback_allow 中加入该目录后才能回写；否则请人工把发布目录的文件放回原处")

    def check_write(self, p: Path) -> None:
        roots = self.writable_roots()
        if not self._under(p, roots):
            raise CadError(POLICY_DENIED, f"writing {p} is not allowed", hint="只能写入工作区、发布目录或本会话的输出目录")
        if self._under(p, self.read_allow) and not self._under(p, roots):
            raise CadError(POLICY_DENIED, f"{p} is in a protected source location")
