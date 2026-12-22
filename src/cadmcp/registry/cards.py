"""知识卡：data/knowledge/*.md，文件头是 Entry 的 YAML，正文是 Markdown。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from ..errors import REF_NOT_FOUND, SPEC_INVALID, CadError
from .model import Entry

ROOT = Path(__file__).resolve().parent.parent / "data" / "knowledge"


def _parse(path: Path) -> tuple[Entry, str]:
    def bad(reason: str) -> CadError:
        return CadError(SPEC_INVALID, f"知识卡 {path.name}: {reason}", hint=str(path))

    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except UnicodeDecodeError as e:
        raise bad(f"不是 UTF-8: {e}") from None
    if not lines or lines[0].strip() != "---":
        raise bad("缺少以 --- 开头的 YAML 文件头")
    end = next((i for i, line in enumerate(lines[1:], 1) if line.strip() == "---"), None)
    if end is None:
        raise bad("YAML 文件头没有结束的 ---")
    try:
        head = yaml.safe_load("\n".join(lines[1:end]))
        entry = Entry.model_validate(head)
    except (yaml.YAMLError, ValidationError) as e:
        raise bad(f"文件头非法: {e}") from None
    body = "\n".join(lines[end + 1:]).strip()
    if not body:
        raise bad("正文为空")
    return entry, body


def _load(root: str | Path | None) -> dict[str, tuple[Entry, str]]:
    base = ROOT if root is None else Path(root)
    if not base.is_dir():
        raise CadError(SPEC_INVALID, f"知识卡目录不存在: {base}")
    parsed = [(path, *_parse(path)) for path in sorted(base.glob("*.md"))]
    # 先查重复再查文件名，复制出来的卡能直接指出和谁撞了 id。
    seen: dict[str, str] = {}
    for path, entry, _ in parsed:
        if entry.id in seen:
            raise CadError(SPEC_INVALID, f"知识卡 id 重复: {entry.id}（{seen[entry.id]} 与 {path.name}）")
        seen[entry.id] = path.name
    for path, entry, _ in parsed:
        if entry.id != f"card/{path.stem}":
            raise CadError(SPEC_INVALID, f"知识卡 {path.name}: id {entry.id!r} 与文件名不符，应为 'card/{path.stem}'")
    return {entry.id: (entry, body) for _, entry, body in parsed}


def entries(root: str | Path | None = None) -> list[Entry]:
    return [entry for entry, _ in _load(root).values()]


def read(entry_id: str, root: str | Path | None = None) -> dict[str, Any]:
    cards = _load(root)
    if entry_id not in cards:
        raise CadError(REF_NOT_FOUND, f"没有知识卡 {entry_id!r}", hint=f"可用: {', '.join(cards)}")
    return {"content": cards[entry_id][1]}
