"""导出诊断包：出问题时一次打包日志和环境信息，去掉令牌、授权码。"""
from __future__ import annotations

from pathlib import Path

from .core import Settings


def export_diagnostics(target: Path, settings: Settings) -> Path:
    """把日志和环境信息写成 zip，返回实际路径。"""
    raise NotImplementedError
