"""只读日志文件末尾、之后只读新增部分；把多行堆栈归到它前面那一条。不依赖 Qt。"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

HEAD = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} (DEBUG|INFO|WARNING|ERROR|CRITICAL) ")
SERIOUS = ("WARNING", "ERROR", "CRITICAL")


@dataclass
class Entry:
    level: str
    text: str  # 含后续堆栈行


def matches(entry: Entry, serious_only: bool = False, query: str = "") -> bool:
    return (not serious_only or entry.level in SERIOUS) and query.casefold() in entry.text.casefold()


class LogTail:
    def __init__(self, path: Path, tail_bytes: int = 256 * 1024, keep: int = 3000):
        self.path, self.tail_bytes, self.keep = path, tail_bytes, keep
        self.entries: list[Entry] = []
        self._offset = 0
        self._identity: int | None = None
        self._partial = b""
        self._skip = False

    def read(self) -> tuple[list[Entry], bool]:
        """返回 (新增条目, 是否要整体重画)。文件没变化时返回 ([], False)。"""
        reset = False
        try:
            with open(self.path, "rb") as handle:
                stat = os.fstat(handle.fileno())
                if stat.st_ino != self._identity or stat.st_size < self._offset:  # 第一次读，或日志滚动了
                    reset = self._identity is not None
                    self._identity, self._partial = stat.st_ino, b""
                    self._offset = max(0, stat.st_size - self.tail_bytes)
                    self._skip = self._offset > 0  # 从半行开始的那一行丢掉
                    if reset:
                        self.entries = []
                elif stat.st_size - self._offset > self.tail_bytes:  # 一下子写了很多：只看末尾
                    self._offset, self._partial, self._skip = stat.st_size - self.tail_bytes, b"", True
                handle.seek(self._offset)
                data = handle.read(stat.st_size - self._offset)
        except OSError:
            return [], False
        self._offset += len(data)
        data = self._partial + data
        *lines, self._partial = data.split(b"\n")
        if self._skip and lines:
            lines, self._skip = lines[1:], False
        new: list[Entry] = []
        for raw in lines:
            line = raw.decode("utf-8", errors="replace").rstrip("\r")
            if head := HEAD.match(line):
                new.append(Entry(head[1], line))
            elif new:
                new[-1].text += "\n" + line
            elif self.entries:  # 上一次读到的那条还有下文
                self.entries[-1].text += "\n" + line
                reset = True
            else:
                new.append(Entry("INFO", line))
        self.entries += new
        if len(self.entries) > self.keep:
            del self.entries[:-self.keep]
        return new, reset

    def recent(self, count: int = 200) -> str:
        return "\n".join(e.text for e in self.entries[-count:])
