"""Load the shared design instructions and only the requested skill references."""
from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

from ..errors import CadError, SPEC_INVALID


def _section(document: str, title: str, topic: str) -> str:
    """Select an ATX heading with its subsections, or list headings on an empty title."""
    headings = []
    fence = ""
    lines = document.splitlines(keepends=True)
    for i, line in enumerate(lines):
        stripped = line.strip()
        if fence:
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = ""
        elif marker := re.match(r"^(`{3,}|~{3,})", stripped):
            fence = marker[1]
        elif heading := re.match(r"^(#{1,6})\s+(.+)", line):
            headings.append((i, len(heading[1]), heading[2].strip()))
    if not title:
        return "".join(lines[i] for i, _, _ in headings)
    matches = [(i, level) for i, level, text in headings if text == title]
    if not matches:
        # Accept the fragment already present in links such as #solidworks-坐标重关联.
        matches = [(i, level) for i, level, text in headings if text.casefold().replace(" ", "-") == title]
    if len(matches) != 1:
        raise CadError(SPEC_INVALID, f"找不到唯一的章节 {topic}#{title}",
                       hint=f"用 topics=['{topic}#'] 查标题，或直接读取 {topic}。")
    start, level = matches[0]
    end = next((i for i, depth, _ in headings if i > start and depth <= level), len(lines))
    return "".join(lines[start:end])


def _catalog(skill: Path, extra: Sequence[Path]) -> dict[str, Path]:
    """内置专题加已挂载项目包的专题，按名称排序。"""
    paths = [p for folder in (skill.parent / "references", *extra) for p in folder.glob("*.md")
             if p.is_file() and not p.is_symlink()]
    catalog = {}
    for path in sorted(paths, key=lambda p: p.stem):
        if path.stem in catalog:
            raise CadError(SPEC_INVALID, f"工作流专题重名 {path.stem!r}", hint=f"{catalog[path.stem]} 与 {path}")
        catalog[path.stem] = path
    return catalog


def topic_names(skill: Path, extra: Sequence[Path] = ()) -> set[str]:
    return set(_catalog(skill, extra))


def load_workflow(skill: Path, topics: list[str] | None, include_all: bool, extra: Sequence[Path] = ()) -> dict:
    if not skill.is_file():
        raise CadError(SPEC_INVALID, f"找不到工作流文件 {skill}", hint="检查服务工作流目录或安装包。")
    if topics and include_all:
        raise CadError(SPEC_INVALID, "请指定专题或读取全套资料，不能同时指定。")
    # Only use paths from the installed catalog, never a client-supplied filename.
    catalog = _catalog(skill, extra)
    requests = list(catalog) if include_all else list(dict.fromkeys(topics or []))
    references = {}
    documents = {}
    for request in requests:
        topic, sep, title = request.partition("#")
        if topic not in catalog:
            raise CadError(SPEC_INVALID, f"未登记的工作流专题 {topic!r}", hint="调用 cad_get_workflow() 查看 available_topics。")
        path = catalog[topic]
        if topic not in documents:
            documents[topic] = path.read_text(encoding="utf-8")
        key = f"references/{path.name}" + sep + title
        references[key] = _section(documents[topic], title, topic) if sep else documents[topic]
    return {"ok": True, "path": str(skill), "content": skill.read_text(encoding="utf-8"),
            "available_topics": list(catalog), "references": references}
