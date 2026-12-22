"""本进程里平台自己写进工作区的文件（规格、操作记录、精简结果）及写出时的内容摘要。

发布时只有登记过的文件算平台文件（不按文件名后缀认），内容与写出时不一致就拒绝。"""
import hashlib
from pathlib import Path

_WRITTEN: dict[Path, set[str]] = {}  # 回退到旧检查点会还原此前写出的内容，故保留全部摘要


def record(path: Path) -> None:
    _WRITTEN.setdefault(path.resolve(), set()).add(hashlib.sha256(path.read_bytes()).hexdigest())


def known(path: Path) -> bool:
    return path.resolve() in _WRITTEN


def altered(path: Path) -> bool:
    digests = _WRITTEN.get(path.resolve())
    return digests is not None and hashlib.sha256(path.read_bytes()).hexdigest() not in digests
