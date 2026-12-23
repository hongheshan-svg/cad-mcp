"""导出诊断包：出问题时一次打包日志和环境信息，去掉令牌、授权码。"""
from __future__ import annotations

import json
import platform
import re
import shutil
import sys
import zipfile
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import __version__, licensing
from . import provision
from .core import Settings, log_path

_LICENSE = re.compile(r"CADMCP1\.[A-Za-z0-9_\-=.]+")
_ADDRESS = re.compile(r"(/mcp/)[A-Za-z0-9_\-]{16,}")
_BEARER = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9_\-.]{8,}")
_SECRET = re.compile(r"(?im)^(\s*[\w\-]*(?:token|password|passwd|secret|api_?key)[\w\-]*\s*[:=]\s*).+$")
_RECENT_FILES = 20  # 操作记录只带最近的
_MAX_FILE = 20_000_000

_README = """CadMCP 诊断包

内容：日志、运行环境、程序设置、CAD 节点配置、最近的操作记录。
操作记录里有零件名称、尺寸和本机文件路径，不含模型和图纸文件。
访问令牌和授权码已经去掉。发给别人之前可以先打开看一遍。
"""


def environment(settings: Settings) -> dict[str, Any]:
    """版本、系统、权限、装了哪些 SolidWorks。单项查不到就写原因，不影响其他项。"""
    def ask(work):
        try:
            return work()
        except Exception as exc:  # noqa: BLE001
            return f"查不到（{type(exc).__name__}: {exc}）"

    def elevated():
        if sys.platform != "win32":
            return False
        from ..win_processes import elevated_by_uac
        return elevated_by_uac()

    def free_gb():
        root = Path(settings.workspace or Path.home())
        while not root.exists():
            root = root.parent
        return round(shutil.disk_usage(root).free / 1e9, 1)

    return {"cadmcp": __version__, "packaged": licensing.is_packaged(), "system": ask(platform.platform),
            "python": platform.python_version(), "administrator": ask(elevated),
            "solidworks": ask(provision.detect_solidworks), "free_disk_gb": ask(free_gb),
            "port": settings.port, "tool_profile": settings.tool_profile, "client_mode": settings.client_mode,
            "debug_log": settings.debug_log}


def redact(text: str, settings: Settings) -> str:
    if settings.token:
        text = text.replace(settings.token, "<令牌>")
    return _BEARER.sub(r"\1<令牌>", _ADDRESS.sub(r"\1<令牌>", _LICENSE.sub("<授权码>", text)))


def _read(path: Path) -> str:
    size = path.stat().st_size
    with path.open("rb") as handle:
        if size > _MAX_FILE:
            handle.seek(size - _MAX_FILE)
        return handle.read().decode("utf-8", errors="replace")


def _records(settings: Settings) -> list[tuple[str, Path]]:
    """最近几次会话的操作记录和 SolidWorks 逐步记录。"""
    from .. import output_areas
    from .workload import _policy

    root = _policy(settings.node_config, settings.workspace).workspace_root
    found: list[tuple[float, str, Path]] = []
    for session in root.glob("c-*") if root.is_dir() else ():
        try:
            work, _ = output_areas.work_and_out(session)
            for path in (session / "changeset.jsonl", *work.glob("*.oplog.json")):
                if path.is_file():
                    found.append((path.stat().st_mtime, f"操作记录/{session.name}/{path.name}", path))
        except Exception:  # noqa: BLE001  一个会话读不了不影响其他
            continue
    return [(name, path) for _, name, path in sorted(found, reverse=True)[:_RECENT_FILES]]


def export_diagnostics(target: Path, settings: Settings) -> Path:
    """把日志和环境信息写成 zip，返回实际路径。target 是文件夹时自动取名。"""
    target = Path(target)
    if target.is_dir():
        target = target / f"CadMCP-诊断-{datetime.now():%Y%m%d-%H%M%S}.zip"
    files: list[tuple[str, Path]] = [(f"日志/{p.name}", p) for p in sorted(log_path().parent.glob("*.log*")) if p.is_file()]
    if settings.node_config:
        files.append(("节点配置.yaml", Path(settings.node_config)))
    problems = []
    try:
        files += _records(settings)
    except Exception as exc:  # noqa: BLE001
        problems.append(f"操作记录没有收进来：{type(exc).__name__}: {exc}")
    license_now = licensing.current()
    about = {"时间": datetime.now().isoformat(timespec="seconds"), "环境": environment(settings),
             "授权有效": license_now.valid, "授权到期": license_now.payload.get("expires"),
             "设置": {**asdict(settings), "token": "<令牌>"}}
    part = target.with_name(target.name + ".part")
    try:
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as bundle:
            for name, path in files:
                try:
                    text = redact(_read(path), settings)
                except OSError as exc:
                    problems.append(f"{name} 读不出来：{exc}")
                    continue
                bundle.writestr(name, _SECRET.sub(r"\1<已去掉>", text) if name.endswith(".yaml") else text)
            bundle.writestr("环境.json", redact(json.dumps(about, ensure_ascii=False, indent=1, default=str), settings))
            bundle.writestr("说明.txt", _README + "".join(f"\n注意：{p}" for p in problems))
        part.replace(target)
    finally:
        part.unlink(missing_ok=True)
    return target
