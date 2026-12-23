"""给 AI 软件装 /cad 命令：用户输入“/cad 画一个支架”就直接用本程序，不用每次说明用哪个工具。

写成各软件的用户级技能（SKILL.md）：ChatGPT 桌面版与 Codex 读 ~/.agents/skills，Claude Code 读 ~/.claude/skills。
只写自己的 cad 文件夹；里面已有别人写的同名技能时不动它。文件里不含令牌。"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

NAME = "cad"
MARK = "<!-- 由 CadMCP 安装，升级时自动更新；要自己改请先删掉这一行 -->"
log = logging.getLogger("cadmcp")

SKILL = f"""---
name: {NAME}
description: 用 CadMCP 在本机 SolidWorks 等软件里做机械设计：建零件、装配、出工程图，改尺寸、查干涉、导出 STEP/PDF/明细表。用户说画零件、画支架、做夹具、出图纸、三维建模、机械设计时使用。
---
{MARK}

# CAD 画图

用户在 /cad 后面写的就是任务。只写了 /cad、没写任务时，先用 cad_change_status 查有没有没画完的，再问要画什么。

1. 全程只用 MCP 服务 `cad` 的工具（名字以 `cad_` 开头）。不要另写脚本、宏或用其他办法画图。
2. 找不到这些工具或连不上时，停下来告诉用户：打开 CadMCP，看首页提示；第一次用要先按“客户端接入”页接好并重启本软件。
3. 先用 cad_change_status 查同一项目有没有没画完的；有就接着画，不要重新开始。
4. 图纸保存到当前项目文件夹（`output_dir` 填它的绝对路径）；没有项目文件夹就问用户存哪里。
5. 先拆解再画，单个零件也要：把需求、零件表、分步计划、四项原则（安全第一、成本第二、易于制造、易于安装，逐条写怎么做到）、假定值填进 cad_change_begin 的 `breakdown`，把返回的 `show_user` 原样贴给用户，然后一步一步做；每步检查后报告结果，有错先修好。
6. 不要关闭或重启 SolidWorks，里面可能有用户没保存的图。
7. 每个自制零件建完要核算强度（cad_calc 的 `part_strength`），写清最不利受力；没算或没通过不能发布，没通过就改设计，不要改小载荷来凑。外购件先算再选，写明选型依据；型号没查到厂家样本就写未核，不要编。
8. 装配图必须写装配步骤（`assembly_steps`：每步装哪几件、怎么定位和固定）和整体验收要求（`acceptance`），明细表和序号不要关；每个自制零件都要出零件图，缺一张就不能发布。
9. 任何结果里有 `show_user`（拆解表、进度、成品图）就马上原样贴进回复，每一步都贴，不要攒到最后。画完写明文件保存在哪里。
10. 工程师签署的步骤由用户本人在 CadMCP 里完成，不要代签。
"""

OPENAI_YAML = """interface:
  display_name: "CAD 画图"
  short_description: "在本机 SolidWorks 里建零件、装配、出图"
policy:
  allow_implicit_invocation: true
"""


@dataclass(frozen=True)
class Place:
    client: str
    folder: Path
    files: dict[str, str]
    state: str  # missing | installed | outdated | foreign（用户自己的同名技能）


def _wanted(home: Path) -> list[tuple[str, Path, dict[str, str]]]:
    rows = [("ChatGPT 桌面版、Codex", home / ".agents" / "skills" / NAME,
             {"SKILL.md": SKILL, "agents/openai.yaml": OPENAI_YAML})]
    if (home / ".claude").is_dir():
        rows.append(("Claude Code", home / ".claude" / "skills" / NAME, {"SKILL.md": SKILL}))
    return rows


def _state(folder: Path, files: dict[str, str]) -> str:
    skill = folder / "SKILL.md"
    if not folder.exists() and not folder.is_symlink():
        return "missing"
    try:
        if MARK not in skill.read_text(encoding="utf-8"):
            return "foreign"
        same = all((folder / name).is_file() and (folder / name).read_text(encoding="utf-8") == text
                   for name, text in files.items())
    except (OSError, ValueError):
        return "foreign"
    return "installed" if same else "outdated"


def status(home: Path | None = None) -> list[Place]:
    return [Place(client, folder, files, _state(folder, files)) for client, folder, files in _wanted(home or Path.home())]


def install(home: Path | None = None) -> list[Place]:
    """装上或更新，返回装完后的状态。用户自己的同名技能保持原样。"""
    for place in status(home):
        if place.state in ("missing", "outdated"):
            _write(place)
    return status(home)


def refresh(home: Path | None = None) -> None:
    """程序升级后更新已经装过的；没装过的不擅自装。"""
    for place in status(home):
        if place.state == "outdated":
            try:
                _write(place)
                log.info("已更新 /cad 命令：%s", place.folder)
            except OSError as exc:
                log.warning("/cad 命令没有更新成功：%s（%s）", place.folder, exc)


def _write(place: Place) -> None:
    for name, text in place.files.items():
        path = place.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        try:
            part.write_text(text, encoding="utf-8", newline="\n")
            os.replace(part, path)
        finally:
            part.unlink(missing_ok=True)
