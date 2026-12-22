"""项目包挂载约定。

项目专用内容做成单独的分发包，用 entry point 组 ``cadmcp.projects`` 声明一个 ``ProjectPack``：
``<项目名> = "<导入包>:PACK"``。通用包不含任何项目内容。

已安装项目包的旧工具总是注册到完整目录。文档、能力库条目和模板目录只对“已挂载”的项目包生效：
默认挂载全部已安装包，core 目录启动时只挂载 ``--project-pack`` 指定的包。

本模块还把旧导入路径 ``cadmcp.projects.<项目名>[.子模块]`` 指到对应项目包。
项目包里的代码（含模板目录的 sizing.py）会在本进程执行，因此只信任已安装的包。
"""
from __future__ import annotations

import importlib
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from importlib.abc import Loader, MetaPathFinder
from importlib.machinery import ModuleSpec
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

from ..errors import SPEC_INVALID, CadError

ENTRY_POINT_GROUP = "cadmcp.projects"


@dataclass(frozen=True)
class ProjectPack:
    name: str
    register: Callable[[Any], None] | None = None  # 参数是 gateway.server 模块，注册旧工具
    docs: Path | None = None  # 专题 Markdown，并入 cad_get_workflow
    library: tuple[Any, ...] = ()  # 能力库来源：entries()、read(id)，可选 methods()
    modules: Path | None = None  # 机构模板目录


_mounted: frozenset[str] | None = None  # None 表示全部已安装包


def _entry_points() -> dict[str, Any]:
    return {ep.name: ep for ep in entry_points(group=ENTRY_POINT_GROUP)}


def missing_message(name: str, what: str) -> str:
    return f"{what} 属于项目包 cadmcp-{name}，当前环境没有安装。请先安装该包（uv pip install cadmcp-{name}）"


def installed() -> list[ProjectPack]:
    packs = []
    for name, ep in sorted(_entry_points().items()):
        try:
            pack = ep.load()
        except Exception as exc:  # noqa: BLE001 — 插件导入失败要指明是哪一个
            raise CadError(SPEC_INVALID, f"项目包 {name} 加载失败：{type(exc).__name__}: {exc}") from exc
        if not isinstance(pack, ProjectPack) or pack.name != name:
            raise CadError(SPEC_INVALID, f"项目包 {name} 的 entry point 应指向同名 ProjectPack")
        packs.append(pack)
    return packs


def mount(names: Sequence[str] | None) -> None:
    """限定挂载的项目包。None 恢复为全部已安装包，空序列表示不挂载。"""
    global _mounted
    if names is not None:
        known = _entry_points()
        if unknown := [n for n in names if n not in known]:
            raise ValueError(missing_message(unknown[0], f"--project-pack {unknown[0]}"))
    _mounted = None if names is None else frozenset(names)
    from ..registry import catalog

    catalog.use(None)


def mounted() -> list[ProjectPack]:
    return [p for p in installed() if _mounted is None or p.name in _mounted]


def register_tools(server: Any) -> None:
    for pack in installed():
        if pack.register is not None:
            pack.register(server)


class _Alias(MetaPathFinder, Loader):
    """``cadmcp.projects.<名>...`` 与项目包里的模块是同一个对象，测试打补丁两条路径都生效。"""

    def find_spec(self, fullname, path=None, target=None):
        if not fullname.startswith(__name__ + "."):
            return None
        head = fullname[len(__name__) + 1:].partition(".")[0]
        if head not in _entry_points():
            raise ModuleNotFoundError(missing_message(head, fullname), name=fullname)
        return ModuleSpec(fullname, self)

    def exec_module(self, module):
        head, _, rest = module.__name__[len(__name__) + 1:].partition(".")
        real = _entry_points()[head].value.partition(":")[0]
        sys.modules[module.__name__] = importlib.import_module(f"{real}.{rest}" if rest else real)


sys.meta_path.insert(0, _Alias())


def load_module(project: str, name: str) -> Any:
    """旧的顶层导入路径（cadmcp.<name>）取项目包里的模块；没装时说明要装哪个包。"""
    if project not in _entry_points():
        raise ModuleNotFoundError(missing_message(project, f"cadmcp.{name}"), name=f"cadmcp.{name}")
    return importlib.import_module(f"{__name__}.{project}.{name}")
