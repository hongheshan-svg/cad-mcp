"""安装版首次运行：找本机 SolidWorks，生成节点配置和访问策略；准备 pywin32 的类型库缓存目录。

只生成、不覆盖：用户改过的文件原样保留（升级安装也一样）。唯一例外是当时没装 SolidWorks 生成的
模拟目标配置——内容没被改过、后来装上了 SolidWorks，就换成 SolidWorks 目标。"""
from __future__ import annotations

import logging
import re
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..licensing import config_dir
from ..textfile import read_user_text
from ..versioning import SW_PROGID

log = logging.getLogger("cadmcp")


def _registered(progid: str) -> bool:
    import winreg  # noqa: PLC0415

    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, progid + r"\CLSID"):
            return True
    except OSError:
        return False


def detect_solidworks(registered: Callable[[str], bool] | None = None) -> list[str]:
    """本机 COM 注册过的 SolidWorks 年份，新的在前。只查注册表，不启动 SolidWorks。"""
    if registered is None:
        if sys.platform != "win32":
            return []
        registered = _registered
    return sorted((year for year, progid in SW_PROGID.items() if registered(progid)), reverse=True)


def unsupported_solidworks(registered: Callable[[str], bool] | None = None) -> bool:
    """本机装了 SolidWorks，但版本不在支持范围内（更新或更旧）。"""
    if registered is None:
        if sys.platform != "win32":
            return False
        registered = _registered
    known = set(SW_PROGID.values())
    return any(registered(p) for n in range(20, 45) if (p := f"SldWorks.Application.{n}") not in known)


def _stale_version(text: str, versions: list[str], root: Path, policy: Path) -> bool:
    """自动生成后没改过、但写的那个版本已经卸载（例如升级了 SolidWorks）。"""
    found = re.search(r"^    version: '(\d{4})'$", text, re.M)
    if not found or found[1] in versions:
        return False
    plain = "".join(line for line in text.splitlines(True) if not line.startswith("# 本机还注册了"))
    return plain == node_config_text([found[1]], root, policy)


def data_dir() -> Path:
    """工作区、输入目录、设计项目的上级目录（与 Policy 默认工作区一致）。卸载和升级都不碰这里。"""
    return Path.home() / "cadmcp"


def node_config_text(versions: list[str], root: Path, policy: Path) -> str:
    q = lambda p: "'" + str(p).replace("'", "''") + "'"  # noqa: E731  YAML 单引号串：反斜杠原样
    head = ("# CadMCP 节点配置。首次运行时按本机检测结果生成，之后不会覆盖；改完后重启服务生效。\n"
            f"node_id: local\nworkspace_root: {q(root / 'workspaces')}\npolicy: {q(policy)}\n")
    if not versions:
        return head + ("# 没有检测到 SolidWorks：下面是模拟目标，只出预览。装好 SolidWorks 后重启 CadMCP。\n"
                       "workers:\n"
                       "  - { id: mock-sw2024, adapter: mock, cad: solidworks, version: '2024' }\n")
    year = versions[0]
    others = f"# 本机还注册了 SolidWorks {', '.join(versions[1:])}，要换版本就改 id 和 version。\n" if versions[1:] else ""
    return head + others + (
        "workers:\n"
        f"  - id: sw{year}\n    adapter: solidworks\n    cad: solidworks\n    version: '{year}'\n"
        "    visible: true\n    holes_via: cut\n"
        "    templates: {}   # 公司图框模板见 docs/WINDOWS_TEST.md\n")


def policy_text(root: Path) -> str:
    q = lambda p: "'" + str(p).replace("'", "''") + "'"  # noqa: E731
    return ("# CadMCP 访问策略。首次运行时生成，之后不会覆盖。\n"
            "# read_allow：除工作区和发布目录外，允许读取的目录。产品 STEP、工艺表放进下面的 inputs 目录，\n"
            "# 或在这里加上你自己的设计库目录。\n"
            f"read_allow:\n  - {q(root / 'inputs')}\n")


def ensure_config(settings: Any, *, directory: Path | None = None, root: Path | None = None,
                  versions: list[str] | None = None) -> Path | None:
    """设置里没指定节点配置时，生成默认的 node.yaml / policy.yaml 并记入设置。返回生成或沿用的节点配置。"""
    directory = directory or config_dir()
    node, policy = directory / "node.yaml", directory / "policy.yaml"
    if settings.node_config and Path(settings.node_config) != node:
        return Path(settings.node_config)  # 用户指定了自己的配置
    root = root or data_dir()
    versions = detect_solidworks() if versions is None else versions
    directory.mkdir(parents=True, exist_ok=True)
    (root / "inputs").mkdir(parents=True, exist_ok=True)
    if not policy.exists():
        policy.write_text(policy_text(root), encoding="utf-8")
    text = node_config_text(versions, root, policy)
    if not node.exists():
        node.write_text(text, encoding="utf-8")
    elif versions and ((old := read_user_text(node)) == node_config_text([], root, policy)
                       or _stale_version(old, versions, root, policy)):
        node.write_text(text, encoding="utf-8")
    if settings.node_config != str(node):
        settings.node_config = str(node)
        settings.save()
    return node


def prepare_com_cache() -> None:
    """pywin32 把 SolidWorks 类型库的生成代码写进 win32com/gen_py，安装目录（Program Files）不可写。
    改到用户配置目录；必须在第一次导入 win32com.client.gencache 之前调用。非 Windows 什么也不做。"""
    if sys.platform != "win32":
        return
    try:
        import win32com  # noqa: PLC0415
    except ImportError:
        return
    cache = config_dir() / "gen_py"
    cache.mkdir(parents=True, exist_ok=True)
    win32com.__gen_path__ = str(cache)
    win32com.gen_py.__path__ = [str(cache)]
    try:
        from win32com.client import gencache  # noqa: PLC0415
    except Exception:  # noqa: BLE001  索引文件写到一半被中断会损坏，pywin32 自己不处理：清掉重新生成
        log.warning("类型库缓存损坏，已清空重建", exc_info=True)
        shutil.rmtree(cache, ignore_errors=True)
        cache.mkdir(parents=True, exist_ok=True)
        for name in [n for n in sys.modules if n == "win32com.client" or n.startswith("win32com.client.")]:
            del sys.modules[name]
        from win32com.client import gencache  # noqa: PLC0415

    gencache.is_readonly = False
