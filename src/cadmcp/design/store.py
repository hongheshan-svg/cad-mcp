"""项目目录：<根>/<项目>/{对象}.json，原子写入，history/ 保留全部版本。

记录格式 {version, digest, upstream, saved_at, value}；digest 覆盖 value 和上游摘要。"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..errors import DOC_NOT_FOUND, SPEC_INVALID, CadError
from ..registry.model import digest

_NAME = re.compile(r"[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9_\-\u4e00-\u9fff]{0,63}")
_RESERVED = {"con", "prn", "aux", "nul", *(f"{p}{n}" for p in ("com", "lpt") for n in range(10))}


def design_root(config: dict[str, Any], workspace_root: Path) -> Path:
    """node.yaml 的 design_dir，否则工作区旁的 design/（与 learned/ 同样的确定方式）。"""
    return Path(config.get("design_dir") or workspace_root.parent / "design").resolve()


def project_dir(root: Path, name: str) -> Path:
    if not _NAME.fullmatch(name) or name.casefold() in _RESERVED:
        raise CadError(SPEC_INVALID, f"项目名不合法：{name!r}",
                       hint="只用字母、数字、中文、下划线和连字符，最长 64，不能是系统保留名")
    path = root / name
    if path.resolve().parent != root.resolve():
        raise CadError(SPEC_INVALID, f"项目目录越界：{name!r}")
    return path


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=1, allow_nan=False)
        for wait in (0.02, 0.05, 0.1, 0.2, 0.5, None):
            try:
                os.replace(temp, path)
                break
            except PermissionError:  # Windows：目标文件正被读取
                if os.name != "nt" or wait is None:
                    raise
                time.sleep(wait)
    finally:
        Path(temp).unlink(missing_ok=True)


class Project:
    def __init__(self, path: Path):
        self.path = path
        self.name = path.name

    @classmethod
    def open(cls, root: Path, name: str) -> Project:
        path = project_dir(root, name)
        if not (path / "inputs.json").is_file():
            raise CadError(DOC_NOT_FOUND, f"没有设计项目 {name}", hint="先调用 cad_project_begin")
        return cls(path)

    def get(self, kind: str) -> dict[str, Any] | None:
        path = self.path / f"{kind}.json"
        if not path.is_file():
            return None
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if record["digest"] != digest(dict(value=record["value"], upstream=record["upstream"])):
                raise ValueError("摘要与内容不符")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise CadError(SPEC_INVALID, f"项目文件 {path.name} 损坏或被直接改过：{exc}",
                           hint="从 history/ 中恢复，或重新提交") from None
        return record

    def save(self, kind: str, value: Any, upstream: dict[str, str]) -> dict[str, Any]:
        """调用方须持有 lock()。先写历史版本，再换当前版本。"""
        history = self.path / "history"
        version = 1 + max((int(p.stem.rsplit("-", 1)[1]) for p in history.glob(f"{kind}-*.json")), default=0)
        record = dict(version=version, digest=digest(dict(value=value, upstream=upstream)), upstream=upstream,
                      saved_at=datetime.now(timezone.utc).isoformat(timespec="seconds"), value=value)
        write_json(history / f"{kind}-{version:05d}.json", record)
        write_json(self.path / f"{kind}.json", record)
        return record

    @contextmanager
    def lock(self):
        with open(self.path / ".lock", "a+b") as stream:
            if os.name == "nt":
                import msvcrt

                stream.seek(0)
                while True:  # LK_LOCK 约 10 秒后报错，这里与 flock 一样一直等
                    try:
                        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except PermissionError:
                        time.sleep(0.1)
                try:
                    yield
                finally:
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX)
                yield
