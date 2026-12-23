"""读用户可能用记事本改过的配置：记事本会存成带 BOM 的 UTF-8、UTF-16 或系统编码（中文 Windows 是 GBK）。"""
from __future__ import annotations

import codecs
from pathlib import Path


def read_user_text(path: str | Path) -> str:
    data = Path(path).read_bytes()
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = data.decode("utf-16")
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("gb18030")
    return text.replace("\r\n", "\n")
