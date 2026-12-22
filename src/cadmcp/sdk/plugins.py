"""第三方适配器加载：入口点（pyproject.toml 的 [project.entry-points."cadmcp.adapters"]）或 `包.模块:类名`。"""
from __future__ import annotations

import importlib
from importlib.metadata import entry_points
from typing import Any

from ..errors import TARGET_UNAVAILABLE, CadError

ENTRY_POINT_GROUP = "cadmcp.adapters"


def resolve(kind: str) -> Any:
    """入口名或 `包.模块:类名` → 适配器类（或工厂函数）。"""
    if ":" in kind:
        module, _, attr = kind.partition(":")
        try:
            obj = importlib.import_module(module)
            for part in attr.split("."):
                obj = getattr(obj, part)
            return obj
        except (ImportError, AttributeError) as exc:
            raise CadError(TARGET_UNAVAILABLE, f"无法加载适配器 {kind}：{exc}",
                           hint="检查包是否已安装到运行 cadmcp 的同一环境、模块和类名是否正确") from exc
    found = [ep for ep in entry_points(group=ENTRY_POINT_GROUP) if ep.name == kind]
    if not found:
        known = sorted(ep.name for ep in entry_points(group=ENTRY_POINT_GROUP))
        raise CadError(TARGET_UNAVAILABLE, f"unknown adapter {kind!r}",
                       hint=f"内置：mock/solidworks/creo/inventor/nx/solidedge/catia/freecad/solvespace；"
                            f"已安装插件：{known or '无'}；也可写 包.模块:类名")
    try:
        return found[0].load()
    except Exception as exc:  # noqa: BLE001 — 插件导入失败不能让服务崩溃
        raise CadError(TARGET_UNAVAILABLE, f"适配器插件 {kind} 加载失败：{type(exc).__name__}: {exc}") from exc


def load_adapter(cfg: dict[str, Any]) -> Any:
    """按节点配置创建第三方适配器：类 → cls(version, **options)；函数 → factory(cfg)。"""
    from ..adapters.base import CadAdapter

    obj = resolve(cfg["adapter"])
    if isinstance(obj, type):
        if not issubclass(obj, CadAdapter):
            raise CadError(TARGET_UNAVAILABLE, f"{cfg['adapter']} 不是 cadmcp.sdk.CadAdapter 的子类")
        adapter = obj(str(cfg.get("version", "")), **(cfg.get("options") or {}))
    else:
        adapter = obj(cfg)
    if not isinstance(adapter, CadAdapter):
        raise CadError(TARGET_UNAVAILABLE, f"{cfg['adapter']} 返回的不是 CadAdapter 实例")
    return adapter
