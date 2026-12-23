"""能力库目录：汇总各来源。来源提供 entries()、read(id)，有可执行方法的另提供 methods()。

内置来源之外，外部包用 entry point 组 cadmcp.registry 挂条目（总是加载）。
项目专用内容走项目包（cadmcp.projects），只在挂载时加载。"""
from __future__ import annotations

import importlib
from collections.abc import Iterable
from importlib.metadata import entry_points
from importlib.util import find_spec
from typing import Any

from ..errors import REF_NOT_FOUND, SPEC_INVALID, CadError
from ..projects import mounted
from .model import Entry, Method

ENTRY_POINT_GROUP = "cadmcp.registry"
# 尚未提供的内置来源跳过；存在但导入出错照常抛出。
BUILTIN = ("methods", "general", "specs", "modules", "cards")


def default_sources() -> list[Any]:
    sources: list[Any] = [importlib.import_module(f"{__package__}.{name}") for name in BUILTIN
                          if find_spec(f"{__package__}.{name}") is not None]
    for ep in sorted(entry_points(group=ENTRY_POINT_GROUP), key=lambda ep: ep.name):
        try:
            sources.append(ep.load())
        except Exception as exc:  # noqa: BLE001 — 插件导入失败要指明是哪一个
            raise CadError(SPEC_INVALID, f"能力库插件 {ep.name} 加载失败：{type(exc).__name__}: {exc}") from exc
    sources += [source for pack in mounted() for source in pack.library]
    return sources


class Catalog:
    def __init__(self, sources: Iterable[Any]):
        self.entries: dict[str, Entry] = {}
        self.methods: dict[str, Method] = {}
        self._source: dict[str, Any] = {}
        for source in sources:
            methods = {m.entry.id: m for m in getattr(source, "methods", list)()}
            for entry in source.entries():
                if entry.id in self.entries:
                    raise CadError(SPEC_INVALID, f"能力库条目 id 重复：{entry.id}")
                if entry.kind == "method":
                    if entry.id not in methods:
                        raise CadError(SPEC_INVALID, f"方法条目 {entry.id} 没有可执行定义")
                    self.methods[entry.id] = methods[entry.id]
                self.entries[entry.id] = entry
                self._source[entry.id] = source

    def get(self, entry_id: str) -> Entry:
        if entry_id not in self.entries:
            raise CadError(REF_NOT_FOUND, f"能力库没有条目 {entry_id}", hint="用 cad_find 检索条目 id")
        return self.entries[entry_id]

    def read(self, entry_id: str) -> dict[str, Any]:
        self.get(entry_id)
        return self._source[entry_id].read(entry_id)


_catalog: Catalog | None = None


def catalog() -> Catalog:
    global _catalog
    if _catalog is None:
        _catalog = Catalog(default_sources())
    return _catalog


def use(value: Catalog | None) -> None:
    """替换进程内目录（测试、挂项目包）；None 表示下次按默认来源重建。"""
    global _catalog
    _catalog = value
